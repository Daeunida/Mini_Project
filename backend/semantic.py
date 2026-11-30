"""이름이 같아도 뜻이 다를 수 있다: 승인 전에 '의미'를 한 번 더 확인한다. (기획서 7.5)

rules.assess()가 단위·후보 충돌·날짜 순서를 본 뒤, READY로 남은 규칙에 대해 다음을 한다.

1) Source file metadata 대조: Source column의 Source file metadata 설명이 이 Target보다 다른 Target에 훨씬 가까우면 묻는다.
   (예: forbes의 company 정의 'Company name as listed by Forbes'를 id에 매핑하면 → name에 더 가깝다)
2) 값 검사: 규칙을 전체 데이터(최대 5,000행)에 미리 적용해 Target 제약(타입·범위·형식·표준 분류) 통과율을 잰다.
   80% 미만이면 실행 전에 묻는다. (실행 후 검증에서야 드러나는 것을 막는다)
3) 근거 강도: strong / medium / weak. 이름만 일치한 규칙(weak)은 '모두 승인'에서 빼고 하나씩 확인하게 한다.

업무상 의미(예: 부가세 포함 여부)는 값만 봐서는 알 수 없으므로, 남는 불확실성은 Source file metadata나 사용자 답변으로만 확정한다.
"""
import math
import statistics

from .engine import CellError, apply_cell, to_number
from .knowledge import KnowledgeBase, Taxonomy
from .rules import Option, Question, Rule
from .validation import check_value

CHECK_ROWS = 5000
PASS_RATE = 0.8
MIN_VALUES = 5


def review_shared_numeric_sources(rules: list[Rule], properties: dict) -> None:
    """값 검사를 통과해도 하나의 Source 숫자 컬럼을 여러 Target에 쓸 근거를 확인한다."""
    by_source: dict[str, list[Rule]] = {}
    for rule in rules:
        if len(rule.sources) == 1 and properties[rule.target].get("type") in ("integer", "number"):
            by_source.setdefault(rule.sources[0], []).append(rule)
    for source, group in by_source.items():
        if len(group) < 2:
            continue
        for rule in group:
            if rule.status != "READY" or rule.strength == "strong":
                continue
            others = ", ".join(other.target for other in group if other.id != rule.id)
            rule.status = "CONFLICT"
            rule.question = Question(
                kind="conflict",
                text=(f"Source '{source}'가 '{rule.target}'와 다른 Target({others})에 함께 제안되었습니다. "
                      "값의 형식이나 범위가 맞아도 어떤 의미의 숫자인지는 확인할 수 없습니다. "
                      f"'{source}'를 '{rule.target}'에 사용하시겠어요?"),
                options=[Option(label=f"{rule.target}에 사용", patch={}),
                         Option(label="이 Target에 매핑하지 않음", patch={"sources": [], "transform": "none"})],
            )


def value_check(rule: Rule, definition: dict, rows: list[dict], taxonomy: Taxonomy | None) -> dict:
    """규칙을 미리 적용해 Target 제약을 지키는 비율을 잰다. Source가 빈 값인 행은 세지 않는다."""
    checked = passed = kept = 0
    problems: dict[str, list[str]] = {}
    for row in rows[:CHECK_ROWS]:
        if not any(row.get(s, "").strip() for s in rule.sources):
            continue
        try:
            value, note = apply_cell(rule, row, taxonomy)
        except CellError:
            value, note = "", "failed"
        if note == "overridden" or (note == "unmatched" and rule.transform == "lookup" and rule.params.on_missing == "keep"):
            kept += 1          # 사용자가 처리했거나 일부러 원본을 유지한 값: 검사 대상(checked)에서 뺀다
            continue
        checked += 1
        problem = "변환 실패" if note == "failed" else ("빈 값이 됨" if not value else
                                                       check_value(value, definition, taxonomy))
        if problem:
            problems.setdefault(problem, []).append(" | ".join(row.get(s, "") for s in rule.sources)[:60])
        else:
            passed += 1
    top = sorted(problems.items(), key=lambda x: -len(x[1]))[:3]
    return {"checked": checked, "passed": passed, "kept": kept, "pass_rate": passed / checked if checked else None,
            "problems": [{"reason": r, "count": len(v), "examples": list(dict.fromkeys(v))[:3]} for r, v in top]}


CONFIDENCE_TO_STRENGTH = {"high": "strong", "medium": "medium", "low": "weak"}


def strength_of(rule: Rule) -> tuple[str, str]:
    """근거 강도는 LLM이 매긴 확신도만으로 정한다. (사용자 답변·승인과는 별개)"""
    if rule.confidence:
        return CONFIDENCE_TO_STRENGTH[rule.confidence], rule.confidence_reason
    return "weak", "AI 확신도 없음 (평가용 로컬 규칙)"


