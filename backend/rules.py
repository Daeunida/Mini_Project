"""변환 규칙의 데이터 구조와 '언제 사용자에게 물어볼지'를 정하는 정책.

규칙 하나 = Source 파일 하나의 Target column 하나.
  예) forbes.csv / assets ← asset_value, scale ×1, 근거: 사용자 답변, APPROVED v2

상태(기획서 10장):
  READY              검토 대기 (사용자가 승인하면 실행 가능)
  NEEDS_CONFIRMATION 확인 필요 (질문에 답하기 전에는 승인 불가)
  CONFLICT           후보 충돌 (Source 후보가 여럿)
  UNMAPPED           미매핑
  APPROVED           승인됨 (이 상태만 실제 변환에 쓰인다)
  FAILED             실행 실패
"""
import math
import re
from datetime import datetime, timezone
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from .knowledge import KnowledgeBase, unit_scale

Transform = Literal["passthrough", "cast", "scale", "date_format", "lookup",
                    "clean_text", "concatenate", "split", "none"]
Status = Literal["READY", "NEEDS_CONFIRMATION", "CONFLICT", "UNMAPPED", "APPROVED", "FAILED"]

TRANSFORM_LABELS = {
    "passthrough": "값 유지", "cast": "타입 변환", "scale": "단위 환산", "date_format": "날짜 통일",
    "lookup": "코드·표준값 치환", "clean_text": "텍스트 정리", "concatenate": "컬럼 결합",
    "split": "목록 분리", "none": "매핑 안 함",
}
DEFAULT_DATE_FORMATS = ["%Y-%m-%d", "%Y", "%Y-%m", "%Y/%m/%d", "%B %d, %Y", "%b %d, %Y", "%d %B %Y", "%d %b %Y"]
AMBIGUOUS_DATE = re.compile(r"^\s*(\d{1,2})[/.](\d{1,2})[/.](\d{2,4})\s*$")
UNIT_IN_TEXT = re.compile(r"(US\$|USD|EUR|KRW|원|달러|\bkg\b|\bg\b|\bkm\b|\bm\b|\bcm\b|\bmm\b|\bml\b|\bl\b)", re.I)
VAGUE_UNITS = {"", "monetary amount", "amount", "number", "numeric", "value", "string"}


class Params(BaseModel):
    """변환 함수에 넘기는 값. 필요한 항목만 채운다."""
    model_config = ConfigDict(extra="forbid")
    cast_to: Literal["integer", "number", "string"] | None = None
    factor: float | None = None                       # scale: Source × factor = Target
    input_formats: list[str] | None = None            # date_format: 시도할 strptime 형식
    separator: str | None = None                      # concatenate/split 구분자 ("auto"는 자동 판별)
    remove_suffixes: list[str] | None = None          # clean_text: 끝에서 지울 법인 형태 등
    remove_parenthetical: bool | None = None          # clean_text: 끝의 (괄호 설명) 제거
    strip_footnotes: bool | None = None               # lookup: [a] 같은 각주 표시 제거
    taxonomy: str | None = None                       # lookup: 표준 분류표 파일명
    table: dict[str, str | None] | None = None        # lookup: Source 값 → 표준 값 (None은 매핑 불가)
    table_origin: dict[str, str] | None = None        # lookup: 각 항목을 누가 정했는지 (ai/user/taxonomy)
    table_note: dict[str, str] | None = None          # lookup: 각 항목의 AI 확신도·이유 (화면 표시용)
    on_missing: Literal["keep", "null"] | None = None # lookup: 표에 없는 값 처리
    overrides: dict[str, str | None] | None = None    # 이상치 처리: Source 원래 값 → 결과 값 (None은 빈칸)
    fill_missing: Literal["mean", "median", "mode", "value"] | None = None  # 빈 값 채우기 방식 (None은 빈칸 유지)
    fill_value: str | None = None                     # 빈 값에 넣을 실제 값 (통계값은 고를 때 계산해 둔다)


class Evidence(BaseModel):
    kind: Literal["schema", "document", "sample", "user_answer", "ai", "system"]
    ref: str
    text: str


class Option(BaseModel):
    label: str
    patch: dict | None = None    # 선택하면 규칙에 적용할 변경. None이면 AI가 답변을 해석해 수정안을 만든다.


class Question(BaseModel):
    kind: Literal["conflict", "unit", "date_order", "meaning", "ai", "standard_values", "outlier"]
    text: str
    options: list[Option] = Field(default_factory=list)
    answer: str | None = None


