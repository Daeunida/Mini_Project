"""변환 결과 검증: Target Schema 제약, 행 보존, 의도하지 않은 결측, 정보 손실, 규칙 추적률.

형식 검증을 통과해도 업무 의미가 맞다는 보장은 없다. 그래서 미승인(보류) 항목은 따로 표시하고
'완전히 검증된 결과'로 부르지 않는다.
"""
import json
import math
import re
from datetime import date

from .knowledge import Taxonomy


def check_value(value: str, definition: dict, taxonomy: Taxonomy | None) -> str | None:
    """값 하나가 제약을 어기면 위반 사유를, 문제가 없으면 None을 돌려준다."""
    kind = definition.get("type")
    if kind in ("integer", "number"):
        try:
            number = float(value)
        except ValueError:
            return "숫자가 아님"
        if not math.isfinite(number):
            return "유한한 숫자가 아님"
        if kind == "integer" and not number.is_integer():
            return "정수가 아님"
        if "minimum" in definition and number < definition["minimum"]:
            return f"최솟값 {definition['minimum']} 미만"
        if "maximum" in definition and number > definition["maximum"]:
            return f"최댓값 {definition['maximum']} 초과"
        return None
    if kind == "array":
        try:
            items = json.loads(value)
        except ValueError:
            return "목록 형식이 아님"
        if not isinstance(items, list):
            return "목록 형식이 아님"
        if "minItems" in definition and len(items) < definition["minItems"]:
            return f"항목 {definition['minItems']}개 미만"
        if "maxItems" in definition and len(items) > definition["maxItems"]:
            return f"항목 {definition['maxItems']}개 초과"
        sub = definition.get("items") or {}
        for item in items:
            problem = check_value(str(item), sub, taxonomy)
            if problem:
                return "항목 " + problem
        return None
    if "minLength" in definition and len(value) < definition["minLength"]:
        return f"길이 {definition['minLength']} 미만"
    if "maxLength" in definition and len(value) > definition["maxLength"]:
        return f"길이 {definition['maxLength']} 초과"
    if isinstance(definition.get("pattern"), str) and not re.search(definition["pattern"], value):
        return "형식(pattern) 불일치"
    if definition.get("format") == "date":
        try:
            parsed = date.fromisoformat(value)
        except ValueError:
            return "날짜가 아님"
        consistency = definition.get("x-pydi-consistency") or {}
        if consistency.get("rule") == "date_range":
            low, high = consistency.get("minimumDate"), consistency.get("maximumDate")
            if (low and parsed < date.fromisoformat(low)) or (high and parsed > date.fromisoformat(high)):
                return f"허용 기간({low} ~ {high}) 밖"
    if isinstance(definition.get("enum"), list) and value not in definition["enum"]:
        return "허용 범주 밖"
    if taxonomy and taxonomy.exhaustive and value not in taxonomy.values:
        return f"표준 분류({taxonomy.name})에 없는 값"
    return None