def review(rule: Rule, properties: dict, kb: KnowledgeBase | None, dataset: str, rows: list[dict],
           taxonomy: Taxonomy | None) -> Rule:
    """근거 강도(= AI 확신도)를 매기고, 값 검사로 Target 형식에 맞지 않는 값이 많으면 확인 질문을 만든다."""
    if not rule.sources or rule.transform == "none":
        rule.check, rule.strength = None, "weak"
        return rule
    definition = properties[rule.target]
    rule.check = value_check(rule, definition, rows, taxonomy)
    rule.missing = missing_stats(rule, definition, rows, taxonomy)
    rule.unlinked = unlinked_stats(rule, rows, taxonomy)
    rule.strength, rule.check["strength_reason"] = strength_of(rule)
    if rule.status != "READY" or "meaning" in rule.answered_kinds:
        return rule
    rate = rule.check["pass_rate"]
    if rate is not None and rule.check["checked"] >= MIN_VALUES and rate < PASS_RATE and rule.check["problems"]:
        problem = rule.check["problems"][0]
        hint = " Taxonomy 매칭표를 보완하면 해결될 수 있습니다." if rule.transform == "lookup" else ""
        rule.status, rule.question = "NEEDS_CONFIRMATION", Question(
            kind="meaning",
            text=(f"{rule.sources[0]}를 '{rule.target}'에 넣으면 값 {rule.check['checked']:,}개 중 {1 - rate:.0%}가 Target column 제약을 "
                  f"어깁니다 (주된 문제: {problem['reason']}, 예: {', '.join(problem['examples'])}). "
                  f"이 Source column이 '{rule.target}'의 의미가 맞나요?{hint}"),
            options=[Option(label="맞습니다, 위반 값은 검증 보고서에 남김", patch={}),
                     Option(label="이 컬럼은 매핑하지 않음", patch={"sources": [], "transform": "none"})])
    return rule


# ───────────────────────── 데이터 품질: 빈 값 · 이상치 ─────────────────────────

ID_LIKE = ("id", "name", "url", "uri", "title")


def converted_numbers(rule: Rule, rows: list[dict], taxonomy: Taxonomy | None, label_column: str | None = None):
    """규칙을 적용한 숫자 값 [(Source 원래 값, 결과 숫자, 행 이름)]. 사용자가 이미 처리한 값은 뺀다."""
    out = []
    for row in rows:
        raw = row.get(rule.sources[0], "").strip()
        if not raw or (rule.params.overrides and raw in rule.params.overrides):
            continue
        try:
            value, _ = apply_cell(rule, row, taxonomy)
            out.append((raw, float(value), (row.get(label_column) or "").strip() if label_column else ""))
        except (CellError, ValueError, TypeError):
            continue
    return out


def missing_stats(rule: Rule, definition: dict, rows: list[dict], taxonomy: Taxonomy | None) -> dict | None:
    """빈 값 수와 채우기 후보 통계값(결과 값 기준). 빈 값이 없으면 None."""
    if not rule.sources or rule.transform in ("none", "concatenate") or not rows:
        return None
    count = sum(1 for row in rows if not row.get(rule.sources[0], "").strip())
    if not count:
        return None
    stats = {"count": count, "rate": count / len(rows), "mean": None, "median": None, "mode": None,
             "fillable": not any(word in rule.target.casefold() for word in ID_LIKE) and definition.get("type") != "array"}
    values = []
    for row in rows:
        if row.get(rule.sources[0], "").strip():
            try:
                value, _ = apply_cell(rule.model_copy(update={"params": rule.params.model_copy(update={"overrides": None})}), row, taxonomy)
            except CellError:
                continue
            if value:
                values.append(value)
    if not values:
        return stats
    stats["mode"] = max(set(values), key=values.count) if len(values) < 5000 else statistics.mode(values)
    if definition.get("type") in ("integer", "number"):
        numbers = sorted(float(v) for v in values if is_number(v))
        if numbers:
            as_int = definition["type"] == "integer"
            fmt = (lambda x: str(int(round(x)))) if as_int else (lambda x: f"{x:g}")
            stats["mean"], stats["median"] = fmt(statistics.fmean(numbers)), fmt(statistics.median(numbers))
    return stats


def unlinked_stats(rule: Rule, rows: list[dict], taxonomy: Taxonomy | None) -> dict | None:
    """Taxonomy 규칙: 표준값에 연결되지 못해 원본을 유지하는 값이 전체(값 있는 행) 중 얼마인지."""
    if rule.transform != "lookup" or not rule.sources or not taxonomy:
        return None
    values: set[str] = set()
    hit = total = 0
    for row in rows:
        raw = row.get(rule.sources[0], "").strip()
        if not raw:
            continue
        total += 1
        try:
            _, note = apply_cell(rule, row, taxonomy)
        except CellError:
            note = "unmatched"
        if note == "unmatched":
            hit += 1
            values.add(raw)
    return {"values": len(values), "rows": hit, "total": total}


