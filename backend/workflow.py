"""Workflow Controller: 세션 상태 관리, 승인 제어, 실행. (통합 버전: STEP 01·02는 daeun, STEP 03 규칙 검토 로직은 yejin. 테마·RAG 없음)

세션 하나 = 업로드 한 번(Source Data CSV 최대 7개 + Target Schema + Taxonomy).
Taxonomy는 Target Schema의 x-pydi-taxonomy가 가리키는 파일만 받는다. Source file metadata 검색(RAG)과 테마 지식은 쓰지 않는다.
모든 상태는 workspace/<세션 ID>/ 폴더에 JSON과 파일로 저장된다. (서버를 다시 켜도 이어서 작업 가능)

  workspace/<id>/session.json   규칙, 답변, 승인, 대화, 작업 로그
  workspace/<id>/sources/       업로드한 Source CSV (Source는 수정하지 않는다)
  workspace/<id>/references/    Taxonomy
  workspace/<id>/output/        표준화 CSV, 통합 CSV, 규칙 JSON, 검증 보고서
"""
import csv
import io
import json
import re
import threading
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path, PurePath

from . import llm
from .ai_mapping import build_value_table, label_column, missing_metadata, propose, review_standard_values
from .semantic import detect_outliers
from .config import MAX_FILE_BYTES, MAX_FILES, WORKSPACE
from .engine import preview, run_rule
from .knowledge import Chunk, KnowledgeBase, check_reference, chunk_document, load_taxonomies, taxonomy_spec
from .profiling import profile_rows, read_csv
from .rules import applies, Evidence, Rule, apply_patch, assess, now, summarize
from .semantic import review
from .validation import summarize_reports, validate_file

SAFE_NAME = re.compile(r"[^\w.\-가-힣 ]+")
_cache: dict[str, "Session"] = {}
_lock = threading.Lock()


def safe_name(name: str) -> str:
    cleaned = SAFE_NAME.sub("_", PurePath(name).name).strip() or "file"
    return cleaned[:120]


class Session:
    def __init__(self, data: dict, folder: Path):
        self.data, self.folder = data, folder
        chat_rule = None   # 규칙별 대화: 이전 기록의 답변에도 어떤 규칙에 대한 대화인지 표시한다
        for message in data.get("chat", []):
            if message["role"] == "user":
                chat_rule = message.get("rule_id")
            elif message["role"] == "assistant":
                message.setdefault("rule_id", chat_rule)
        self.rows: dict[str, list[dict]] = {}
        self.headers: dict[str, list[str]] = {}
        self.lock = threading.RLock()
        references = {f["name"]: (folder / "references" / f["name"]).read_text(encoding="utf-8")
                      for f in data.get("references", []) if (folder / "references" / f["name"]).exists()}
        self.taxonomies, _ = load_taxonomies(data["schema"], references)
        # RAG: Source file metadata 조각 (업로드한 metadata + Games base metadata 벡터 DB에서 가져온 것)
        self.kb = KnowledgeBase([Chunk.model_validate(c) for c in data.get("chunks", [])])

    def source_dataset(self, name: str) -> str:
        """Source 파일이 어느 출처(dbpedia, sales …)인지. 컬럼명이 바뀐 Games 파일은 metadata로 알아낸다."""
        return self.data.get("source_datasets", {}).get(name, name.rsplit(".", 1)[0].casefold())

    # ── 저장·불러오기 ──
    @property
    def id(self) -> str:
        return self.data["id"]

    @property
    def schema(self) -> dict:
        return self.data["schema"]

    def rules(self) -> list[Rule]:
        return [Rule.model_validate(r) for r in self.data["rules"].values()]

    def rule(self, rid: str) -> Rule:
        if rid not in self.data["rules"]:
            raise KeyError("규칙을 찾을 수 없습니다.")
        return Rule.model_validate(self.data["rules"][rid])

    def put(self, rule: Rule) -> None:
        self.data["rules"][rule.id] = rule.model_dump()

    def file_rows(self, name: str) -> list[dict]:
        if name not in self.rows:
            text = (self.folder / "sources" / name).read_text(encoding="utf-8")
            self.headers[name], self.rows[name] = read_csv(text)
        return self.rows[name]

    def file_index(self, name: str) -> int:
        return next(i for i, f in enumerate(self.data["files"]) if f["name"] == name)

    def log(self, kind: str, detail: str) -> None:
        self.data["log"].append({"at": now(), "type": kind, "detail": detail})

    def save(self) -> None:
        self.folder.mkdir(parents=True, exist_ok=True)
        temp = self.folder / "session.json.tmp"
        temp.write_text(json.dumps(self.data, ensure_ascii=False, indent=1), encoding="utf-8")
        temp.replace(self.folder / "session.json")

    def invalidate_run(self) -> None:
        """규칙이 바뀌면 이전 실행 결과는 더 이상 유효하지 않다. (다시 실행·검증해야 한다)"""
        self.data["run"] = None
        self.data["finalized"] = None

    def run_readiness(self, rules: list[Rule]) -> dict:
        """STEP 04로 넘어갈 수 있는지: 승인 단계는 없다. 적용할 규칙(또는 유지할 Source column)이 하나라도 있으면 된다.
        pending은 아직 답하지 않은 확인 질문 수 (안내용, 답하지 않으면 현재 규칙·기본값으로 적용)."""
        pending = sum(rule.question is not None for rule in rules)
        has_output = any(applies(rule) for rule in rules) or any(
            item.get("preserved_columns") for item in self.data["files"])
        return {"ready": has_output, "pending": pending}

    # ── 화면에 보낼 상태 ──
    def public(self) -> dict:
        rules = self.rules()
        files = []
        for f in self.data["files"]:
            file_rules = [r for r in rules if r.file == f["name"]]
            dataset = self.source_dataset(f["name"])
            files.append({**f, "rules": [rule_view(r, self.kb, dataset) for r in file_rules]})
        counts: dict[str, int] = {}
        for r in rules:
            counts[r.status] = counts.get(r.status, 0) + 1
        return {"id": self.id, "created": self.data["created"], "schema": self.schema, "files": files,
                "references": self.data["references"], "notes": self.data["notes"], "counts": counts,
                "chat": self.data["chat"], "proposals": self.data["proposals"],
                "run": self.data["run"], "run_readiness": self.run_readiness(rules), "reopenable": reopenable(self),
                "finalized": self.data["finalized"], "ai": llm.available(),
                "model": llm.model_name(), "log": self.data["log"][-30:],
                "mapping": self.data.get("mapping") or ({"at": None, "ai": None} if self.data["rules"] else None)}


