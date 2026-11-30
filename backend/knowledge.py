"""지식 모듈: 참고 자료(Source file metadata)를 검색하는 소규모 RAG와 분류 체계(Taxonomy) 조회.

흐름: Source file metadata 로딩 → 컬럼·문단 단위 분할(Chunk) → 키워드 색인 → 출처 필터링 검색 → LLM 프롬프트에 주입.
- 임베딩 대신 BM25 방식의 인메모리 키워드 검색을 쓴다. (외부 API 없이도 동작, 결과 재현 가능)
- 단위·코드표처럼 정확해야 하는 값은 검색이 아니라 Dictionary 조회(Taxonomy)로 처리한다.
- 평가 정답 파일(gold, test, validation 등)은 참고 자료로 받지 않는다. (데이터 누출 방지)
"""
import csv
import io
import json
import math
import re
from collections import Counter
from pathlib import PurePath

from pydantic import BaseModel

# 평가 정답·참조 출력으로 보이는 파일은 거부한다.
FORBIDDEN_NAME = re.compile(r"(gold|sm_mapping|test_set|validation_set|^test\.csv$|^validation\.csv$|fused|llm_calls)", re.I)
FORBIDDEN_HEADERS = {"expected_value", "label", "gold"}

SCALE_WORDS = {"thousand": 1e3, "million": 1e6, "billion": 1e9, "trillion": 1e12,
               "천": 1e3, "백만": 1e6, "십억": 1e9, "억": 1e8, "조": 1e12}


class Chunk(BaseModel):
    id: str                   # 예: forbes_metadata.json#asset_value
    doc: str                  # Source 참고 자료 파일명
    dataset: str | None       # 어느 CSV에 대한 설명인지 (None이면 공통 자료)
    column: str | None        # 특정 컬럼 설명이면 그 컬럼명
    unit: str | None = None   # Source file metadata에 적힌 단위 (예: billion USD)
    text: str


def tokens(text: str) -> list[str]:
    """영문 camelCase·snake_case를 단어로 나누고 소문자로 만든다. 한글은 그대로 둔다."""
    text = re.sub(r"([a-z])([A-Z])", r"\1 \2", text)
    return re.findall(r"[a-z0-9]+|[가-힣]+", text.casefold())


def dataset_of(filename: str) -> str:
    """forbes_metadata.json → forbes 처럼 참고 자료가 설명하는 데이터셋 이름을 추정한다."""
    stem = PurePath(filename).stem.casefold()
    return re.sub(r"[_\-. ]*(metadata|meta|definition|definitions|dictionary|schema|Source file metadata)$", "", stem)


def check_reference(name: str, text: str) -> None:
    if FORBIDDEN_NAME.search(PurePath(name).name):
        raise ValueError(f"{name}: 평가 정답 또는 참조 결과로 보이는 파일은 참고 자료로 쓸 수 없습니다.")
    if name.casefold().endswith(".csv"):
        header = next(csv.reader(io.StringIO(text.removeprefix("﻿"))), [])
        if FORBIDDEN_HEADERS & {h.strip().casefold() for h in header}:
            raise ValueError(f"{name}: 정답 컬럼(expected_value 등)이 있어 참고 자료로 쓸 수 없습니다.")


def chunk_document(name: str, text: str, datasets: set[str] | None = None) -> list[Chunk]:
    """참고 자료 하나를 검색 단위(Chunk)로 나눈다.

    datasets: 업로드된 CSV 이름(확장자 제외). 자료 이름이 이 중 하나를 가리키면 그 CSV 전용 자료로 표시한다.
    """
    guess = dataset_of(name)
    dataset = guess if datasets and guess in datasets else None
    lower = name.casefold()
    chunks: list[Chunk] = []
    if lower.endswith(".json"):
        data = json.loads(text)
        variables = data.get("variableMeasured") if isinstance(data, dict) else None
        if isinstance(variables, list):
            # schema.org Dataset 메타데이터: 컬럼마다 하나의 Chunk
            overview = {k: data.get(k) for k in ("name", "description", "temporalCoverage", "version") if data.get(k)}
            chunks.append(Chunk(id=f"{name}#dataset", doc=name, dataset=dataset, column=None,
                                text=json.dumps(overview, ensure_ascii=False)[:1500]))
            for var in variables:
                if not isinstance(var, dict) or not var.get("name"):
                    continue
                unit = var.get("unitText")
                body = f"컬럼 {var['name']}: {var.get('description', '')}"
                if unit:
                    body += f" (단위: {unit})"
                chunks.append(Chunk(id=f"{name}#{var['name']}", doc=name, dataset=dataset,
                                    column=str(var["name"]), unit=unit, text=body))
            return chunks
        items = data.items() if isinstance(data, dict) else enumerate(data if isinstance(data, list) else [data])
        for key, value in items:
            chunks.append(Chunk(id=f"{name}#{key}", doc=name, dataset=dataset, column=None,
                                text=f"{key}: {json.dumps(value, ensure_ascii=False)}"[:1200]))
        return chunks
    if lower.endswith(".csv"):
        lines = text.removeprefix("﻿").splitlines()
        header, body = lines[:1], lines[1:]
        for start in range(0, len(body), 25):
            part = "\n".join(header + body[start:start + 25])
            chunks.append(Chunk(id=f"{name}#rows{start + 1}", doc=name, dataset=None, column=None, text=part))
        return chunks
    # TXT / MD: 빈 줄 기준 문단을 800자 정도로 묶는다.
    buffer, index = "", 0
    for paragraph in re.split(r"\n\s*\n", text):
        if buffer and len(buffer) + len(paragraph) > 800:
            chunks.append(Chunk(id=f"{name}#p{index}", doc=name, dataset=dataset, column=None, text=buffer.strip()))
            buffer, index = "", index + 1
        buffer += paragraph + "\n\n"
    if buffer.strip():
        chunks.append(Chunk(id=f"{name}#p{index}", doc=name, dataset=dataset, column=None, text=buffer.strip()))
    return chunks