def is_number(text: str) -> bool:
    try:
        float(text)
        return True
    except ValueError:
        return False


def detect_outliers(rule: Rule, definition: dict, rows: list[dict], taxonomy: Taxonomy | None,
                    label_column: str | None) -> None:
    """숫자 Target: 대부분 값과 자릿수가 크게 다르거나 Target 범위를 벗어난 값을 찾아 사용자에게 묻는다."""
    rule.outliers, rule.outlier_total = [], 0
    if definition.get("type") not in ("integer", "number") or not rule.sources \
            or rule.transform not in ("cast", "scale", "passthrough"):
        return
    values = converted_numbers(rule, rows, taxonomy, label_column)
    rule.outlier_total = len(values)
    # 기준: Target 범위(최소·최대)를 벗어나거나, 대부분 값(중앙값)과 1,000배 이상 차이 나는 값
    # (회사 규모처럼 원래 수십~수백 배 차이 나는 값은 이상치로 보지 않는다. 단위 실수는 보통 천·백만·10억 배 차이)
    logs = sorted(math.log10(x) for _, x, _ in values if x > 0)
    lo = hi = None
    if len(logs) >= 20:
        center = logs[len(logs) // 2]
        lo, hi = center - 3, center + 3
    minimum, maximum = definition.get("minimum"), definition.get("maximum")
    found: dict[str, dict] = {}
    for raw, x, label in values:
        small = (minimum is not None and x < minimum) or (lo is not None and 0 < x and math.log10(x) < lo)
        large = (maximum is not None and x > maximum) or (hi is not None and x > 0 and math.log10(x) > hi)
        if not (small or large):
            continue
        item = found.setdefault(raw, {"value": raw, "result": x, "label": label, "kind": "small" if small else "large",
                                      "count": 0, "over_limit": (maximum is not None and x > maximum) or (minimum is not None and x < minimum)})
        item["count"] += 1
    rule.outliers = sorted(found.values(), key=lambda o: (o["kind"], o["result"]))[:300]
    if not rule.outliers or rule.status != "READY" or "outlier" in rule.answered_kinds:
        return
    small = [o for o in rule.outliers if o["kind"] == "small"]
    large = [o for o in rule.outliers if o["kind"] == "large"]
    normal = sorted(x for _, x, _ in values if x > 0)
    middle = normal[len(normal) // 2] if normal else None
    as_int = definition["type"] == "integer"
    fmt = (lambda x: str(int(round(x)))) if as_int else (lambda x: f"{x:g}")
    examples = lambda items: ", ".join(f"{o['label'] or '?'} {o['value']}" for o in items[:3])
    parts = []
    if small:
        parts.append(f"너무 작은 값 {sum(o['count'] for o in small)}개 (예: {examples(small)})")
    if large:
        parts.append(f"너무 큰 값 {sum(o['count'] for o in large)}개 (예: {examples(large)})")
    blank = {o["value"]: None for o in rule.outliers}
    options = [Option(label="그대로 유지 (검증 보고서에 남김)", patch={"params": {"overrides": dict(rule.params.overrides or {})}}),
               Option(label="이상치를 모두 빈칸으로", patch={"params": {"overrides": {**(rule.params.overrides or {}), **blank}}})]
    if small and middle:
        # 작은 값을 대부분 값의 크기로 맞추는 배율 (예: 십억 단위로 적힌 값 → ×1e9)
        typical_small = sorted(o["result"] for o in small if o["result"] > 0)
        if typical_small:
            factor = min((1e3, 1e6, 1e9), key=lambda f: abs(math.log10(typical_small[len(typical_small) // 2] * f) - math.log10(middle)))
            base = rule.params.factor if rule.transform == "scale" and rule.params.factor else 1
            fixed = {o["value"]: fmt(to_number(o["value"]) * base * factor) for o in small}   # 반올림 전 원래 값 기준
            word = {1e3: "천", 1e6: "백만", 1e9: "10억"}[factor]
            options.insert(1, Option(label=f"작은 값은 {word} 단위로 보고 ×{factor:,.0f}" + (", 큰 값은 빈칸" if large else ""),
                                     patch={"params": {"overrides": {**(rule.params.overrides or {}), **fixed,
                                                                     **{o['value']: None for o in large}}}}))
    rule.status, rule.question = "NEEDS_CONFIRMATION", Question(
        kind="outlier", options=options,
        text=(f"{rule.sources[0]} 값 대부분은 {human_number(middle) if middle else '?'} 안팎인데, 크기가 크게 다른 값이 있습니다: "
              + " · ".join(parts) + ". 단위가 다르게 적혔거나 데이터 오류일 수 있습니다. 어떻게 처리할까요?"))


def human_number(number: float) -> str:
    for size, word in ((1e12, "조"), (1e8, "억"), (1e4, "만")):
        if abs(number) >= size:
            return f"{number / size:,.1f}{word}"
    return f"{number:,.0f}"