def rule_view(rule: Rule, kb: KnowledgeBase | None = None, dataset: str | None = None) -> dict:
    view = rule.model_dump()
    doc = kb.column_doc(dataset, rule.sources[0]) if kb and dataset and rule.sources else None
    view["source_meaning"] = doc.text if doc else None   # 비교 카드: Source column의 metadata 설명
    view["formula"] = summarize(rule)
    table = rule.params.table or {}
    view["params"]["table"] = None  # 사전 전체는 크므로 요약만 보낸다
    view["table_size"] = len(table)
    view["table_unmapped"] = sum(1 for v in table.values() if v is None)
    view["table_sample"] = [[k, v, (rule.params.table_origin or {}).get(k)] for k, v in list(table.items())[:12]]
    view["outlier_count"] = sum(o["count"] for o in rule.outliers)
    return view


# ───────────────────────── 세션 생성 ─────────────────────────

def create(files: list[dict], schema: dict | None, references: list[dict], use_ai: bool = True,
           folder: Path | None = None) -> Session:
    """업로드 → 프로파일링 → 규칙 초안(LLM 또는 로컬) → 불확실성 판단 → 값 검사."""
    if not schema:
        raise ValueError("Target Schema 파일(JSON)을 선택하세요.")
    if not files:
        raise ValueError("Source CSV를 하나 이상 선택하세요.")
    if len(files) > MAX_FILES:
        raise ValueError(f"Source CSV는 최대 {MAX_FILES}개까지 올릴 수 있습니다.")
    properties = schema.get("properties") if isinstance(schema, dict) else None
    if not isinstance(properties, dict) or not properties:
        raise ValueError("Target Schema에는 비어 있지 않은 properties 객체가 필요합니다.")
    for target, definition in properties.items():
        if not isinstance(definition, dict):
            raise ValueError(f"{target}의 스키마 정의는 객체여야 합니다.")
        if not isinstance(definition.get("description", ""), str):
            raise ValueError(f"{target}의 description은 문자열이어야 합니다.")
    names = [safe_name(f["name"]) for f in files]
    if len(set(names)) != len(names):
        raise ValueError("같은 이름의 CSV를 두 번 올렸습니다.")
    for f in [*files, *references]:
        if len(f["text"].encode("utf-8")) > MAX_FILE_BYTES:
            raise ValueError(f"{f['name']}: 파일당 10MB 이하만 올릴 수 있습니다.")

    sid = uuid.uuid4().hex[:12]
    folder = folder or WORKSPACE / sid
    parsed = {}
    for name, f in zip(names, files):
        try:
            parsed[name] = read_csv(f["text"])
        except ValueError as exc:
            raise ValueError(f"{name}: {exc}") from exc

    # Taxonomy: Target Schema가 이름으로 가리키는 CSV. 그 밖의 JSON·TXT·MD는 Source file metadata로 색인한다. (RAG)
    wanted = {spec["file"] for d in properties.values() if (spec := taxonomy_spec(d))}
    # 모든 경우 똑같이: 업로드한 파일만 쓴다. (데이터셋별 자동 추가·벡터 DB 없음)
    # 출처 이름 = Source 파일 이름 (forbes_metadata.json → forbes.csv 를 설명)
    source_datasets = {name: name.rsplit(".", 1)[0].casefold() for name in names}
    datasets = set(source_datasets.values())
    ref_texts, ref_meta, notes, chunks = {}, [], [], []
    for ref in references:
        name = safe_name(ref["name"])
        check_reference(name, ref["text"])
        if name in wanted:
            ref_texts[name] = ref["text"]
            ref_meta.append({"name": name, "role": "taxonomy"})
        elif name.casefold().endswith((".json", ".txt", ".md")):
            try:
                parts = chunk_document(name, ref["text"], datasets)
            except ValueError as exc:
                raise ValueError(f"{name}: Source file metadata를 읽을 수 없습니다. {exc}") from exc
            ref_texts[name] = ref["text"]
            chunks += parts
            ref_meta.append({"name": name, "role": "metadata", "chunks": len(parts)})
        else:
            notes.append(f"{name}: Target Schema가 가리키는 Taxonomy도, Source file metadata(JSON·TXT·MD)도 아니어서 사용하지 않았습니다.")
    taxonomies, taxonomy_notes = load_taxonomies(schema, ref_texts)
    notes += [re.sub(r"^(.+?): 분류표 (.+?)를 참고 자료로 올리면 표준 ?값 검증을 할 수 있습니다\.$",
                     r"\1: Taxonomy \2를 올리면 표준값 변환·검증을 할 수 있습니다.", n) for n in taxonomy_notes]
    for item in ref_meta:
        item["taxonomy_for"] = [t for t, tax in taxonomies.items() if tax.name == item["name"]]

    data = {"id": sid, "created": now(), "schema": schema, "files": [], "references": ref_meta,
            "rules": {}, "notes": notes, "chat": [], "chunks": [c.model_dump() for c in chunks],
            "source_datasets": source_datasets,
            "proposals": [], "run": None, "finalized": None, "log": [], "answers": [],
            "options": {"use_ai": use_ai}, "version": "combine"}
    for sub in ("sources", "references", "output"):
        (folder / sub).mkdir(parents=True, exist_ok=True)
    for name, f in zip(names, files):
        (folder / "sources" / name).write_text(f["text"], encoding="utf-8")
    for name, text in ref_texts.items():
        (folder / "references" / name).write_text(text, encoding="utf-8")

    session = Session(data, folder)
    for name in names:
        session.headers[name], session.rows[name] = parsed[name]

    # '분석 시작'은 프로파일만 계산한다. (외부 전송 없음, LLM 호출 없음)
    # AI 매핑은 사용자가 STEP 03에서 '매핑 시작'을 누를 때 start_mapping()이 실행한다.
    for name in names:
        headers, rows = parsed[name]
        profile = profile_rows(headers, rows)
        data["files"].append({"name": name, "rows": profile["rows"], "columns": headers,
                              "profile": profile, "method": ""})
        session.log("profile", f"{name}: {profile['rows']:,}행 · {len(headers)}컬럼 프로파일")
    data["mapping"] = None
    session.save()
    with _lock:
        _cache[sid] = session
    return session