class Rule(BaseModel):
    id: str
    file: str
    target: str
    candidates: list[str] = Field(default_factory=list)
    sources: list[str] = Field(default_factory=list)
    transform: Transform = "none"
    params: Params = Field(default_factory=Params)
    source_unit: str | None = None
    target_unit: str | None = None
    status: Status = "UNMAPPED"
    reason: str = ""
    question: Question | None = None
    evidence: list[Evidence] = Field(default_factory=list)
    origin: Literal["ai", "local"] = "local"
    version: int = 1
    history: list[dict] = Field(default_factory=list)
    run: dict | None = None      # 마지막 실행 통계 (성공·실패 셀 수 등)
    check: dict | None = None    # 승인 전 값 검사·Source file metadata 대조 결과 (semantic.py)
    strength: Literal["strong", "medium", "weak"] = "weak"  # 근거 강도 = AI 확신도(high/medium/low). weak는 일괄 승인에서 제외
    confidence: Literal["high", "medium", "low"] | None = None   # LLM이 직접 매긴 확신도 (로컬 규칙은 None)
    confidence_reason: str = ""                                 # LLM이 쓴 확신도 이유
    answered_kinds: list[str] = Field(default_factory=list)     # 사용자가 이미 답한 질문 종류 (같은 질문을 다시 묻지 않기 위함)
    data_notes: list[str] = Field(default_factory=list)         # 서버가 데이터로 판단한 내용 (예: 단위 자동 판단 근거)
    ai_note: str | None = None                                  # AI의 참고 질문 (진행을 막지 않음)
    outliers: list[dict] = Field(default_factory=list)          # 이상치: [{value, result, label, kind, count}]
    outlier_total: int = 0                                      # 이상치 검사에 쓴 숫자 값 수 (비율의 분모)
    missing: dict | None = None                                 # 빈 값 수와 통계값 (mean·median·mode)
    unlinked: dict | None = None                                # Taxonomy 미연결: {values: 값 종류 수, rows: 행 수, total: 값 있는 행 수}
    missing_strategy: str | None = None                         # AI가 추천한 빈 값 처리 (keep·mean·median·mode)
    missing_reason: str = ""                                    # 그 이유


def applies(rule: "Rule") -> bool:
    """실행할 규칙인가: Source가 있고 변환이 있으며, 후보 충돌·실행 실패 상태가 아니면 적용한다. (승인 단계 없음)"""
    return bool(rule.sources) and rule.transform != "none" and rule.status not in ("UNMAPPED", "CONFLICT", "FAILED")


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def rule_id(file_index: int, target: str) -> str:
    return f"f{file_index}.{target}"


def summarize(rule: Rule) -> str:
    """규칙을 사람이 읽을 수 있는 한 줄 공식으로."""
    if rule.transform == "none" or not rule.sources:
        return "—"
    src = " + ".join(rule.sources)
    p = rule.params
    if rule.transform == "scale":
        return f"{rule.target} = {src} × {p.factor:g}" if p.factor is not None else f"{rule.target} = {src} × ?"
    if rule.transform == "cast":
        return f"{rule.target} = {p.cast_to or 'string'}({src})"
    if rule.transform == "date_format":
        return f"{rule.target} = YYYY-MM-DD({src})"
    if rule.transform == "lookup":
        size = len(p.table or {})
        base = f"표준값({src})" + (f" · {p.taxonomy}" if p.taxonomy else "")
        return f"{rule.target} = {base}" + (f" · 사전 {size}개" if size else "")
    if rule.transform == "clean_text":
        return f"{rule.target} = 정리({src})"
    if rule.transform == "concatenate":
        return f"{rule.target} = {src} (구분자 '{p.separator or ' '}')"
    if rule.transform == "split":
        return f"{rule.target} = 목록({src})"
    return f"{rule.target} = {src}"


# ───────────────────────── 규칙 수정 ─────────────────────────

PATCHABLE = {"sources", "transform", "params", "source_unit", "target_unit"}


