"""규칙 실행 엔진. LLM은 규칙(JSON)만 만들고, 실제 값 변환은 여기의 정해진 Python 함수가 한다.

- 임의 코드나 수식은 실행하지 않는다. 허용된 변환 유형만 지원한다.
- 셀마다 결과와 함께 메모(note)를 남겨 정보 손실(반올림, 사전에 없는 값, 변환 실패)을 집계한다.
"""
import ast
import json
import math
import re
from datetime import datetime

from .knowledge import Taxonomy, norm_key
from .rules import DEFAULT_DATE_FORMATS, Rule

DEFAULT_SUFFIXES = ["Ltd", "Limited", "Inc", "Incorporated", "Corp", "Corporation", "LLC", "PLC", "SE", "GmbH",
                    "AG", "SA", "SARL", "SAS", "NV", "BV", "Co", "Company", "Holdings"]


class CellError(Exception):
    """값 하나를 변환하지 못했을 때."""


def to_number(text: str) -> float:
    cleaned = re.sub(r"[,\s$€₩£]", "", text)
    try:
        return float(cleaned)
    except ValueError as exc:
        raise CellError(f"숫자가 아님: {text[:40]}") from exc


def as_output(number: float, cast_to: str | None) -> tuple[str, str | None]:
    """정수 Target면 반올림한다. 소수점이 사라지면 'rounded' 메모를 남긴다."""
    if not math.isfinite(number):
        raise CellError("유한한 숫자가 아님")
    if cast_to == "integer":
        rounded = round(number)
        return str(rounded), ("rounded" if rounded != number else None)
    return (f"{number:.10g}" if number != int(number) else str(int(number))), None


def parse_list(text: str, separator: str | None) -> list[str]:
    text = text.strip()
    if separator in (None, "auto"):
        if text.startswith("[") and text.endswith("]"):
            try:
                value = ast.literal_eval(text)  # 문자열 리터럴만 해석하므로 코드는 실행되지 않는다
                if isinstance(value, (list, tuple)):
                    return [str(v).strip() for v in value if str(v).strip()]
            except (ValueError, SyntaxError):
                pass
            text = text[1:-1]
        separator = next((s for s in (";", "|", ",") if s in text), None)
    parts = text.split(separator) if separator else [text]
    return [p.strip().strip("'\"") for p in parts if p.strip().strip("'\"")]


def clean_text(text: str, params) -> str:
    value = text.strip()
    if params.remove_parenthetical:
        value = re.sub(r"\s*\([^()]*\)\s*$", "", value)
    suffixes = params.remove_suffixes or []
    if suffixes:
        pattern = re.compile(r"[,\s]+(" + "|".join(re.escape(s.rstrip(".")) for s in suffixes) + r")\.?$", re.I)
        for _ in range(3):  # "Foo Holdings Inc." 처럼 여러 개가 붙은 경우
            stripped = pattern.sub("", value).strip()
            if stripped == value or not stripped:
                break
            value = stripped
        if params.remove_parenthetical:
            value = re.sub(r"\s*\([^()]*\)\s*$", "", value)
    return value


def lookup_one(value: str, p, taxonomy: Taxonomy | None,
               normalized: dict[str, str] | None = None) -> tuple[str, str | None]:
    """값 하나를 표준값으로: 사전(정확히) → 사전(표기 차이 무시) → 분류표 별칭 순서로 찾는다."""
    key = re.sub(r"\[[^\]]*\]", "", value).strip() if p.strip_footnotes else value
    table = p.table or {}
    canonical = taxonomy.resolve(key) if taxonomy else None
    if value in table or key in table:
        entry = value if value in table else key
        mapped = table[entry]
        if taxonomy and (p.table_origin or {}).get(entry) in ("fuzzy", "ai"):
            if canonical is not None:
                return canonical, None
            if norm_key(key) in taxonomy.ambiguous_keys:
                mapped = None
        if mapped is None:
            return ("", "unmatched") if p.on_missing == "null" else (value, "unmatched")
        return mapped, None
    if normalized is None:
        normalized = {norm_key(k): k for k in table}
    entry = normalized.get(norm_key(key))
    if entry is not None:
        origin = (p.table_origin or {}).get(entry)
        guessed = origin in ("fuzzy", "ai")
        if guessed and canonical is not None:
            return canonical, None
        if table[entry] is not None and not (guessed and taxonomy and norm_key(key) in taxonomy.ambiguous_keys):
            return table[entry], None
        if origin == "user":
            return ("", "unmatched") if p.on_missing == "null" else (value, "unmatched")
    if canonical is not None:
        return canonical, None
    return ("", "unmatched") if p.on_missing == "null" else (value, "unmatched")


