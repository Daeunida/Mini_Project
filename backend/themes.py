"""테마: '규칙서'(Target Schema·분류표)와 '참고서'(테마별 지식 벡터 DB)를 묶은 단위. (기획서 12.4)

- 규칙서는 정확하고 빠짐없어야 하므로 JSON 그대로 불러온다. 검색하지 않는다.
    data/<도메인>/<난이도>/input/schemamatching/target_schema.json  + 스키마가 가리키는 분류표 CSV
- 참고서는 '비슷한 것'을 찾아야 하므로 벡터 DB에 둔다. 도메인(예: games)마다 하나.
    workspace/themes/<도메인>.json
    · approved_rule : 최종 승인된 규칙 (Source column·샘플 → Target, 변환, 근거). 다음 작업에서 재사용한다.
    · glossary      : 사용자가 추가한 용어 사전 (예: hw = hardware platform)
- 정답 매핑(sm_mapping*.csv, *gold*), 정답 값(normalization), 참조 출력(output)은 읽지도 저장하지도 않는다.
"""
import json
import re
import threading
from pathlib import PurePath

from .config import DATA_DIR, WORKSPACE
from .knowledge import chunk_document, taxonomy_spec
from .rules import Rule, summarize
from .vectors import VectorStore

THEME_ID = re.compile(r"^([a-z0-9_]+)/(base|easy|medium|hard)$")
LEVEL_ORDER = {"base": 0, "easy": 1, "medium": 2, "hard": 3}
REUSE_SCORE = 0.75     # 이전 승인 규칙을 후보로 재사용할 최소 유사도
CONTEXT_SCORE = 0.35   # LLM 근거로 넣을 최소 유사도
_stores: dict[str, VectorStore] = {}
_lock = threading.Lock()


def schema_dir(theme: str):
    match = THEME_ID.match(theme or "")
    if not match:
        raise ValueError("테마 형식이 올바르지 않습니다. 예: games/medium")
    return DATA_DIR / match.group(1) / match.group(2) / "input" / "schemamatching"


def list_themes() -> list[dict]:
    themes = []
    if not DATA_DIR.exists():
        return themes
    for path in DATA_DIR.glob("*/*/input/schemamatching/target_schema.json"):
        domain, level = path.parts[-5], path.parts[-4]
        if level not in LEVEL_ORDER:
            continue
        try:
            schema = json.loads(path.read_text(encoding="utf-8"))
        except ValueError:
            continue
        properties = schema.get("properties") or {}
        taxonomies = [s["file"] for d in properties.values() if isinstance(d, dict) and (s := taxonomy_spec(d))]
        themes.append({"id": f"{domain}/{level}", "domain": domain, "level": level,
                       "title": schema.get("title") or domain, "description": schema.get("description", ""),
                       "targets": list(properties), "taxonomies": taxonomies,
                       "knowledge": len(store(domain).entries)})
    themes.sort(key=lambda t: (t["domain"], LEVEL_ORDER[t["level"]]))
    return themes


def load_theme(theme: str) -> tuple[dict, list[dict]]:
    """(Target Schema, 분류표 참고 자료 목록)을 돌려준다."""
    folder = schema_dir(theme)
    path = folder / "target_schema.json"
    if not path.exists():
        raise KeyError(f"테마 {theme}를 찾을 수 없습니다.")
    schema = json.loads(path.read_text(encoding="utf-8"))
    refs = []
    for definition in (schema.get("properties") or {}).values():
        spec = taxonomy_spec(definition) if isinstance(definition, dict) else None
        if spec:
            file = folder / PurePath(spec["file"]).name
            if file.exists() and spec["file"] not in [r["name"] for r in refs]:
                refs.append({"name": file.name, "text": file.read_text(encoding="utf-8")})
    return schema, refs


def domain_of(theme: str) -> str:
    return THEME_ID.match(theme).group(1)


def store(domain: str) -> VectorStore:
    if not re.fullmatch(r"[a-z0-9_]+", domain):
        raise ValueError("테마 이름이 올바르지 않습니다.")
    with _lock:
        if domain not in _stores:
            _stores[domain] = VectorStore(WORKSPACE / "themes" / f"{domain}.json")
        return _stores[domain]


