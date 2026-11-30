"""작은 벡터 DB: 텍스트를 벡터로 바꿔 JSON 파일에 저장하고, 코사인 유사도로 비슷한 항목을 찾는다.

임베딩 방식 (자동 선택)
- openai:<모델>  OpenAI Embeddings. 동의어·의미 유사성을 잘 잡는다. 크레딧이 필요하다.
- local-hash-v1  설치가 필요 없는 로컬 벡터. 단어와 글자 3-gram을 해시해 만든다.
                 철자가 비슷한 컬럼명·샘플 값(prod_title, PS4)은 잘 찾지만, 뜻만 같은 단어(hw ↔ platform)는 못 찾는다.
OpenAI 호출이 실패하면(예: 크레딧 부족) 로컬 벡터로 자동 전환하고, 5분 동안은 다시 시도하지 않는다.
항목마다 원문을 저장하므로, 임베딩 방식이 바뀌면 필요한 벡터를 다시 계산한다.
"""
import hashlib
import json
import math
import threading
import time
from pathlib import Path

from . import llm
from .config import embedding_model
from .knowledge import tokens

LOCAL = "local-hash-v1"
DIM = 2048
_openai_down_until = 0.0
_state_lock = threading.Lock()


def local_vector(text: str) -> dict[str, float]:
    """단어(가중치 1)와 단어 안의 글자 3-gram(가중치 0.5)을 해시해 희소 벡터로 만든다."""
    vector: dict[str, float] = {}
    for word in tokens(text):
        features = [(word, 1.0)]
        padded = f"#{word}#"
        features += [(padded[i:i + 3], 0.5) for i in range(len(padded) - 2)]
        for feature, weight in features:
            index = str(int(hashlib.md5(feature.encode()).hexdigest(), 16) % DIM)
            vector[index] = vector.get(index, 0.0) + weight
    norm = math.sqrt(sum(v * v for v in vector.values())) or 1.0
    return {k: round(v / norm, 5) for k, v in vector.items()}


def cosine(a, b) -> float:
    if isinstance(a, dict):
        if len(a) > len(b):
            a, b = b, a
        return sum(v * b.get(k, 0.0) for k, v in a.items())
    return sum(x * y for x, y in zip(a, b))


def current_embedder() -> str:
    if llm.available() and time.time() >= _openai_down_until:
        return f"openai:{embedding_model()}"
    return LOCAL


def embed(texts: list[str]) -> tuple[str, list]:
    """(사용한 임베딩 방식, 벡터 목록)."""
    global _openai_down_until
    name = current_embedder()
    if name != LOCAL and texts:
        try:
            vectors = llm.embed(texts, name.split(":", 1)[1])
            return name, [[round(x, 6) for x in v] for v in vectors]
        except llm.LLMError:
            with _state_lock:
                _openai_down_until = time.time() + 300
    return LOCAL, [local_vector(t) for t in texts]


class VectorStore:
    """JSON 파일 하나 = 벡터 DB 하나. 항목: {id, kind, text, meta, vectors: {임베딩 방식: 벡터}}"""

    def __init__(self, path: Path):
        self.path = path
        self.lock = threading.RLock()
        self.entries: list[dict] = []
        if path.exists():
            self.entries = json.loads(path.read_text(encoding="utf-8")).get("entries", [])

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        temp = self.path.with_suffix(".tmp")
        temp.write_text(json.dumps({"entries": self.entries}, ensure_ascii=False), encoding="utf-8")
        temp.replace(self.path)

    def upsert(self, entry_id: str, kind: str, text: str, meta: dict) -> None:
        with self.lock:
            self.entries = [e for e in self.entries if e["id"] != entry_id]
            self.entries.append({"id": entry_id, "kind": kind, "text": text, "meta": meta, "vectors": {}})

    def remove(self, entry_id: str) -> bool:
        with self.lock:
            before = len(self.entries)
            self.entries = [e for e in self.entries if e["id"] != entry_id]
            return len(self.entries) != before

    def _ensure(self, name: str) -> None:
        """name 방식의 벡터가 없는 항목은 계산해서 채운다."""
        missing = [e for e in self.entries if name not in e["vectors"]]
        if not missing:
            return
        used, vectors = embed([e["text"] for e in missing]) if name != LOCAL else \
            (LOCAL, [local_vector(e["text"]) for e in missing])
        for entry, vector in zip(missing, vectors):
            entry["vectors"][used] = vector
        self.save()

    def search(self, queries: list[str], k: int = 3, kinds: set[str] | None = None,
               min_score: float = 0.0) -> list[list[tuple[float, dict]]]:
        """질의 여러 개를 한 번에 검색한다. 질의마다 [(유사도, 항목)] 상위 k개."""
        with self.lock:
            pool = [e for e in self.entries if not kinds or e["kind"] in kinds]
            if not pool or not queries:
                return [[] for _ in queries]
            name, query_vectors = embed(queries)
            self._ensure(name)
            if name != LOCAL and any(name not in e["vectors"] for e in pool):
                name = LOCAL
                query_vectors = [local_vector(query) for query in queries]
                self._ensure(name)
            results = []
            for vector in query_vectors:
                scored = [(cosine(vector, e["vectors"][name]), e) for e in pool if name in e["vectors"]]
                scored = [x for x in scored if x[0] >= min_score]
                scored.sort(key=lambda x: -x[0])
                results.append(scored[:k])
            return results
