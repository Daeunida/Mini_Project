"""CSV를 문자열 그대로 읽고 컬럼별 통계(프로파일)를 만든다.

- 모든 값을 문자열로 읽기 때문에 '001' 같은 식별자의 앞자리 0이 보존된다.
- LLM에는 전체 데이터 대신 이 프로파일(타입, 결측률, 고유값 수, 범위, 샘플)만 보낸다.
"""
import csv
import io
import re
import statistics
from collections import Counter

INTEGER = re.compile(r"^[+-]?\d+$")
NUMBER = re.compile(r"^[+-]?(\d+\.?\d*|\.\d+)([eE][+-]?\d+)?$")
ISO_DATE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def read_csv(content: str) -> tuple[list[str], list[dict]]:
    """CSV 텍스트를 (헤더, 행 목록)으로 읽는다. 각 행은 {컬럼: 문자열 값}."""
    reader = csv.reader(io.StringIO(content.removeprefix("﻿"), newline=""), strict=True)
    try:
        headers = next(reader, [])
        if not headers or any(not name.strip() for name in headers):
            raise ValueError("CSV 첫 행에 모든 컬럼 이름을 입력하세요.")
        if len(set(headers)) != len(headers):
            raise ValueError("중복된 컬럼 이름이 있습니다.")
        rows = []
        for row in reader:
            if not row:
                continue
            if len(row) != len(headers):
                raise ValueError(f"CSV {reader.line_num}번째 줄의 필드 수를 확인하세요.")
            rows.append(dict(zip(headers, row)))
    except csv.Error as exc:
        raise ValueError(f"CSV {reader.line_num}번째 줄을 읽을 수 없습니다. {exc}") from exc
    return headers, rows


def value_kind(value: str) -> str:
    if INTEGER.match(value):
        return "integer"
    if NUMBER.match(value):
        return "number"
    if ISO_DATE.match(value):
        return "date"
    return "string"


def infer_type(values: list[str]) -> str:
    """값의 95% 이상이 같은 종류면 그 타입으로 본다. 정수는 실수에 포함된다."""
    if not values:
        return "empty"
    kinds = Counter(value_kind(v) for v in values)
    total = len(values)
    if kinds["integer"] / total >= 0.95:
        return "integer"
    if (kinds["integer"] + kinds["number"]) / total >= 0.95:
        return "number"
    if kinds["date"] / total >= 0.95:
        return "date"
    return "string"


def profile_column(values: list[str], row_count: int) -> dict:
    filled = [v for v in values if v.strip()]
    counts = Counter(filled)
    kind = infer_type(filled)
    profile = {
        "type": kind,
        "missing": row_count - len(filled),
        "missing_rate": round((row_count - len(filled)) / row_count, 4) if row_count else 0.0,
        "distinct": len(counts),
        "samples": list(dict.fromkeys(filled))[:5],
        "top_values": [[value, count] for value, count in counts.most_common(5)],
        "min": None, "max": None, "median": None,
    }
    if kind in ("integer", "number"):
        numbers = [float(v) for v in filled if NUMBER.match(v)]
        profile.update(min=min(numbers), max=max(numbers), median=statistics.median(numbers))
    elif kind == "date":
        dates = sorted(v for v in filled if ISO_DATE.match(v))
        profile.update(min=dates[0], max=dates[-1])
    return profile


def profile_rows(headers: list[str], rows: list[dict]) -> dict:
    return {"rows": len(rows), "columns": {
        name: profile_column([row[name] for row in rows], len(rows)) for name in headers}}


def profile_csv(content: str) -> dict:
    headers, rows = read_csv(content)
    return profile_rows(headers, rows)