def apply_patch(rule: Rule, patch: dict, columns: list[str], by: str, note: str,
                evidence: Evidence | None = None) -> Rule:
    """규칙을 수정하고 버전을 올린다. Target column(표준 스키마) 자체는 바꿀 수 없다."""
    unknown = set(patch) - PATCHABLE
    if unknown:
        raise ValueError(f"수정할 수 없는 항목입니다: {', '.join(sorted(unknown))} (Target Schema는 바꿀 수 없습니다)")
    data = rule.model_dump()
    before = summarize(rule)
    if "params" in patch:
        if not isinstance(patch["params"], dict):
            raise ValueError("params는 객체여야 합니다.")
        data["params"] = {**data["params"], **patch["params"]}
    for key in ("sources", "transform", "source_unit", "target_unit"):
        if key in patch:
            data[key] = patch[key]
    updated = Rule.model_validate(data)
    missing = [s for s in updated.sources if s not in columns]
    if missing:
        raise ValueError(f"Source에 없는 컬럼입니다: {', '.join(missing)}")
    if updated.transform != "none" and not updated.sources:
        raise ValueError("Source column을 하나 이상 선택하세요.")
    if updated.transform == "none":
        updated.sources = []
    if len(updated.sources) > 1 and updated.transform != "concatenate":
        raise ValueError("Source column 여러 개는 concatenate(결합)에서만 쓸 수 있습니다.")
    if updated.transform == "scale" and updated.params.factor is None:
        raise ValueError("scale에는 factor(배율)가 필요합니다.")
    if evidence:
        updated.evidence = [*updated.evidence, evidence]
    updated.version += 1
    updated.run = None
    updated.status = "UNMAPPED" if updated.transform == "none" else "READY"
    updated.history = [*rule.history, {"version": updated.version, "at": now(), "by": by,
                                       "note": note, "before": before, "after": summarize(updated)}]
    return updated


# ───────────────────────── 불확실성 정책 ─────────────────────────

def target_unit_of(definition: dict) -> str | None:
    match = UNIT_IN_TEXT.search(definition.get("description", "") + " " + definition.get("title", ""))
    return match.group(1) if match else None


def typical_value(definition: dict) -> float | None:
    """Target 값의 대표 크기: 숫자 예시의 중앙값. 예시가 없으면 None."""
    examples = [float(x) for x in definition.get("examples") or [] if isinstance(x, (int, float)) and x > 0]
    # 예시들의 기하평균 (예시가 적어도 한쪽 값에 끌려가지 않게)
    return 10 ** (sum(math.log10(x) for x in examples) / len(examples)) if examples else None


def set_factor(rule: Rule, factor: float, target_type: str) -> None:
    if factor == 1:
        rule.transform, rule.params.factor = "cast", None
        rule.params.cast_to = target_type
    else:
        rule.transform, rule.params.factor = "scale", factor
        rule.params.cast_to = rule.params.cast_to or ("integer" if target_type == "integer" else "number")


def human(number: float) -> str:
    for size, word in ((1e12, "조"), (1e8, "억"), (1e4, "만")):
        if abs(number) >= size:
            return f"{number / size:,.1f}{word}"
    return f"{number:,.0f}"