def mapping_done(session: Session) -> bool:
    """AI(또는 로컬) 매핑이 끝났는지. 이 기능 이전에 만든 세션은 규칙이 있으면 끝난 것으로 본다."""
    return bool(session.data.get("mapping")) or bool(session.data["rules"])


def start_mapping(session: Session) -> dict:
    """STEP 03: 파일마다 규칙 초안을 만든다. AI를 쓸 수 있으면 OpenAI로 Target 정의·컬럼 프로파일·샘플을 보낸다."""
    with session.lock:
        if mapping_done(session):
            raise ValueError("이미 매핑을 실행했습니다.")
        use_ai = session.data["options"].get("use_ai", True)

        def analyze(item):
            index, info = item
            rows = session.file_rows(info["name"])
            rules, method, file_notes = propose(index, info["name"], info["profile"], rows, session.schema, session.kb,
                                                session.taxonomies, use_ai=use_ai, use_rag=True,
                                                dataset=session.source_dataset(info["name"]))
            return info, rules, method, file_notes

        with ThreadPoolExecutor(max_workers=3) as pool:
            results = list(pool.map(analyze, enumerate(session.data["files"])))
        for info, rules, method, file_notes in results:
            info["method"] = method
            session.data["notes"] += [n for n in file_notes if n not in session.data["notes"]]
            for rule in rules:
                session.put(rule)
            session.log("analyze", f"{info['name']}: {len(rules)}개 Target 규칙 초안 · {method}")
        warnings = []
        for info in session.data["files"]:
            missing = missing_metadata(session.kb, session.source_dataset(info["name"]), info["profile"])
            if missing:
                warnings.append(f"{info['name']}: Source file metadata에 같은 이름의 설명이 없는 컬럼 {len(missing)}개 ({', '.join(missing)}). 이 컬럼은 설명 없이 매핑했습니다.")
        session.data["mapping"] = {"at": now(), "ai": any(f["method"].startswith("OpenAI") for f in session.data["files"]),
                                   "warnings": warnings}
        session.save()
        return session.data["mapping"]


