"""외부 API 키 없이 실행할 수 있는 로컬 매핑 (Baseline).

1) 목표 설명에 원본 컬럼명이 직접 언급되면 그 컬럼 (단, 대부분의 설명에 나오는 흔한 단어는 제외)
2) 목표 이름·제목과 원본 이름이 같으면 그 컬럼
3) (참고 자료가 있으면) 원본 컬럼 정의와 목표 설명의 단어가 겹치는 컬럼
4) 이름 문자열 유사도가 높은 컬럼
"""
import re
from difflib import SequenceMatcher

from .knowledge import KnowledgeBase, tokens

STOPWORDS = {"the", "of", "a", "an", "in", "and", "or", "to", "for", "is", "as", "by", "with", "this", "that",
             "be", "are", "on", "at", "such", "should", "not", "it", "its", "company", "dataset", "value", "uses",
             "which", "when", "where", "whose", "typically", "associated", "related"}


def normalize(name: str) -> str:
    return re.sub(r"[\W_]+", "", name.casefold())


def words(text: str) -> str:
    return " " + " ".join(re.findall(r"[^\W_]+", text.casefold())) + " "


def doc_similarity(target: str, definition: dict, doc_text: str) -> float:
    """원본 컬럼 정의의 핵심 단어가 목표 설명에 얼마나 들어 있는지 (0~1).

    정의서 Chunk는 '컬럼 이름: 설명 (단위: …)' 형식이므로 설명 부분만 비교한다.
    """
    description = re.sub(r"\s*\(단위:[^)]*\)\s*$", "", doc_text.split(":", 1)[-1])
    doc = {t for t in tokens(description) if t not in STOPWORDS and len(t) > 2}
    goal = {t for t in tokens(f"{target} {definition.get('title', '')} {definition.get('description', '')}")
            if t not in STOPWORDS}
    return len(doc & goal) / len(doc) if doc else 0.0


def suggest(columns: dict, schema: dict, kb: KnowledgeBase | None = None, dataset: str | None = None) -> list:
    properties = schema.get("properties")
    if not isinstance(properties, dict) or not properties:
        raise ValueError("목표 스키마에는 비어 있지 않은 properties 객체가 필요합니다.")
    descriptions = {}
    for target, definition in properties.items():
        if not isinstance(definition, dict):
            raise ValueError(f"{target}의 스키마 정의는 객체여야 합니다.")
        description = definition.get("description", "")
        if not isinstance(description, str):
            raise ValueError(f"{target}의 description은 문자열이어야 합니다.")
        descriptions[target] = words(description)

    def common(phrase: str) -> bool:
        """목표가 3개 이상일 때, 설명의 1/3 넘게 등장하는 단어는 단서로 쓰지 않는다."""
        if len(descriptions) < 3:
            return False
        hits = sum(f" {phrase} " in text for text in descriptions.values())
        return hits / len(descriptions) > 1 / 3

    suggestions = []
    for target, definition in properties.items():
        names = {normalize(target)}
        if isinstance(definition.get("title"), str):
            names.add(normalize(definition["title"]))
        mentioned = []
        for name in columns:
            phrase = " ".join(re.findall(r"[^\W_]+", name.casefold()))
            if phrase and f" {phrase} " in descriptions[target] and not common(phrase):
                mentioned.append(name)
        candidates = [name for name in columns if normalize(name) and normalize(name) in names]
        reason = "목표 이름 또는 제목과 원본 이름이 일치합니다."
        if mentioned:
            candidates = mentioned
            reason = "목표 설명에서 원본 컬럼 이름을 찾았습니다. 문맥을 확인하세요."
        if not candidates and kb and dataset:
            scored = []
            for name in columns:
                doc = kb.column_doc(dataset, name)
                if doc:
                    scored.append((doc_similarity(target, definition, doc.text), name, doc.id))
            scored.sort(reverse=True)
            if scored and scored[0][0] > 0.5 and (len(scored) == 1 or scored[1][0] < scored[0][0]):
                candidates = [scored[0][1]]
                reason = f"원본 정의서({scored[0][2]})의 설명이 목표 설명과 겹칩니다."
        if not candidates:
            # 이름 유사도는 목표 키와만 비교한다. (제목 'Company ID'와 'company'가 비슷해 보이는 오류 방지)
            scored = sorted(((SequenceMatcher(None, normalize(name), normalize(target)).ratio(), name)
                             for name in columns if normalize(name)), reverse=True)
            if scored and scored[0][0] >= 0.8:
                candidates = [scored[0][1]]
                reason = f"이름 유사도 {scored[0][0]:.2f}로 가장 비슷한 원본 컬럼입니다."
        if not candidates:
            reason = "설명과 이름에서 직접 일치하는 원본 컬럼을 찾지 못했습니다."
        candidates = list(dict.fromkeys(candidates))
        status = "UNMAPPED"
        if candidates:
            status = "READY" if len(candidates) == 1 else "CONFLICT"
        suggestions.append({"target": target, "candidates": candidates, "status": status, "reason": reason})
    return suggestions


def default_transform(definition: dict, has_taxonomy: bool) -> tuple[str, dict]:
    """목표 타입만 보고 고르는 기본 변환. (로컬 규칙과 AI 규칙의 보완에 쓴다)"""
    if has_taxonomy:
        params = {"strip_footnotes": True, "on_missing": "keep"}
        if definition.get("type") == "array":
            params["separator"] = "auto"  # 목록 목표: 나눈 뒤 항목마다 표준값으로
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
