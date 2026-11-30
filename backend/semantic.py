"""이름이 같아도 뜻이 다를 수 있다: 승인 전에 '의미'를 한 번 더 확인한다. (기획서 7.5)

rules.assess()가 단위·후보 충돌·날짜 순서를 본 뒤, READY로 남은 규칙에 대해 다음을 한다.

1) Source file metadata 대조: Source column의 Source file metadata 설명이 이 Target보다 다른 Target에 훨씬 가까우면 묻는다.
   (예: forbes의 company 정의 'Company name as listed by Forbes'를 id에 매핑하면 → name에 더 가깝다)
2) 값 검사: 규칙을 전체 데이터(최대 5,000행)에 미리 적용해 Target 제약(타입·범위·형식·표준 분류) 통과율을 잰다.
   80% 미만이면 실행 전에 묻는다. (실행 후 검증에서야 드러나는 것을 막는다)
3) 근거 강도: strong / medium / weak. 이름만 일치한 규칙(weak)은 '모두 승인'에서 빼고 하나씩 확인하게 한다.

업무상 의미(예: 부가세 포함 여부)는 값만 봐서는 알 수 없으므로, 남는 불확실성은 Source file metadata나 사용자 답변으로만 확정한다.
"""
from .engine import CellError, apply_cell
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
        checked += 1
        try:
            value, note = apply_cell(rule, row, taxonomy)
        except CellError:
            value, note = "", "failed"
        if note == "unmatched" and rule.transform == "lookup" and rule.params.on_missing == "keep":
            kept += 1          # 맞는 표준값이 없어 일부러 원본을 유지한 값: 의미 확인 질문의 근거로 세지 않는다
            continue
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
    rule.strength, rule.check["strength_reason"] = strength_of(rule)
    if rule.status != "READY" or "meaning" in rule.answered_kinds:
        return rule
    rate = rule.check["pass_rate"]
    if rate is not None and rule.check["checked"] >= MIN_VALUES and rate < PASS_RATE:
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