def load(sid: str) -> Session:
    if not re.fullmatch(r"[0-9a-f]{12}", sid):
        raise KeyError("세션을 찾을 수 없습니다.")
    with _lock:
        if sid in _cache:
            return _cache[sid]
        path = WORKSPACE / sid / "session.json"
        if not path.exists():
            raise KeyError("세션을 찾을 수 없습니다.")
        session = Session(json.loads(path.read_text(encoding="utf-8")), path.parent)
        _cache[sid] = session
        return session


# ───────────────────────── 규칙 검토 ─────────────────────────

def reassess(session: Session, rule: Rule) -> Rule:
    info = next(f for f in session.data["files"] if f["name"] == rule.file)
    dataset = session.source_dataset(rule.file)
    if rule.transform == "lookup" and rule.target in session.taxonomies and not rule.params.table:
        notes = build_value_table(rule, session.file_rows(rule.file), session.taxonomies[rule.target], llm.available())
        session.data["notes"] += [n for n in notes if n not in session.data["notes"]]
    rows = session.file_rows(rule.file)
    rule = assess(rule, session.schema["properties"][rule.target], info["profile"], session.kb, dataset, rows)
    review_standard_values(rule, rows, session.taxonomies.get(rule.target))
    rule = review(rule, session.schema["properties"], session.kb, dataset, rows, session.taxonomies.get(rule.target))
    siblings = [r for r in session.rules() if r.file == rule.file and r.id != rule.id] + [rule]
    detect_outliers(rule, session.schema["properties"][rule.target], rows, session.taxonomies.get(rule.target),
                    label_column(siblings, info["profile"]))
    return rule