def assess(rule: Rule, definition: dict, profile: dict, kb: KnowledgeBase | None, dataset: str,
           rows: list[dict]) -> Rule:
    """근거가 부족하거나 충돌하면 실행을 보류하고 질문을 만든다. (위험 자동 변환 0%를 목표로 한다)

    AI가 만든 규칙이든 로컬 규칙이든 같은 정책을 거친다. 이미 같은 종류의 질문에 답했다면 다시 묻지 않는다.
    """
    answered = set(rule.answered_kinds)
    if rule.question and rule.question.kind not in answered and rule.status == "NEEDS_CONFIRMATION":
        return rule  # AI가 이미 질문을 만들었다

    # 1) 후보가 여럿이면 사용자가 고른다.
    if len(rule.candidates) > 1 and len(rule.sources) != 1 and rule.transform != "concatenate" \
            and "conflict" not in answered:
        options = [Option(label=f"{c} 사용", patch={"sources": [c]}) for c in rule.candidates]
        options.append(Option(label="매핑하지 않음", patch={"sources": [], "transform": "none"}))
        rule.status, rule.question = "CONFLICT", Question(
            kind="conflict", text=f"'{rule.target}'에 들어갈 Source column 후보가 {len(rule.candidates)}개입니다. "
                                  "어느 컬럼을 사용할까요?", options=options)
        return rule
    if not rule.sources or rule.transform == "none":
        rule.status = "UNMAPPED"
        return rule

    source = rule.sources[0]
    column = profile["columns"].get(source, {})
    rule.status, rule.question = "READY", None

    # 2) 숫자 목표: 단위·배율은 실제 값 크기와 Target 예시를 비교해 자동으로 정한다. (일부 이상한 값은 이상치 검토에서 묻는다)
    rule.data_notes = []
    if definition.get("type") in ("integer", "number") and rule.transform in ("cast", "scale", "passthrough") \
            and "unit" not in answered:
        target_unit = rule.target_unit or target_unit_of(definition)
        rule.target_unit = target_unit
        doc = kb.column_doc(dataset, source) if kb else None
        doc_unit = (doc.unit if doc else None) or rule.source_unit
        doc_factor = unit_scale(doc_unit)
        median, maximum = column.get("median"), column.get("max")
        limit = definition.get("maximum")
        typical = typical_value(definition)
        exclude = Option(label="이 컬럼은 매핑하지 않음", patch={"sources": [], "transform": "none"})
        keep = Option(label=f"값이 이미 {target_unit or 'Target 단위'}입니다 (×1)",
                      patch={"transform": "cast", "params": {"factor": None, "cast_to": definition["type"]}})
        value_range = (f"실제 값은 {human(column['min'])} ~ {human(maximum)} (중앙값 {human(median)})"
                       if median is not None else "숫자 값을 확인하지 못했습니다")
        rule.source_unit = doc_unit
        if median and median > 0 and typical:
            factors = sorted({1.0, 1e3, 1e6, 1e9} | ({doc_factor} if doc_factor else set()))
            gap = abs(math.log10(median) - math.log10(typical))
            # 예시는 대략적인 크기만 알려 주므로, 300배 이상 차이 날 때만 배율을 바꾼다 (그 아래는 원래 규모 차이로 본다)
            factor = 1.0 if gap < 2.5 else min(factors, key=lambda f: abs(math.log10(median * f) - math.log10(typical)))
            set_factor(rule, factor, definition["type"])
            note = (f"단위 자동 판단: Source 중앙값 {human(median)}, Target 예시 {human(typical)} → "
                    + ("값 그대로 (×1)" if factor == 1 else f"×{factor:g}"))
            if doc_factor and doc_factor != factor:
                note += f". metadata에는 '{doc_unit}'(×{doc_factor:g})로 적혀 있지만 실제 값 크기와 맞지 않아 따르지 않았습니다"
            rule.data_notes.append(note)
        elif doc_factor and median is not None:
            if limit is not None and maximum * doc_factor > limit:
                rule.status, rule.question = "NEEDS_CONFIRMATION", Question(
                    kind="unit",
                    text=(f"{'Source file metadata(' + doc.id + ')' if doc else 'AI'}는 Source column '{source}'의 단위를 "
                          f"'{doc_unit}'로 보았지만, {value_range}입니다. ×{doc_factor:g}를 하면 Target column 최댓값"
                          f"({human(limit)})을 넘습니다. 어떤 기준을 따를까요?"),
                    options=[keep, Option(label=f"'{doc_unit}' 기준 (×{doc_factor:g})",
                                          patch={"transform": "scale", "params": {"factor": doc_factor}}), exclude])
                return rule
            set_factor(rule, doc_factor, definition["type"])
            rule.data_notes.append(f"단위: metadata의 '{doc_unit}'에 따라 ×{doc_factor:g}")
        elif target_unit and median is not None and (doc_unit or "").strip().casefold() in VAGUE_UNITS:
            # Target 예시도 범위도 없어 크기를 비교할 수 없을 때만 묻는다
            rule.status, rule.question = "NEEDS_CONFIRMATION", Question(
                kind="unit",
                text=(f"Target column '{rule.target}'은 {target_unit} 단위입니다. Source column '{source}'의 단위·통화는 "
                      + (f"'{doc_unit}'로만 알려져 있어 배율을 정할 수 없습니다. " if doc_unit
                         else "업로드한 파일 어디에도 적혀 있지 않습니다. ")
                      + f"{value_range}. Source 값의 단위를 알려주세요."),
                options=[keep, Option(label="천 단위 (×1,000)", patch={"transform": "scale", "params": {"factor": 1e3}}),
                         Option(label="백만 단위 (×1,000,000)", patch={"transform": "scale", "params": {"factor": 1e6}}),
                         Option(label="10억 단위 (×1,000,000,000)", patch={"transform": "scale", "params": {"factor": 1e9}}),
                         exclude])
            return rule

    # 3) 날짜: 01/02/2000처럼 일·월 순서가 모호하면 묻는다.
    if rule.transform == "date_format" and "date_order" not in answered:
        ambiguous = [row[source] for row in rows
                     if (m := AMBIGUOUS_DATE.match(row.get(source, ""))) and int(m.group(1)) <= 12 and int(m.group(2)) <= 12]
        if ambiguous:
            base = rule.params.input_formats or DEFAULT_DATE_FORMATS
            rule.status, rule.question = "NEEDS_CONFIRMATION", Question(
                kind="date_order",
                text=f"{source}에 '{ambiguous[0]}'처럼 일·월 순서가 모호한 값이 {len(ambiguous)}개 있습니다. 어떤 순서인가요?",
                options=[Option(label="월/일/연 (미국식)", patch={"params": {"input_formats": [*base, "%m/%d/%Y", "%m.%d.%Y"]}}),
                         Option(label="일/월/연 (유럽식)", patch={"params": {"input_formats": [*base, "%d/%m/%Y", "%d.%m.%Y"]}})])
    return rule
