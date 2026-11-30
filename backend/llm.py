"""OpenAI Chat Completions 호출을 담당한다.

- 외부 라이브러리 없이 표준 라이브러리 urllib로 요청한다.
- structured(): Pydantic 모델을 JSON Schema(strict)로 넘겨 응답 형식을 고정한다.
- chat(): Agent 대화처럼 도구(function calling)를 쓰는 자유 형식 호출.
- 실패하면 LLMError를 던지고, 메시지에는 화면에 보여줄 한국어 사유를 담는다.
"""
import json
from http.client import HTTPException
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from pydantic import BaseModel, ValidationError

from .config import openai_settings

API_URL = "https://api.openai.com/v1/chat/completions"


class LLMError(Exception):
    """AI 호출이 실패했을 때 사용. str(error)는 사용자에게 보여줄 사유."""


def available() -> bool:
    return bool(openai_settings()[0])


def model_name() -> str:
    return openai_settings()[1]


def strict_schema(model: type[BaseModel]) -> dict:
    """Pydantic 스키마에서 Structured Outputs가 받지 않는 'default' 키를 지운다."""
    def clean(node):
        if isinstance(node, dict):
            return {k: clean(v) for k, v in node.items() if k != "default"}
        if isinstance(node, list):
            return [clean(v) for v in node]
        return node
    return clean(model.model_json_schema())


def _http_cause(exc: HTTPError) -> str:
    cause = f"OpenAI 요청 실패 (HTTP {exc.code})"
    try:
        body = json.loads(exc.read(8192))
    except (ValueError, OSError, HTTPException):
        body = {}
    detail = body.get("error") if isinstance(body, dict) else None
    if isinstance(detail, dict):
        codes = {detail.get("code"), detail.get("type")}
        if "insufficient_quota" in codes:
            cause += " · API 할당량 부족 (insufficient_quota)"
        elif "rate_limit_exceeded" in codes:
            cause += " · 요청 속도 한도 초과 (rate_limit_exceeded)"
        elif exc.code in (400, 404) and isinstance(detail.get("message"), str):
            cause += " · " + detail["message"][:160]
    return cause


def _post(payload: dict, timeout: int) -> dict:
    key, model = openai_settings()
    if not key:
        raise LLMError("서버에 OPENAI_API_KEY가 설정되지 않았습니다")
    payload = {"model": model, **payload}
    request = Request(API_URL, data=json.dumps(payload).encode(),
                      headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"})
    try:
        with urlopen(request, timeout=timeout) as response:
            return json.load(response)["choices"][0]["message"]
    except HTTPError as exc:
        raise LLMError(_http_cause(exc)) from exc
    except (URLError, OSError, HTTPException) as exc:
        raise LLMError("OpenAI 연결 실패") from exc
    except (ValueError, KeyError, IndexError, TypeError) as exc:
        raise LLMError("AI 응답 형식 오류") from exc



def structured(system: str, user: dict | str, schema: type[BaseModel], timeout: int = 90,
               fast: bool = False) -> BaseModel:
    """형식이 고정된 JSON 응답을 받아 Pydantic 객체로 검증해 돌려준다.

    fast=True: 추론 모델이면 추론을 끄고(reasoning_effort=none) 빠르게 답하게 한다. 이 설정을 모르는 모델이면 빼고 다시 보낸다.
    """
    content = user if isinstance(user, str) else json.dumps(user, ensure_ascii=False)
    payload = {
        "messages": [{"role": "system", "content": system}, {"role": "user", "content": content}],
        "response_format": {"type": "json_schema", "json_schema": {
            "name": schema.__name__.lower(), "strict": True, "schema": strict_schema(schema)}},
    }
    if fast:
        try:
            message = _post({**payload, "reasoning_effort": "low"}, timeout)
        except LLMError as exc:
            if "reasoning" not in str(exc):
                raise
            message = _post(payload, timeout)
    else:
        message = _post(payload, timeout)
    try:
        return schema.model_validate_json(message.get("content") or "")
    except (ValidationError, ValueError) as exc:
        raise LLMError("AI 응답 검증 실패") from exc


def chat(messages: list[dict], tools: list[dict] | None = None, timeout: int = 90) -> dict:
    """도구 호출이 가능한 일반 대화. OpenAI의 assistant 메시지(dict)를 그대로 돌려준다."""
    payload = {"messages": messages}
    if tools:
        payload["tools"] = tools
    try:
        return _post(payload, timeout)
    except LLMError as exc:
        # 일부 추론 모델(예: gpt-6-luna)은 기본 추론 설정으로는 도구 호출을 거부한다 → 추론을 끄고 한 번 더 시도
        if tools and "reasoning_effort" in str(exc):
            return _post({**payload, "reasoning_effort": "none"}, timeout)
        raise