def answer(session: Session, rid: str, option_index: int | None, text: str | None, by: str = "user") -> Rule:
    """확인 질문에 답한다. 선택지에 수정안(patch)이 있으면 바로 적용하고, 없으면 AI가 답변을 규칙으로 해석한다."""
    with session.lock:
        rule = session.rule(rid)
        if not rule.question:
            raise ValueError("이 규칙에는 답할 질문이 없습니다.")
        question = rule.question
        option = None
        if option_index is not None:
            if not 0 <= option_index < len(question.options):
                raise ValueError("선택지를 확인하세요.")
            option = question.options[option_index]
        reply = option.label if option else (text or "").strip()
        if not reply:
            raise ValueError("답변을 입력하세요.")
        number = len(session.data["answers"]) + 1
        record = {"id": f"answer-{number}", "rule": rid, "question": question.text, "answer": reply, "by": by,
                  "at": now(), "kind": question.kind,
                  "before": rule.model_dump()}   # '다시 선택'할 때 이 상태로 되돌린다
        session.data["answers"].append(record)
        evidence = None   # 사용자 답변은 근거가 아니다 → 변경 이력(history)과 answered_kinds에만 남긴다
        columns = session.headers.get(rule.file) or next(f["columns"] for f in session.data["files"]
                                                          if f["name"] == rule.file)
        if option and option.patch is not None:
            patch = option.patch
            if question.kind == "standard_values" and patch.get("params", {}).get("on_missing") == "keep":
                origins = {**(rule.params.table_origin or {}),
                           **{value: "user" for value, mapped in (rule.params.table or {}).items() if mapped is None}}
                patch = {"params": {"on_missing": "keep", "table_origin": origins}}
            updated = apply_patch(rule, patch, columns, by, f"질문 답변: {reply}", evidence)
        else:
            from .agent import interpret_answer
            patch, explanation = interpret_answer(session, rule, reply)
            updated = apply_patch(rule, patch, columns, by, f"질문 답변(AI 해석): {reply} → {explanation}", evidence)
        updated.question = None
        updated.answered_kinds = sorted({*updated.answered_kinds, question.kind})
        updated = reassess(session, updated)
        session.put(updated)
        session.invalidate_run()
        session.log("answer", f"{rid}: {reply}")
        session.data["chat"].extend([
            {"role": "assistant", "rule_id": rid, "content": question.text},
            {"role": "user", "rule_id": rid, "content": reply},
        ])
        session.save()
        return updated


def reopen(session: Session, rid: str) -> Rule:
    """마지막 답변을 취소하고 확인 질문을 다시 연다. 답하기 전 규칙 상태로 되돌린다."""
    with session.lock:
        current = session.rule(rid)
        record = next((a for a in reversed(session.data["answers"])
                       if a["rule"] == rid and a.get("before") and not a.get("reopened")), None)
        if record is None:
            raise ValueError("다시 선택할 수 있는 답변이 없습니다.")
        if current.question and current.question.kind == record.get("kind"):
            raise ValueError("이미 확인 질문이 열려 있습니다.")
        restored = Rule.model_validate(record["before"])
        restored.version = current.version + 1
        restored.run = None
        restored.history = [*current.history, {"version": restored.version, "at": now(), "by": "user",
                                               "note": f"답변 취소: {record['answer']}", "before": summarize(current),
                                               "after": summarize(restored)}]
        record["reopened"] = True
        session.put(restored)
        session.invalidate_run()
        session.log("reopen", f"{rid}: {record['answer']} 취소")
        session.save()
        return restored


def reopenable(session: Session) -> list[dict]:
    """다시 선택할 수 있는 답변 목록 (규칙마다 가장 최근 답변, 지금 질문이 닫혀 있는 규칙만)."""
    latest = {}
    for record in session.data["answers"]:
        latest[record["rule"]] = record
    items = []
    for rid, record in latest.items():
        if not record.get("before") or record.get("reopened") or rid not in session.data["rules"]:
            continue
        rule = session.rule(rid)
        # 답한 뒤 다른 종류의 질문(예: 단위를 잘못 골라 생긴 이상치 질문)이 열려 있어도 앞 답변은 다시 고를 수 있다
        if rule.question is None or rule.question.kind != record.get("kind"):
            items.append({"rule": rid, "file": rule.file, "target": rule.target, "kind": record.get("kind"),
                          "answer": record["answer"], "at": record["at"]})
    return items