def base_game_definitions() -> VectorStore:
    """Games Base Source file metadata만 색인한다. 승인 규칙 및 평가 데이터와 분리한다."""
    theme = "games/base"
    folder = schema_dir(theme).parent / "data"
    entries = {}
    for dataset in ("dbpedia", "metacritic", "sales"):
        name = f"{dataset}_metadata.json"
        for chunk in chunk_document(name, (folder / name).read_text(encoding="utf-8"), {dataset}):
            meta = chunk.model_dump(exclude={"id", "text"})
            meta.update(domain="games", tier="base")
            entries[chunk.id] = (dataset, chunk.text, meta)

    with _lock:
        if theme not in _stores:
            _stores[theme] = VectorStore(WORKSPACE / "themes" / "games-base-definitions.json")
        db = _stores[theme]
        with db.lock:
            existing = {entry["id"]: entry for entry in db.entries}
            for entry_id in existing.keys() - entries.keys():
                db.remove(entry_id)
            for entry_id, (kind, text, meta) in entries.items():
                previous = existing.get(entry_id)
                if previous is None or (previous["kind"], previous["text"], previous["meta"]) != (kind, text, meta):
                    db.upsert(entry_id, kind, text, meta)
            if existing != {entry["id"]: entry for entry in db.entries}:
                db.save()
        return db


def game_source(db: VectorStore, filename: str, headers: list[str]) -> str:
    stem = PurePath(filename).stem.casefold()
    columns: dict[str, set[str]] = {}
    with db.lock:
        for entry in db.entries:
            meta = entry["meta"]
            if meta["column"]:
                columns.setdefault(meta["dataset"], set()).add(meta["column"].casefold())
    if stem in columns:
        return stem
    actual = {header.casefold() for header in headers}
    matches = [dataset for dataset, expected in columns.items()
               if len(actual & expected) >= 4 and len(actual & expected) / len(expected) >= 0.75]
    return matches[0] if len(matches) == 1 else stem


def column_text(column: str, samples: list[str]) -> str:
    return f"Source column {column} 샘플: {' | '.join(s[:40] for s in samples[:5])}"


# ───────────────────────── 지식 쌓기 ─────────────────────────

def add_glossary(domain: str, text: str) -> int:
    """한 줄에 하나씩 용어를 추가한다. 예: 'hw = hardware, 게임이 실행되는 기기(platform)'"""
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    if not lines:
        raise ValueError("추가할 용어를 입력하세요.")
    db = store(domain)
    for line in lines:
        key = re.sub(r"\W+", "_", line.split("=", 1)[0].strip().casefold())[:60] or "term"
        db.upsert(f"glossary:{key}", "glossary", line[:500], {"source": "user"})
    db.save()
    return len(lines)


def learn(theme: str, rules: list[Rule], profiles: dict[str, dict], answers: list[dict]) -> int:
    """최종 승인된 규칙을 테마 지식에 저장한다. 같은 (Source column, Target)는 최신 규칙으로 덮어쓴다."""
    db = store(domain_of(theme))
    count = 0
    for rule in rules:
        if rule.status != "APPROVED" or len(rule.sources) != 1:
            continue
        column = rule.sources[0]
        samples = profiles.get(rule.file, {}).get("columns", {}).get(column, {}).get("samples", [])
        reasons = [a["answer"] for a in answers if a["rule"] == rule.id]
        params = rule.params.model_dump(exclude_none=True, exclude={"table_origin"})
        text = (f"{column_text(column, samples)} → Target {rule.target}. 변환 {summarize(rule)}."
                + (f" 사용자 답변: {'; '.join(reasons)[:200]}" if reasons else ""))
        db.upsert(f"rule:{column.casefold()}->{rule.target}", "approved_rule", text,
                  {"column": column, "target": rule.target, "transform": rule.transform, "params": params,
                   "source_unit": rule.source_unit, "target_unit": rule.target_unit, "theme": theme,
                   "file": rule.file, "version": rule.version})
        count += 1
    db.save()
    return count