def apply_cell(rule: Rule, row: dict, taxonomy: Taxonomy | None) -> tuple[str, str | None]:
    """규칙을 행 하나에 적용해 (출력 문자열, 메모)를 돌려준다. 빈 값은 빈 값으로 둔다."""
    p = rule.params
    if rule.transform == "concatenate":
        parts = [row.get(s, "").strip() for s in rule.sources]
        return (p.separator if p.separator is not None else " ").join(x for x in parts if x), None
    raw = row.get(rule.sources[0], "")
    value = raw.strip()
    if not value:
        # 빈 값: 사용자가 고른 값(통계값·직접 입력)이 있으면 채우고, 없으면 빈칸 유지
        return (p.fill_value, "filled") if p.fill_value is not None else ("", None)
    if p.overrides and value in p.overrides:
        return p.overrides[value] or "", "overridden"   # 이상치를 사용자가 처리한 값
    kind = rule.transform
    if kind == "passthrough":
        return value, None
    if kind == "cast":
        if p.cast_to in ("integer", "number"):
            return as_output(to_number(value), p.cast_to)
        return value, None
    if kind == "scale":
        cast_to = p.cast_to or "integer"
        return as_output(to_number(value) * (p.factor if p.factor is not None else 1), cast_to)
    if kind == "date_format":
        for fmt in p.input_formats or DEFAULT_DATE_FORMATS:
            try:
                return datetime.strptime(value, fmt).strftime("%Y-%m-%d"), None
            except ValueError:
                continue
        raise CellError(f"날짜 형식을 알 수 없음: {value[:40]}")
    if kind == "clean_text":
        cleaned = clean_text(value, p)
        return cleaned, None
    if kind == "split":
        return json.dumps(parse_list(value, p.separator), ensure_ascii=False), None
    if kind == "lookup":
        if p.separator:
            # 목록 목표(예: genres): 먼저 나눈 뒤 항목마다 표준값으로 바꾼다. 중복은 한 번만 남긴다.
            mapped, missed = [], False
            for item in parse_list(value, p.separator):
                result, note = lookup_one(item, p, taxonomy)
                missed |= note == "unmatched"
                if result and result not in mapped:
                    mapped.append(result)
            return json.dumps(mapped, ensure_ascii=False), ("unmatched" if missed else None)
        return lookup_one(value, p, taxonomy)
    raise CellError(f"지원하지 않는 변환: {kind}")


def run_rule(rule: Rule, rows: list[dict], taxonomy: Taxonomy | None) -> tuple[list[str], dict]:
    """한 규칙을 전체 행에 적용한다. (값 목록, 통계)"""
    values, stats = [], {"converted": 0, "changed": 0, "empty": 0, "failed": 0, "rounded": 0, "unmatched": 0,
                         "filled": 0, "overridden": 0, "errors": []}
    for row in rows:
        source_text = " ".join(row.get(s, "") for s in rule.sources).strip()
        try:
            value, note = apply_cell(rule, row, taxonomy)
        except CellError as exc:
            value, note = "", "failed"
            if len(stats["errors"]) < 5:
                stats["errors"].append(str(exc))
        if note:
            stats[note] += 1
        if value:
            stats["converted"] += 1
            if value != source_text:
                stats["changed"] += 1
        else:
            stats["empty"] += 1
        values.append(value)
    return values, stats


def preview(rule: Rule, rows: list[dict], taxonomy: Taxonomy | None, limit: int = 8) -> list[dict]:
    """전후 비교용 미리보기. 값이 있는 행을 우선 보여주고, 바뀌는 행을 먼저 고른다."""
    picked, seen = [], set()
    for want_change in (True, False):
        for row in rows:
            before = {s: row.get(s, "") for s in rule.sources}
            joined = " | ".join(before.values())
            if not joined.strip() or joined in seen:
                continue
            try:
                after, note = apply_cell(rule, row, taxonomy)
            except CellError as exc:
                after, note = "", f"failed: {exc}"
            if (after != joined.strip()) != want_change:
                continue
            seen.add(joined)
            picked.append({"before": before, "after": after, "note": note})
            if len(picked) >= limit:
                return picked
    return picked