def edit(session: Session, rid: str, patch: dict, note: str = "사용자 직접 수정", by: str = "user") -> Rule:
    with session.lock:
        rule = session.rule(rid)
        columns = session.headers.get(rule.file) or next(f["columns"] for f in session.data["files"]
                                                          if f["name"] == rule.file)
        if "params" in patch and isinstance(patch["params"], dict) and "table" in patch["params"]:
            table = patch["params"]["table"]
            if table is not None:
                if not isinstance(table, dict):
                    raise ValueError("표준값 연결은 Source 값과 표준값 쌍으로 입력하세요.")
                taxonomy = session.taxonomies.get(rule.target)
                if taxonomy:
                    allowed = set(taxonomy.values)
                    table = {key: taxonomy.resolve(value) or value if isinstance(value, str) else value
                             for key, value in table.items()}
                    if any(value is not None and (not isinstance(value, str) or value not in allowed)
                           for value in table.values()):
                        raise ValueError("분류표에 있는 표준값을 선택하세요.")
                merged = {**(rule.params.table or {}), **table}
                origin = {**(rule.params.table_origin or {}), **{k: by for k in table}}
                patch = {**patch, "params": {**patch["params"], "table": merged, "table_origin": origin}}
        evidence = None
        if by == "user":
            # 질문이 걸린 규칙을 직접 고치면 그 수정이 곧 질문에 대한 답이다. (같은 질문을 다시 묻지 않는다)
            kind = rule.question.kind if rule.question else "edit"
            evidence = None
            if rule.question:
                rule.answered_kinds = sorted({*rule.answered_kinds, kind})   # 질문이 걸린 규칙을 고치면 그 질문에 답한 것으로 본다
        updated = apply_patch(rule, patch, columns, by, note, evidence)
        updated.question = None
        updated = reassess(session, updated)
        session.put(updated)
        session.invalidate_run()
        session.log("edit", f"{rid}: {note}")
        session.save()
        return updated


def approve(session: Session, rid: str, approved: bool = True) -> Rule:
    with session.lock:
        rule = session.rule(rid)
        if approved:
            if rule.status in ("NEEDS_CONFIRMATION", "CONFLICT"):
                raise ValueError("확인 질문에 먼저 답해야 승인할 수 있습니다.")
            if rule.status == "UNMAPPED" or not rule.sources:
                raise ValueError("매핑되지 않은 규칙은 승인할 수 없습니다.")
            rule.status = "APPROVED"
            rule.history.append({"version": rule.version, "at": now(), "by": "user", "note": "승인",
                                 "before": summarize(rule), "after": summarize(rule)})
        elif rule.status in ("APPROVED", "FAILED"):
            rule.status = "READY"
            rule.history.append({"version": rule.version, "at": now(), "by": "user", "note": "승인 취소",
                                 "before": summarize(rule), "after": summarize(rule)})
        session.put(rule)
        session.invalidate_run()
        session.log("approve" if approved else "unapprove", rid)
        session.save()
        return rule


def approve_ready(session: Session) -> int:
    """검토 대기 규칙을 한 번에 승인한다. 단, 근거가 약한(이름만 일치한) 규칙은 하나씩 확인하도록 제외한다."""
    count = 0
    for rule in session.rules():
        if rule.status == "READY" and rule.sources and rule.strength != "weak":
            approve(session, rule.id)
            count += 1
    return count


def preserve_source_column(session: Session, file: str, column: str, preserve: bool) -> None:
    with session.lock:
        info = next((item for item in session.data["files"] if item["name"] == file), None)
        if info is None or column not in info["columns"]:
            raise KeyError("Source column을 찾을 수 없습니다.")
        if preserve and (column in session.schema["properties"] or column == "_source"):
            raise ValueError("Target Schema 또는 출처 컬럼과 이름이 겹쳐 Source 이름으로 추가할 수 없습니다.")
        selected = set(info.get("preserved_columns", []))
        if preserve:
            selected.add(column)
        else:
            selected.discard(column)
        columns = [name for name in info["columns"] if name in selected]
        if columns != info.get("preserved_columns", []):
            info["preserved_columns"] = columns
            session.invalidate_run()
            session.log("source_column", f"{file} · {column}: {'Source 유지' if preserve else '유지 취소'}")
            session.save()


def rule_preview(session: Session, rid: str, rule: Rule | None = None) -> list[dict]:
    rule = rule or session.rule(rid)
    if not rule.sources:
        return []
    return preview(rule, session.file_rows(rule.file), session.taxonomies.get(rule.target))


# ───────────────────────── 실행·검증·결과 ─────────────────────────

def id_target(schema: dict) -> str | None:
    properties = schema.get("properties", {})
    if "id" in properties:
        return "id"
    return next((t for t in properties if t.casefold().endswith("_id") or t.casefold() == "identifier"), None)


def write_csv(path: Path, headers: list[str], rows: list[dict]) -> None:
    buffer = io.StringIO()
    writer = csv.DictWriter(buffer, fieldnames=headers, extrasaction="ignore", lineterminator="\n")
    writer.writeheader()
    writer.writerows(rows)
    path.write_text(buffer.getvalue(), encoding="utf-8")


