# SchemaBridge AI

서로 다른 출처의 CSV(최대 3개)를 목표 JSON Schema로 표준화하는 웹 서비스입니다.
AI는 매핑과 변환 **규칙**만 제안합니다. 단위나 정의가 불확실하면 사용자에게 묻고, 사용자가 승인한 규칙만 Python 엔진이 실행합니다.

```
업로드 → 프로파일링 → RAG(정의서 검색) → LLM 규칙 제안 → 불확실성 판단(확인 질문)
      → 사용자 답변·수정·승인 → 전체 변환 → 검증 → 최종 승인·다운로드
```

## 터미널에서 실행

```zsh
cd "/Users/daeun/Desktop/정다은/청취사_에이전트/미니_프로젝트/project"
conda activate schemabridge
python -m uvicorn backend.main:app --reload
```

`Application startup complete.`가 뜨면 [SchemaBridge](http://127.0.0.1:8000)를 여세요. 서버를 끄려면 **Control(⌃) + C**를 누릅니다.
새 환경을 처음 만들 때는 `conda env create -f environment.yml`을 한 번 실행하세요.

## 테마 선택

업로드 화면에서 **테마 선택**을 고르면 목표 스키마와 분류표를 `data/<도메인>/<난이도>/input/schemamatching/`에서 자동으로 불러옵니다. 테마는 companies, games, music, products, papers × base/easy/medium/hard입니다.
- **테마 지식(벡터 DB)**: 최종 승인한 규칙과 직접 추가한 용어 사전(예: `hw = hardware platform`)이 `workspace/themes/<도메인>.json`에 쌓입니다. 다음 분석에서 비슷한 컬럼의 후보와 근거로 쓰이고, 재사용한 규칙도 다시 승인해야 합니다.
- **임베딩**: OpenAI Embeddings(`OPENAI_EMBEDDING_MODEL`, 기본 `text-embedding-3-small`)를 쓰고, 호출이 실패하면 로컬 해시 벡터로 자동 전환합니다.

## 승인 전 의미 검사

이름이 같아도 뜻이 다를 수 있으므로, 검토 대기 규칙은 승인 전에 다음 세 가지를 거칩니다.
- **값 검사**: 규칙을 미리 적용해 목표 제약 통과율을 잽니다. 80% 미만이면 확인 질문을 띄웁니다.
- **정의서 대조**: 원본 정의서가 다른 목표를 가리키면 확인 질문을 띄웁니다.
- **근거 강도**: 강함·보통·약함으로 표시합니다. **근거 약함**(이름만 일치)은 '모두 승인'에서 빠지므로 하나씩 확인해야 합니다.

## Companies 예제 (파일 직접 업로드)

업로드 화면에서 **목표 스키마 파일 업로드**를 고르고 아래 파일을 선택합니다. (경로는 `data/companies/base/input/` 기준)

| 칸 | 파일 |
| --- | --- |
| 원본 데이터 | `data/dbpedia.csv`, `data/forbes.csv`, `data/fullcontact.csv` |
| 목표 스키마 | `schemamatching/target_schema.json` |
| 참고 자료 | `data/*_metadata.json`, `schemamatching/CLDR_Country_Taxonomy.csv`, `schemamatching/GICS_Industry_Taxonomy.csv` |

`sm_mapping_gold.json`, `sm_mapping.csv`, `normalization/*.csv`, `output/`은 평가 정답이므로 업로드하지 마세요. 서버가 거부합니다.

## 화면 구성

- **왼쪽**: 작업 단계 (업로드 → 프로파일링 → 매핑·규칙 → 변환·검증 → 결과)
- **가운데**: 규칙 표. 원본, 변환 공식, 상태, 근거, 이력, 미리보기, 직접 수정, 표준값 사전 편집, 승인을 다룹니다.
- **오른쪽**: AI Assistant. **매핑·규칙 단계에서만** 보입니다. 남은 확인 질문 목록과 대화가 있고, 대화로 만든 수정안은 **적용**을 눌러야 반영됩니다. 다른 단계에서는 패널을 숨기고 가운데를 넓게 씁니다. 변환·검증 결과에 문제가 있으면 **규칙으로 돌아가기**를 눌러 해당 규칙으로 이동합니다.

규칙 상태는 `READY`(검토 대기), `NEEDS_CONFIRMATION`(확인 필요), `CONFLICT`(후보 충돌), `UNMAPPED`(미매핑), `APPROVED`(승인), `FAILED`(실패)입니다.
확인 질문이 남은 규칙은 승인할 수 없습니다. 승인되지 않은 목표는 결과에서 비워 두고 '보류'로 보고합니다.

## AI 매핑 켜기

`.env`에 아래처럼 적습니다. 요청마다 다시 읽으므로 서버를 재시작하지 않아도 됩니다. `.env`는 Git에서 제외됩니다.

```
OPENAI_API_KEY=sk-...
OPENAI_MODEL=gpt-4o-mini
```

OpenAI로 보내는 것은 목표 정의, 컬럼 프로파일(타입·결측률·고유값 수·범위), 컬럼당 샘플 최대 5개(각 160자), 관련 정의서 일부입니다. 원본 전체 행은 보내지 않습니다.
표준값 사전을 만들 때는 분류표에서 바로 찾지 못한 원본 고유값(빈도 상위 300개까지)을 보냅니다.
키가 없거나 호출이 실패하면(예: HTTP 429 할당량 부족) 로컬 매핑으로 대체하고, 규칙 표의 '방법'에 사유를 표시합니다.

## 구조

| 파일 | 역할 |
| --- | --- |
| `backend/main.py` | FastAPI 화면·API |
| `backend/workflow.py` | 세션 상태, 승인 제어, 실행, 결과 파일 저장 (`workspace/<세션>/`) |
| `backend/profiling.py` | CSV 읽기(문자열 그대로)와 컬럼 프로파일 |
| `backend/knowledge.py` | 참고 자료 분할·BM25 검색(RAG), 분류표 조회, 정답 파일 차단 |
| `backend/mapping.py` | 로컬 매핑 기준선 (이름·설명·정의서·문자열 유사도) |
| `backend/ai_mapping.py` | LLM 규칙 제안(Structured Outputs), 표준값 사전 생성 |
| `backend/rules.py` | 규칙 구조, 수정·버전 관리, 불확실성 정책(언제 물을지) |
| `backend/semantic.py` | 승인 전 의미 검사 (값 검사, 정의서 대조, 근거 강도) |
| `backend/themes.py`, `backend/vectors.py` | 테마 레지스트리, 테마 지식 벡터 DB |
| `backend/engine.py` | 허용된 변환 함수 실행 (passthrough, cast, scale, date_format, lookup, clean_text, concatenate, split) |
| `backend/validation.py` | 스키마 제약, 행 보존, 신규 결측, 정보 손실, 추적률 |
| `backend/agent.py` | AI Assistant (도구 호출, 수정안 제안, 답변 해석) |
| `backend/llm.py`, `backend/config.py` | OpenAI 호출, 키·모델 설정 |
| `frontend/index.html` | 단일 파일 화면 |
| `evaluation/` | 벤치마크 평가기 |

## 테스트와 평가

```zsh
python -m unittest discover -s tests       # 단위·흐름 테스트 (OpenAI 호출 없음)
python -m evaluation.evaluate              # 로컬 실험군 평가
python -m evaluation.evaluate --ai         # LLM 실험군까지 평가 (OpenAI 비용 발생)
```

평가기는 다음 지표를 계산해 `evaluation/results/`에 저장합니다.
- 매핑 Precision, Recall, F1
- Cell Accuracy (전체, 변환 필요 셀, 보존 셀, 속성별, 레코드 커버리지)
- 불확실성 Precision, Recall, 위험 자동 변환율, 불필요 질문율
- 행 보존율, 제약 위반율

실험군은 기획서 14.5와 같습니다.

| 실험군 | 구성 |
| --- | --- |
| `baseline_a` | 문자열 기준선 |
| `baseline_b` | LLM |
| `proposed_a` | LLM + RAG |
| `proposed_b` | LLM + RAG + 모의 사용자 답변 |

'확인이 필요한 항목' 정답(`evaluation/companies_uncertainty.json`)과 모의 답변(`companies_mock_answers.json`)은 직접 정의한 것입니다. 공개 벤치마크 정답이 아닙니다.
