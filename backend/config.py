"""서버 설정을 한 곳에서 읽는다.

- OpenAI 키와 모델 이름은 프로젝트 루트의 .env 파일에서 먼저 찾고, 없으면 서버 환경변수를 쓴다.
- 요청마다 다시 읽기 때문에 .env를 고친 뒤 서버를 재시작하지 않아도 된다.
- 키는 브라우저로 절대 보내지 않는다.
"""
import os
from pathlib import Path

from dotenv import dotenv_values

ROOT = Path(__file__).resolve().parents[1]
ENV_FILE = ROOT / ".env"
# 세션별 원본·규칙·결과와 테마 지식을 저장하는 로컬 폴더 (SCHEMABRIDGE_WORKSPACE로 바꿀 수 있다)
WORKSPACE = Path(os.getenv("SCHEMABRIDGE_WORKSPACE") or ROOT / "workspace")
DEFAULT_MODEL = "gpt-4o-mini"
DEFAULT_EMBEDDING_MODEL = "text-embedding-3-small"
DATA_DIR = ROOT / "data"                # 테마(Target Schema·분류표)를 읽는 폴더

MAX_FILES = 7                           # Source CSV 최대 7개
MAX_FILE_BYTES = 10 * 1024 * 1024       # 파일당 10MB 권장


def openai_settings() -> tuple[str, str]:
    """(API 키, 모델 이름)을 돌려준다. 키가 없으면 빈 문자열."""
    config = dotenv_values(ENV_FILE, interpolate=False)
    key = (config.get("OPENAI_API_KEY") or os.getenv("OPENAI_API_KEY", "")).strip()
    model = (config.get("OPENAI_MODEL") or os.getenv("OPENAI_MODEL") or DEFAULT_MODEL).strip()
    return key, model


def embedding_model() -> str:
    config = dotenv_values(ENV_FILE, interpolate=False)
    return (config.get("OPENAI_EMBEDDING_MODEL") or os.getenv("OPENAI_EMBEDDING_MODEL")
            or DEFAULT_EMBEDDING_MODEL).strip()