def execute(session: Session, *, require_approval: bool = False) -> dict:
    """매핑된 규칙을 모두 전체 데이터에 적용하고 검증한다. (승인 단계 없음) Source를 정하지 못한 Target은 비워 두고 보고한다."""
    with session.lock:
        if not mapping_done(session):
            raise ValueError("먼저 STEP 03에서 매핑을 시작하세요.")
        if require_approval:
            readiness = session.run_readiness(session.rules())
            if not readiness["ready"]:
                raise ValueError("적용할 규칙이 없습니다. Source column을 매핑하거나 유지할 Source column을 선택하세요.")
        properties = list(session.schema["properties"])
        reports, combined = [], []
        combined_extras = {}
        out_dir = session.folder / "output"
        out_dir.mkdir(exist_ok=True)
        for info in session.data["files"]:
            name = info["name"]
            preserved_columns = info.get("preserved_columns", [])
            combined_extras.update(dict.fromkeys(preserved_columns))
            rows = session.file_rows(name)
            output = [{column: row[column] for column in preserved_columns} for row in rows]
            file_rules = [r for r in session.rules() if r.file == name]
            for rule in file_rules:
                if rule.sources and rule.transform != "none" and rule.status not in ("UNMAPPED", "CONFLICT"):
                    try:
                        values, stats = run_rule(rule, rows, session.taxonomies.get(rule.target))
                        failed_rate = stats["failed"] / max(1, stats["converted"] + stats["failed"])
                        if failed_rate >= 0.5:
                            rule.status = "FAILED"
                        elif rule.status == "FAILED":
                            rule.status = "READY"
                    except Exception as exc:  # 예상하지 못한 오류도 규칙 단위로 격리한다
                        values, stats = [""] * len(rows), {"failed": len(rows), "errors": [str(exc)[:200]]}
                        rule.status = "FAILED"
                    rule.run = {k: v for k, v in stats.items()}
                    session.put(rule)
                    if rule.status != "FAILED":
                        for out, value in zip(output, values):
                            out[rule.target] = value
                    else:
                        rule.run["note"] = "실패율이 높아 결과에 반영하지 않았습니다."
                        session.put(rule)
            for out in output:
                for target in properties:
                    out.setdefault(target, "")
            file_rules = [r for r in session.rules() if r.file == name]
            report = validate_file(session.schema, name, session.headers[name], rows, output, file_rules,
                                   session.taxonomies, id_target(session.schema), preserved_columns)
            reports.append(report)
            stem = name.rsplit(".", 1)[0]
            write_csv(out_dir / f"{stem}_standardized.csv", [*properties, *preserved_columns], output)
            combined += [{"_source": name, **o} for o in output]
        write_csv(out_dir / "combined_standardized.csv", ["_source", *properties, *combined_extras], combined)
        summary = summarize_reports(reports)
        session.data["run"] = {"at": now(), "summary": summary, "reports": reports,
                               "samples": run_samples(session)}
        write_outputs(session)
        session.log("run", f"실행·검증 완료 · 보류 {summary['held']}개 · 제약 위반율 "
                           f"{summary['constraint_violation_rate']:.1%}")
        session.save()
        return session.data["run"]


def run_samples(session: Session) -> dict:
    """결과 화면의 전후 비교 표: 승인된 규칙마다 바뀐 값 몇 개."""
    samples = {}
    for rule in session.rules():
        if applies(rule):
            samples[rule.id] = rule_preview(session, rule.id, rule)[:5]
    return samples


def rules_document(session: Session) -> dict:
    return {"session": session.id, "created": session.data["created"], "exported": now(),
            "schema_title": session.schema.get("title"),
            "preserved_columns": {item["name"]: item["preserved_columns"] for item in session.data["files"]
                                  if item.get("preserved_columns")},
            "rules": [r.model_dump() for r in session.rules()], "answers": session.data["answers"]}