class KnowledgeBase:
    """Chunk 목록 위에서 BM25 키워드 검색을 한다."""

    def __init__(self, chunks: list[Chunk]):
        self.chunks = chunks
        self.docs = [Counter(tokens(c.text + " " + (c.column or ""))) for c in chunks]
        self.lengths = [sum(d.values()) or 1 for d in self.docs]
        self.avg = sum(self.lengths) / len(self.lengths) if chunks else 1
        frequency = Counter(t for d in self.docs for t in d)
        n = len(chunks)
        self.idf = {t: math.log(1 + (n - f + 0.5) / (f + 0.5)) for t, f in frequency.items()}

    def search(self, query: str, dataset: str | None = None, column: str | None = None, k: int = 3) -> list[Chunk]:
        terms = tokens(query)
        scored = []
        for index, chunk in enumerate(self.chunks):
            # 출처 필터링: 다른 CSV를 설명하는 자료는 제외한다. (공통 자료는 dataset=None)
            if dataset and chunk.dataset and chunk.dataset != dataset.casefold():
                continue
            doc, length = self.docs[index], self.lengths[index]
            score = 0.0
            for term in terms:
                tf = doc.get(term, 0)
                if tf:
                    score += self.idf.get(term, 0) * tf * 2.2 / (tf + 1.2 * (0.25 + 0.75 * length / self.avg))
            if column and chunk.column and chunk.column.casefold() == column.casefold():
                score += 10  # 컬럼 정의가 정확히 일치하면 가장 먼저
            if score > 0:
                scored.append((score, index))
        scored.sort(reverse=True)
        return [self.chunks[i] for _, i in scored[:k]]

    def column_doc(self, dataset: str, column: str) -> Chunk | None:
        """해당 CSV 컬럼을 직접 설명하는 정의(Chunk)를 찾는다."""
        for chunk in self.chunks:
            if (chunk.column and chunk.column.casefold() == column.casefold()
                    and chunk.dataset in (None, dataset.casefold())):
                return chunk
        return None

    def get(self, chunk_id: str) -> Chunk | None:
        return next((c for c in self.chunks if c.id == chunk_id), None)


def unit_scale(unit: str | None) -> float | None:
    """'billion USD' → 1e9. 배율 단어가 없으면 None."""
    if not unit:
        return None
    text = unit.casefold()
    for word, factor in SCALE_WORDS.items():
        if re.search(rf"(?<![a-z]){word}(?![a-z])", text) or (not word.isascii() and word in text):
            return factor
    return None


# ───────────────────────── 분류 체계(Taxonomy) ─────────────────────────

def norm_key(value: str) -> str:
    """대소문자·공백·문장부호 차이와 각주 표시([a])를 무시한 비교용 키."""
    value = re.sub(r"\[[^\]]*\]", "", value)
    return " ".join(re.findall(r"[^\W_]+|&", value.casefold()))