def validate_file(schema: dict, file_name: str, headers: list[str], rows: list[dict], output: list[dict],
                  rules: list, taxonomies: dict[str, Taxonomy], id_target: str | None,
                  preserved_columns: list[str] | None = None) -> dict:
    """Source 파일 하나의 변환 결과를 검증해 보고서(dict)를 만든다."""
    properties = schema.get("properties", {})
    required = set(schema.get("required", []))
    by_target = {r.target: r for r in rules}
    executed = [r for r in rules if r.status == "APPROVED" and r.sources]
    held = [r for r in rules if r.status not in ("APPROVED", "UNMAPPED")]
    columns, violations_total, filled_total = {}, 0, 0
    unexpected_nulls, source_filled = 0, 0

    for target, definition in properties.items():
        rule = by_target.get(target)
        values = [row.get(target, "") for row in output]
        filled = [v for v in values if v != ""]
        problems: dict[str, list[str]] = {}
        for value in filled:
            problem = check_value(value, definition, taxonomies.get(target))
            if problem:
                problems.setdefault(problem, []).append(value)
        violations = sum(len(v) for v in problems.values())
        new_nulls = 0
        if rule and rule.status == "APPROVED" and rule.sources:
            for row, value in zip(rows, values):
                if any(row.get(s, "").strip() for s in rule.sources):
                    source_filled += 1
                    if value == "":
                        new_nulls += 1
        unexpected_nulls += new_nulls
        violations_total += violations
        filled_total += len(filled)
        state = rule.status if rule else "UNMAPPED"
        columns[target] = {
            "status": state,
            "required": target in required,
            "filled": len(filled),
            "missing": len(values) - len(filled),
            "required_missing": (len(values) - len(filled)) if target in required else 0,
            "violations": violations,
            "problems": [{"reason": reason, "count": len(vals), "examples": list(dict.fromkeys(vals))[:3]}
                         for reason, vals in sorted(problems.items(), key=lambda x: -len(x[1]))],
            "unexpected_nulls": new_nulls,
            "run": rule.run if rule else None,
        }

    # 행 보존: 원본 행 수 = 결과 행 수, 그리고 식별자가 원본 그대로 남았는지
    preserved = len(output)
    id_preserved = None
    id_rule = by_target.get(id_target) if id_target else None
    if id_rule and id_rule.status == "APPROVED" and id_rule.sources:
        id_preserved = sum(1 for row, out in zip(rows, output)
                           if row.get(id_rule.sources[0], "").strip() and out.get(id_target) == row[id_rule.sources[0]].strip())
        ids = [out.get(id_target) for out in output if out.get(id_target)]
        duplicate_ids = len(ids) - len(set(ids))
    else:
        duplicate_ids = None
    used = {s for r in executed for s in r.sources} | set(preserved_columns or [])
    run_stats = [r.run or {} for r in executed]
    required_missing = sum(column["required_missing"] for column in columns.values())
    return {
        "file": file_name,
        "rows_in": len(rows),
        "rows_out": preserved,
        "row_preservation": preserved / len(rows) if rows else 1.0,
        "id_preserved": id_preserved,
        "duplicate_ids": duplicate_ids,
        "unexpected_null_rate": unexpected_nulls / source_filled if source_filled else 0.0,
        "unexpected_nulls": unexpected_nulls,
        "source_filled_cells": source_filled,
        "constraint_violation_rate": violations_total / filled_total if filled_total else 0.0,
        "violations": violations_total,
        "filled_cells": filled_total,
        "traceability": (sum(1 for r in executed if r.evidence) / len(executed)) if executed else 1.0,
        "executed_rules": len(executed),
        "held": [{"target": r.target, "status": r.status} for r in held],
        "information_loss": {
            "preserved_columns": preserved_columns or [],
            "preserved_filled": {name: sum(row.get(name, "") != "" for row in output)
                                 for name in preserved_columns or []},
            "excluded_columns": [h for h in headers if h not in used],   # 의도된 컬럼 제외 (Source 파일은 보존)
            "rounded_cells": sum(s.get("rounded", 0) for s in run_stats),  # 잠재적 손실: 반올림
            "unmatched_cells": sum(s.get("unmatched", 0) for s in run_stats),  # 표준값으로 못 바꾼 셀
            "failed_cells": sum(s.get("failed", 0) for s in run_stats),   # 변환 실패로 비게 된 셀
        },
        "columns": columns,
        "required_unmapped": [r.target for r in rules if r.status == "UNMAPPED" and r.target in required],
        "required_missing": required_missing,
        "fully_verified": (not held and violations_total == 0 and unexpected_nulls == 0 and required_missing == 0
                           and not any(r.status == "UNMAPPED" and r.target in required for r in rules)),
    }


def summarize_reports(reports: list[dict]) -> dict:
    """여러 파일의 결과를 micro 방식(셀·행 수 합산)으로 묶는다."""
    def total(key):
        return sum(r[key] for r in reports)
    filled, violations = total("filled_cells"), total("violations")
    rows_in, rows_out = total("rows_in"), total("rows_out")
    executed = total("executed_rules")
    traced = sum(r["traceability"] * r["executed_rules"] for r in reports)
    nulls = total("unexpected_nulls")
    denominators = total("source_filled_cells")
    return {
        "files": len(reports),
        "rows_in": rows_in, "rows_out": rows_out,
        "row_preservation": rows_out / rows_in if rows_in else 1.0,
        "constraint_violation_rate": violations / filled if filled else 0.0,
        "unexpected_null_rate": nulls / denominators if denominators else 0.0,
        "traceability": traced / executed if executed else 1.0,
        "held": sum(len(r["held"]) for r in reports),
        "required_unmapped": sum(len(r["required_unmapped"]) for r in reports),
        "required_missing": total("required_missing"),
        "fully_verified": all(r["fully_verified"] for r in reports),
    }
