# SchemaBridge (통합 버전)

다은 버전(`project`의 `_daeun` 파일)과 예진 버전(`project_yejin`)을 합친 버전입니다.

| 단계 | 기준 | 내용 |
| --- | --- | --- |
| 첫 페이지, STEP 01 업로드, STEP 02 데이터 프로파일 | **다은** | 파일 블록, 파일 미리보기(역할별 묶음), Target Schema 형식 예시, 프로파일 요약 타일과 상세. 업로드할 때는 프로파일만 계산하고 외부로 보내지 않음 |
| STEP 03 매핑·규칙 검토 | **예진** (매핑 시작 카드만 다은) | 원본 컬럼 기준 규칙 표, 규칙별 AI 대화, 표준값 확인 질문과 선택, 숫자 원본 중복 확인, 원본 컬럼 그대로 유지, 확인·승인이 끝나야 STEP 04로 이동 |
| STEP 04 변환·검증, STEP 05 결과 | 예진 결과 표시 + 다은 화면 | 필수 값 누락 검증, 원본 유지 컬럼 표시 |

업로드한 파일(Source CSV 최대 7개, Target Schema JSON, Taxonomy CSV, Source file metadata JSON·TXT)을 사용합니다. 테마 선택은 없습니다.

**RAG:** 업로드한 Source file metadata를 컬럼 단위로 나눠 두고, Source column과 이름이 같은 설명을 검색 없이 바로 가져와(같은 이름이 없으면 경고 팝업) AI 매핑 요청에 함께 보냅니다. 규칙의 근거에는 LLM이 인용한 조각만 남깁니다. 데이터셋에 따라 자동으로 붙는 자료나 벡터 DB는 없습니다.

## 실행

```zsh
cd "/Users/daeun/Desktop/정다은/청취사_에이전트/미니_프로젝트/project_combine"
conda activate schemabridge
python -m uvicorn backend.main:app --reload
```

[http://127.0.0.1:8000](http://127.0.0.1:8000)을 엽니다. `data` 폴더는 `../project/data`를 가리키는 바로가기(심볼릭 링크)라 데이터를 복사하지 않았습니다.

## AI 호출 시점

| 동작 | OpenAI 호출 |
| --- | --- |
| 업로드, 파일 미리보기, 데이터 프로파일 | 없음 |
| STEP 03 **매핑 시작** | Target column 정의, 컬럼 프로파일, 컬럼당 값 예시 최대 5개, 관련 Source file metadata 일부, Taxonomy 파일에서 바로 찾지 못한 값 전부(100개씩)와 Taxonomy 계층(표준값·상위·하위 분류) |
| STEP 03 AI Assistant 대화 | 선택한 규칙에 대한 대화 |

## 테스트와 평가

```zsh
python -m unittest discover -s tests     # 40개
python -m evaluation.evaluate            # 로컬 실험군 (--ai를 붙이면 LLM 실험군까지)
```

| 테스트 | 내용 |
| --- | --- |
| `test_analysis.py` | Taxonomy, 변환 엔진, 검증 단위 테스트 (예진) |
| `test_step3.py` | STEP 03 규칙 검토: 값 검사, 표준값 확인, 숫자 원본 중복, 원본 유지, 승인 후 실행, 필수 값 누락 (예진 테스트를 통합 흐름에 맞춤) |
| `test_flow.py` | 업로드 → 매핑 시작 → 답변 → 승인 → 실행, 규칙별 대화 (다은 + 예진) |
| `test_ai_mapping.py` | AI 매핑 요청 형식, 실패 시 로컬 대체 |

## 구조

| 파일 | 출처 |
| --- | --- |
| `backend/config.py`, `llm.py`, `profiling.py` | 공통 (원본 CSV 최대 7개) |
| `backend/knowledge.py`, `rules.py`, `engine.py`, `validation.py`, `mapping.py` | 예진 |
| `backend/semantic.py`, `ai_mapping.py`, `agent.py` | 예진 (AI Assistant 검색 포함) |
| `backend/workflow.py` | 다은(업로드·프로파일, 매핑 시작) + 예진(답변·수정·원본 유지·실행 조건·결과 파일) |
| `backend/main.py` | 다은 + 예진 API(원본 유지, 표준값 목록, 승인 후 실행) |
| `frontend/index.html` | 다은 화면 + 예진 STEP 03 표·AI Assistant 패널·STEP 04 결과 표 |
