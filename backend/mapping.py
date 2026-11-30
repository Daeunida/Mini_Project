"""외부 API 키 없이 실행할 수 있는 로컬 매핑 (Baseline).

1) Target column description에 Source column명이 직접 언급되면 그 컬럼 (단, 대부분의 설명에 나오는 흔한 단어는 제외)
2) Target column 이름·제목과 Source 이름이 같으면 그 컬럼
3) (참고 자료가 있으면) Source column 정의와 Target column description의 단어가 겹치는 컬럼
4) 이름 문자열 유사도가 높은 컬럼
"""
import re
from difflib import SequenceMatcher

from .knowledge import KnowledgeBase, tokens

STOPWORDS = {"the", "of", "a", "an", "in", "and", "or", "to", "for", "is", "as", "by", "with", "this", "that",
             "be", "are", "on", "at", "such", "should", "not", "it", "its", "company", "dataset", "value", "uses",
             "which", "when", "where", "whose", "typically", "associated", "related"}
TERM_ALIASES = {"rating": "score", "ratings": "score", "videogame": "game", "videogames": "game",
                "released": "release"}


def normalize(name: str) -> str:
    return re.sub(r"[\W_]+", "", name.casefold())


def words(text: str) -> str:
    return " " + " ".join(re.findall(r"[^\W_]+", text.casefold())) + " "


def doc_similarity(target: str, definition: dict, doc_text: str, shared_terms: set[str] | None = None) -> float:
    """Source column 정의의 핵심 단어가 Target column description에 얼마나 들어 있는지 (0~1).

    Source file metadata Chunk는 '컬럼 이름: 설명 (단위: …)' 형식이므로 설명 부분만 비교한다.
    """
    description = re.sub(r"\s*\(단위:[^)]*\)\s*$", "", doc_text.split(":", 1)[-1])
    ignored = STOPWORDS | (shared_terms or set())
    doc = {TERM_ALIASES.get(t, t) for t in tokens(description) if len(t) > 2} - ignored
    goal = {TERM_ALIASES.get(t, t) for t in
            tokens(f"{target} {definition.get('title', '')} {definition.get('description', '')}")} - ignored
    overlap = doc & goal
    score = len(overlap) / len(doc) if doc else 0.0
    if "identifier" in overlap and normalize(target) == "id":
        return max(score, 0.5)
    return score


def suggest(columns: dict, schema: dict, kb: KnowledgeBase | None = None, dataset: str | None = None) -> list:
    properties = schema.get("properties")
    if not isinstance(properties, dict) or not properties:
        raise ValueError("Target Schema에는 비어 있지 않은 properties 객체가 필요합니다.")
    descriptions = {}
    for target, definition in properties.items():
        if not isinstance(definition, dict):
            raise ValueError(f"{target}의 스키마 정의는 객체여야 합니다.")
        description = definition.get("description", "")
        if not isinstance(description, str):
            raise ValueError(f"{target}의 description은 문자열이어야 합니다.")
        descriptions[target] = words(description)

    def common(phrase: str) -> bool:
        """Target이 3개 이상일 때, 설명의 1/3 넘게 등장하는 단어는 단서로 쓰지 않는다."""
        if len(descriptions) < 3:
            return False
        hits = sum(f" {phrase} " in text for text in descriptions.values())
        return hits / len(descriptions) > 1 / 3

    suggestions = []
    shared_terms = {term for term in {"game"} if sum(
        any(TERM_ALIASES.get(word, word) == term for word in tokens(text))
        for text in descriptions.values()) > len(descriptions) / 3}
    # 목표 컬럼마다 이름·제목 (원본 컬럼이 어느 목표와 이름이 똑같은지 판단할 때 쓴다)
    target_names = {t: {normalize(t)} | ({normalize(d["title"])} if isinstance(d.get("title"), str) else set())
                    for t, d in properties.items()}
    for target, definition in properties.items():
        names = target_names[target]
        other_names = set().union(*(n for t, n in target_names.items() if t != target))
        mentioned = []
        for name in columns:
            phrase = " ".join(re.findall(r"[^\W_]+", name.casefold()))
            # 다른 목표와 이름이 똑같은 원본 컬럼은 설명에 단어가 나와도 후보로 쓰지 않는다.
            # 예: keypeople 설명의 'founded'는 원본 founded 컬럼(= 목표 founded)을 뜻하지 않는다.
            if normalize(name) in other_names:
                continue
            if phrase and f" {phrase} " in descriptions[target] and not common(phrase):
                mentioned.append(name)
        candidates = [name for name in columns if normalize(name) and normalize(name) in names]
        reason = "Source column 이름이 Target column 이름(또는 title)과 같습니다."
        if mentioned:
            candidates = mentioned
            reason = "Target column description 안에 Source column 이름이 단어로 들어 있습니다. 뜻까지 같은지는 확인하지 않았습니다."
        if not candidates and kb and dataset:
            scored = []
            for name in columns:
                doc = kb.column_doc(dataset, name)
                if doc:
                    scored.append((doc_similarity(target, definition, doc.text, shared_terms), name, doc.id))
            scored.sort(reverse=True)
            if scored and scored[0][0] >= 0.5 and (len(scored) == 1 or scored[1][0] < scored[0][0]):
                candidates = [scored[0][1]]
                reason = f"Source file metadata({scored[0][2]}) 설명이 Target column description과 겹칩니다."
        if not candidates:
            # 이름 유사도는 목표 키와만 비교한다. (제목 'Company ID'와 'company'가 비슷해 보이는 오류 방지)
            scored = sorted(((SequenceMatcher(None, normalize(name), normalize(target)).ratio(), name)
                             for name in columns if normalize(name)), reverse=True)
            if scored and scored[0][0] >= 0.8:
                candidates = [scored[0][1]]
                reason = f"Source column 이름이 Target column 이름과 철자가 비슷합니다 (유사도 {scored[0][0]:.2f})."
        if not candidates:
            reason = "Target column 이름·description과 맞는 Source column을 찾지 못했습니다."
        candidates = list(dict.fromkeys(candidates))
        status = "UNMAPPED"
        if candidates:
            status = "READY" if len(candidates) == 1 else "CONFLICT"
        suggestions.append({"target": target, "candidates": candidates, "status": status, "reason": reason})
    return suggestions


def default_transform(definition: dict, has_taxonomy: bool) -> tuple[str, dict]:
    """Target 타입만 보고 고르는 기본 변환. (로컬 규칙과 AI 규칙의 보완에 쓴다)"""
    if has_taxonomy:
        params = {"strip_footnotes": True, "on_missing": "keep"}
        if definition.get("type") == "array":
            params["separator"] = "auto"  # 목록 Target: 나눈 뒤 항목마다 표준값으로
        return "lookup", params
    if definition.get("format") == "date" or "YYYY-MM-DD" in definition.get("description", ""):
        return "date_format", {}
    kind = definition.get("type")
    if kind == "integer":
        return "cast", {"cast_to": "integer"}
    if kind == "number":
        return "cast", {"cast_to": "number"}
    if kind == "array":
        return "split", {"separator": "auto"}
    return "passthrough", {}
