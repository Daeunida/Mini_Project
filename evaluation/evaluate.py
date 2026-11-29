"""MaDI-Bench 공개 데이터로 성능을 평가한다. (기획서 14장)

사용법 (프로젝트 폴더에서):
    python -m evaluation.evaluate                       # 로컬 실험군만 (API 비용 없음)
    python -m evaluation.evaluate --ai                  # LLM 실험군까지 (OpenAI 호출 발생)
    python -m evaluation.evaluate --split validation    # 개발 검증용 정답으로 평가

실험군 (같은 목표 스키마·같은 변환 엔진 사용):
    baseline_a   문자열 유사도 + 기본 변환 (정의서 미사용)
    local_rag    baseline_a + 정의서 검색 (추가 비교군)
    baseline_b   LLM 매핑·규칙 생성 (정의서 미사용)
    proposed_a   LLM + RAG
    proposed_b   LLM + RAG + 사용자 확인 (사전에 정한 모의 답변 사용)

데이터 누출 방지: 정답 매핑(sm_mapping_gold.json)과 정답 값(normalization/*.csv)은 평가 단계에서만 읽고,
LLM·RAG·규칙 생성에는 절대 넘기지 않는다.

질문이 남은 규칙은 승인하지 않고 보류한다. (사용자 없는 실험군에서 '위험 자동 변환'을 막는 정책 그대로)
"""
import argparse
import csv
import json
import tempfile
from contextlib import nullcontext
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

from backend import workflow

ROOT = Path(__file__).resolve().parents[1]
HERE = Path(__file__).resolve().parent


def load_inputs(base: Path):
    data = base / "data"
    files = [{"name": p.name, "text": p.read_text(encoding="utf-8", errors="replace")}
             for p in sorted(data.glob("*.csv"))]
    refs = [{"name": p.name, "text": p.read_text(encoding="utf-8")} for p in sorted(data.glob("*_metadata.json"))]
    refs += [{"name": p.name, "text": p.read_text(encoding="utf-8")}
             for p in sorted((base / "schemamatching").glob("*Taxonomy*.csv"))]
    schema = json.loads((base / "schemamatching" / "target_schema.json").read_text(encoding="utf-8"))
    return files, schema, refs


# ───────────────────────── 지표 ─────────────────────────

def prf(tp: int, fp: int, fn: int) -> dict:
    precision = tp / (tp + fp) if tp + fp else 0.0
    recall = tp / (tp + fn) if tp + fn else 0.0
    f1 = 2 * precision * recall / (precision + recall) if precision + recall else 0.0
    return {"precision": precision, "recall": recall, "f1": f1, "tp": tp, "fp": fp, "fn": fn}


def mapping_metrics(session, gold_path: Path) -> dict:
    """원본 파일·컬럼 → 목표 컬럼 관계를 정답과 비교. 후보가 여럿이면 모두 예측으로 센다(경합도 감점)."""
    gold = json.loads(gold_path.read_text(encoding="utf-8"))
    truth = {(m["source_dataset"], m["source_column"], m["target_column"]) for m in gold["mappings"] if m["label"]}
    predicted = set()
    for rule in session.rules():
        dataset = rule.file.rsplit(".", 1)[0]
        for column in (rule.sources or rule.candidates):
            predicted.add((dataset, column, rule.target))
    result = {"micro": prf(len(predicted & truth), len(predicted - truth), len(truth - predicted))}
    for dataset in sorted({t[0] for t in truth}):
        p = {x for x in predicted if x[0] == dataset}
        t = {x for x in truth if x[0] == dataset}
        result[dataset] = prf(len(p & t), len(p - t), len(t - p))
    result["errors"] = {"false_positive": sorted(map(list, predicted - truth)),
                        "missed": sorted(map(list, truth - predicted))}
    return result


def uncertainty_metrics(session, gold: dict, executed_without_user: set) -> dict:
    needs = {tuple(x) for x in gold["needs_confirmation"]}
    asked = {(r.file, r.target) for r in session.rules() if r.status in ("NEEDS_CONFIRMATION", "CONFLICT")}
    mapped = {(r.file, r.target) for r in session.rules() if r.sources or r.candidates}
    not_needed = mapped - needs
    risky = needs & executed_without_user
    return {
        "precision": len(asked & needs) / len(asked) if asked else 0.0,
        "recall": len(asked & needs) / len(needs) if needs else 1.0,
        "risky_auto_conversion_rate": len(risky) / len(needs) if needs else 0.0,
        "unnecessary_question_rate": len(asked & not_needed) / len(not_needed) if not_needed else 0.0,
        "asked": sorted(map(list, asked)), "missed": sorted(map(list, needs - asked)),
        "risky": sorted(map(list, risky)),
    }