def report_markdown(session: Session) -> str:
    run = session.data["run"]
    if not run:
        return "# 검증 보고서\n\n아직 실행하지 않았습니다.\n"
    s = run["summary"]
    lines = ["# SchemaBridge 검증 보고서", "", f"- 세션: {session.id}", f"- 실행 시각: {run['at']}",
             f"- 최종 승인: {session.data['finalized']['at'] if session.data['finalized'] else '미승인'}", "",
             "## 전체 요약", "", "| 지표 | 값 |", "| --- | --- |",
             f"| 행 보존율 | {s['row_preservation']:.1%} ({s['rows_out']}/{s['rows_in']}) |",
             f"| 제약 위반율 | {s['constraint_violation_rate']:.2%} |",
             f"| 의도하지 않은 신규 결측률 | {s['unexpected_null_rate']:.2%} |",
             f"| 승인 규칙 추적률 | {s['traceability']:.0%} |",
             f"| 보류된 Target | {s['held']}개 |",
             f"| 필수 값 누락 | {s.get('required_missing', '—')} |",
             f"| 완전 검증 여부 | {'예' if s['fully_verified'] else '아니오 (보류·위반 항목 있음)'} |", ""]
    for report in run["reports"]:
        loss = report["information_loss"]
        lines += [f"## {report['file']}", "",
                  f"- 행: {report['rows_in']} → {report['rows_out']}, 중복 식별자: {report['duplicate_ids']}",
                  f"- Source 그대로 유지: {', '.join(loss.get('preserved_columns', [])) or '없음'}",
                  f"- 제외된 Source column(Source 파일에는 그대로 있음): {', '.join(loss['excluded_columns']) or '없음'}",
                  f"- 반올림 {loss['rounded_cells']} · 표준값 미일치 {loss['unmatched_cells']} · 변환 실패 {loss['failed_cells']}",
                  f"- 보류: {', '.join(h['target'] + '(' + h['status'] + ')' for h in report['held']) or '없음'}", "",
                  "| Target | 상태 | 채움 | 위반 | 신규 결측 | 주요 문제 |", "| --- | --- | --- | --- | --- | --- |"]
        for target, col in report["columns"].items():
            problem = "; ".join(f"{p['reason']} {p['count']}건" for p in col["problems"][:2]) or "-"
            lines.append(f"| {target} | {col['status']} | {col['filled']} | {col['violations']} | "
                         f"{col['unexpected_nulls']} | {problem} |")
        lines.append("")
    lines += ["## 규칙과 근거", ""]
    for rule in session.rules():
        lines.append(f"- **{rule.file} / {rule.target}** [{rule.status} v{rule.version}] {summarize(rule)}")
        for ev in rule.evidence[-3:]:
            lines.append(f"  - {ev.kind} · {ev.ref}: {ev.text[:160]}")
    return "\n".join(lines) + "\n"


def write_outputs(session: Session) -> None:
    out = session.folder / "output"
    (out / "rules.json").write_text(json.dumps(rules_document(session), ensure_ascii=False, indent=1), encoding="utf-8")
    if session.data["run"]:
        report = {"summary": session.data["run"]["summary"], "reports": session.data["run"]["reports"],
                  "finalized": session.data["finalized"], "log": session.data["log"]}
        (out / "report.json").write_text(json.dumps(report, ensure_ascii=False, indent=1), encoding="utf-8")
        (out / "report.md").write_text(report_markdown(session), encoding="utf-8")


def finalize(session: Session) -> dict:
    with session.lock:
        if not session.data["run"]:
            raise ValueError("먼저 변환·검증을 실행하세요.")
        summary = session.data["run"]["summary"]
        session.data["finalized"] = {"at": now(), "fully_verified": summary["fully_verified"], "held": summary["held"]}
        session.log("finalize", "최종 승인" + ("" if summary["fully_verified"] else " (보류·위반 항목 포함)"))
        write_outputs(session)
        session.save()
        return session.data["finalized"]


DOWNLOADS = {"rules": ("rules.json", "application/json"), "report": ("report.json", "application/json"),
             "report_md": ("report.md", "text/markdown"), "combined": ("combined_standardized.csv", "text/csv")}


def download_path(session: Session, kind: str, file: str | None) -> tuple[Path, str, str]:
    out = session.folder / "output"
    if kind == "rules":
        write_outputs(session)
    elif not session.data["run"]:
        raise KeyError("먼저 변환·검증을 실행하세요.")
    if kind == "file":
        if file not in {f["name"] for f in session.data["files"]}:
            raise KeyError("파일을 찾을 수 없습니다.")
        name = f"{file.rsplit('.', 1)[0]}_standardized.csv"
        mime = "text/csv"
    elif kind in DOWNLOADS:
        name, mime = DOWNLOADS[kind]
    else:
        raise KeyError("지원하지 않는 다운로드입니다.")
    path = out / name
    if not path.exists():
        raise KeyError("먼저 변환·검증을 실행하세요.")
    return path, name, mime