class Taxonomy:
    """정확한 표준 값 목록. 별칭(alias) 컬럼의 값도 표준 값으로 바꿔 준다."""

    def __init__(self, name: str, text: str, column: str, alias_columns: list[str] | None = None,
                 exhaustive: bool = True, aliases: dict[str, str] | None = None):
        self.name, self.column, self.exhaustive = name, column, exhaustive
        reader = csv.DictReader(io.StringIO(text.removeprefix("﻿")))
        headers = reader.fieldnames or []
        if column not in headers:
            raise ValueError(f"{name}에 {column} 컬럼이 없습니다.")
        inferred = []
        index = headers.index(column)
        if column.endswith(" Code"):
            label = column.removesuffix(" Code") + " Name"
            if label in headers:
                inferred.append(label)
        elif column.endswith(" Name"):
            if index and headers[index - 1].endswith(" Code"):
                inferred.append(headers[index - 1])
            for code, label in zip(headers[index + 1::2], headers[index + 2::2]):
                if not code.endswith(" Code") or label != code.removesuffix(" Code") + " Name":
                    break
                inferred.extend((code, label))
        lookup_columns = list(dict.fromkeys([*(alias_columns or []), *inferred]))
        # 결과 컬럼보다 앞의 '... Name' 컬럼은 상위 분류 (예: GICS Sector Name > Industry Group Name)
        parent_columns = [h for h in headers[:index] if h.endswith(" Name") and h not in lookup_columns]
        self.parents: dict[str, list[str]] = {}
        self.values: list[str] = []
        self.lookup: dict[str, str] = {}
        alias_targets: dict[str, set[str]] = {}
        labels: dict[str, str] = {}
        for row in reader:
            canonical = (row.get(column) or "").strip()
            if not canonical:
                continue
            if canonical not in self.values:
                self.values.append(canonical)
                self.parents[canonical] = list(dict.fromkeys(
                    p for p in ((row.get(c) or "").strip() for c in parent_columns) if p and p != canonical))
            self.lookup.setdefault(norm_key(canonical), canonical)
            for name_ in lookup_columns:
                alias = (row.get(name_) or "").strip()
                key = norm_key(alias)
                if key:
                    alias_targets.setdefault(key, set()).add(canonical)
                    if not name_.endswith(" Code") and any(character.isalpha() for character in key):
                        labels.setdefault(key, alias)
        for key, targets in alias_targets.items():
            if len(targets) == 1:
                self.lookup.setdefault(key, next(iter(targets)))
        for alias, canonical in (aliases or {}).items():
            if canonical in self.values and norm_key(alias):
                self.lookup[norm_key(alias)] = canonical
        self.ambiguous_keys = {key for key, targets in alias_targets.items() if len(targets) > 1 and key not in self.lookup}
        # 표준값마다 '포함 항목': 하위 분류·별칭 이름 (예: Metals & Mining ← Gold, Steel). LLM 참고 자료로 쓴다.
        self.includes: dict[str, list[str]] = {value: [] for value in self.values}
        for key, label in labels.items():
            canonical = self.lookup.get(key)
            if canonical and key != norm_key(canonical) and label not in self.includes[canonical]:
                self.includes[canonical].append(label)

    def reference(self) -> list[dict]:
        """LLM에 보내는 표준값 참고 자료: 표준값 + 상위 분류 + 포함 항목."""
        items = []
        for value in self.values:
            item = {"value": value}
            if self.parents.get(value):
                item["group"] = " > ".join(self.parents[value])
            if self.includes.get(value):
                item["includes"] = self.includes[value]
            items.append(item)
        return items

    def resolve(self, value: str) -> str | None:
        return self.lookup.get(norm_key(value))


def taxonomy_spec(definition: dict) -> dict | None:
    """Target Schema 속성에서 분류 체계 정보를 읽는다. (MaDI-Bench의 x-pydi-taxonomy 형식 지원)"""
    path = definition.get("x-pydi-taxonomy") or definition.get("x-taxonomy")
    if not isinstance(path, str):
        return None
    aliases = definition.get("x-pydi-taxonomy-aliases")
    file = PurePath(path).name
    column = definition.get("x-pydi-taxonomy-column") or definition.get("x-taxonomy-column") or ""
    alias_columns = definition.get("x-pydi-taxonomy-alias-columns")
    return {"file": file, "column": column, "aliases": alias_columns or [],
            "value_aliases": aliases if isinstance(aliases, dict) else {},
            "exhaustive": bool(definition.get("x-pydi-taxonomy-exhaustive", True))}


def load_taxonomies(schema: dict, references: dict[str, str]) -> tuple[dict[str, Taxonomy], list[str]]:
    """스키마가 요구하는 분류표를 업로드된 참고 자료에서 찾아 읽는다. (분류표 dict, 경고 목록)"""
    found, warnings = {}, []
    for target, definition in schema.get("properties", {}).items():
        spec = taxonomy_spec(definition) if isinstance(definition, dict) else None
        if not spec:
            continue
        text = references.get(spec["file"])
        if text is None:
            warnings.append(f"{target}: 분류표 {spec['file']}를 참고 자료로 올리면 표준 값 검증을 할 수 있습니다.")
            continue
        try:
            found[target] = Taxonomy(spec["file"], text, spec["column"], spec["aliases"], spec["exhaustive"],
                                     aliases=spec["value_aliases"])
        except ValueError as exc:
            warnings.append(str(exc))
    return found, warnings