def cell_metrics(session, answer_path: Path) -> dict:
    """normalization 정답의 (출처, 원본 ID, 목표 속성)으로 변환 결과를 찾아 비교한다. 공백만 정리하고 정확히 비교."""
    outputs = {}
    for info in session.data["files"]:
        path = session.folder / "output" / f"{info['name'].rsplit('.', 1)[0]}_standardized.csv"
        with path.open(encoding="utf-8") as handle:
            outputs[info["name"].rsplit(".", 1)[0]] = {row["id"]: row for row in csv.DictReader(handle) if row.get("id")}
    rows = list(csv.DictReader(answer_path.open(encoding="utf-8")))
    total = correct = found = 0
    by_attr, by_category, mistakes = {}, {}, []
    for item in rows:
        total += 1
        record = outputs.get(item["source"], {}).get(item["source_id"])
        value = (record or {}).get(item["attribute"], "")
        ok = record is not None and " ".join(value.split()) == " ".join(item["expected_value"].split())
        found += record is not None
        correct += ok
        for bucket, key in ((by_attr, item["attribute"]), (by_category, item["category"])):
            bucket.setdefault(key, [0, 0])
            bucket[key][0] += ok
            bucket[key][1] += 1
        if not ok and len(mistakes) < 25:
            mistakes.append({"source": item["source"], "attribute": item["attribute"], "raw": item["raw_value"],
                             "expected": item["expected_value"], "got": value if record else "(레코드 없음)"})
    ratio = lambda pair: pair[0] / pair[1] if pair[1] else 0.0  # noqa: E731
    return {
        "overall_cell_accuracy": correct / total if total else 0.0,
        "transformation_accuracy": ratio(by_category.get("normalization", [0, 0])),
        "identity_preservation": ratio(by_category.get("identity", [0, 0])),
        "attribute_accuracy": {k: ratio(v) for k, v in by_attr.items()},
        "record_coverage": found / total if total else 0.0,
        "cells": total, "correct": correct, "mistakes": mistakes,
    }


# ───────────────────────── 실행 ─────────────────────────

def approve_and_run(session) -> set:
    """자동화 실험: 질문이 없는 READY 규칙은 근거 강도와 관계없이 승인한다. (화면의 '모두 승인'은 근거 약함을 제외)

    질문이 남은 규칙(NEEDS_CONFIRMATION, CONFLICT)은 승인하지 않고 보류한다.
    """
    for rule in session.rules():
        if rule.status == "READY" and rule.sources:
            workflow.approve(session, rule.id)
    workflow.execute(session)
    return {(r.file, r.target) for r in session.rules() if r.status == "APPROVED"}


def apply_mock_answers(session, answers: dict) -> int:
    count = 0
    for rule in session.rules():
        if rule.status not in ("NEEDS_CONFIRMATION", "CONFLICT"):
            continue
        patch_ = answers.get(rule.file, {}).get(rule.target)
        if patch_ is not None:
            workflow.edit(session, rule.id, patch_, "모의 사용자 답변 (evaluation/companies_mock_answers.json)")
            count += 1
    return count


def evaluate(mode: str, use_ai: bool, use_rag: bool, user: bool, base: Path, split: str, folder: Path) -> list[dict]:
    files, schema, refs = load_inputs(base)
    no_key = patch("backend.llm.openai_settings", return_value=("", "none")) if not use_ai else nullcontext()
    gold_uncertainty = json.loads((HERE / "companies_uncertainty.json").read_text(encoding="utf-8"))
    answer_path = base / "normalization" / f"{split}.csv"
    results = []
    with no_key:
        session = workflow.create(files, schema, refs, use_ai=use_ai, use_rag=use_rag, folder=folder / mode)
        methods = {f["name"]: f["method"] for f in session.data["files"]}
        mapping = mapping_metrics(session, base / "schemamatching" / "sm_mapping_gold.json")
        executed = approve_and_run(session)
        uncertainty = uncertainty_metrics(session, gold_uncertainty, executed)
        results.append({"mode": mode, "methods": methods, "mapping": mapping, "uncertainty": uncertainty,
                        "cells": cell_metrics(session, answer_path), "quality": session.data["run"]["summary"]})
        if user:
            answered = apply_mock_answers(session, json.loads((HERE / "companies_mock_answers.json").read_text()))
            approve_and_run(session)
            name = "proposed_b" if use_ai else "local_rag_user"
            results.append({"mode": name, "methods": methods, "mapping": mapping_metrics(
                session, base / "schemamatching" / "sm_mapping_gold.json"), "answered": answered,
                "uncertainty": uncertainty, "cells": cell_metrics(session, answer_path),
                "quality": session.data["run"]["summary"]})
    return results


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--base", default=str(ROOT / "data" / "companies" / "base" / "input"))
    parser.add_argument("--split", choices=["test", "validation"], default="test")
    parser.add_argument("--ai", action="store_true", help="LLM 실험군도 실행 (OpenAI 비용 발생)")
    args = parser.parse_args()
    base = Path(args.base)
    plans = [("baseline_a", False, False, False), ("local_rag", False, True, True)]
    if args.ai:
        plans += [("baseline_b", True, False, False), ("proposed_a", True, True, True)]
    results = []
    with tempfile.TemporaryDirectory() as tmp:
        for mode, use_ai, use_rag, user in plans:
            print(f"· {mode} 실행 중…", flush=True)
            results += evaluate(mode, use_ai, use_rag, user, base, args.split, Path(tmp))
    out = HERE / "results"
    out.mkdir(exist_ok=True)
    path = out / f"companies_{args.split}_{datetime.now():%Y%m%d_%H%M%S}.json"
    path.write_text(json.dumps(results, ensure_ascii=False, indent=1), encoding="utf-8")

    print(f"\n{'실험군':<16}{'Map F1':>8}{'Cell Acc':>10}{'변환Acc':>9}{'보존Acc':>9}{'Coverage':>10}"
          f"{'불확실R':>9}{'위험변환':>9}{'보류':>6}")
    for r in results:
        m, c, u, q = r["mapping"]["micro"], r["cells"], r["uncertainty"], r["quality"]
        print(f"{r['mode']:<16}{m['f1']:>8.1%}{c['overall_cell_accuracy']:>10.1%}{c['transformation_accuracy']:>9.1%}"
              f"{c['identity_preservation']:>9.1%}{c['record_coverage']:>10.1%}{u['recall']:>9.1%}"
              f"{u['risky_auto_conversion_rate']:>9.1%}{q['held']:>6}")
    print(f"\n상세 결과: {path}")


if __name__ == "__main__":
    main()
