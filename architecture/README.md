# SchemaBridge 아키텍처

`project_combine`의 현재 코드 기준 동작 흐름입니다. 각 다이어그램은 같은 폴더의 `.mmd` 파일과 내용이 같습니다.

| 파일 | 내용 |
| --- | --- |
| `01_overview.mmd` | 전체 구조 |
| `02_user_flow.mmd` | 사용자 흐름 (STEP 01 → 05) |
| `03_mapping_sequence.mmd` | 매핑 시작 순서 |
| `04_rule_states.mmd` | 규칙 상태 |
| `05_rag.mmd` | RAG (Source file metadata) |

## 1. 전체 구조

브라우저 화면이 FastAPI(`main.py`)를 거쳐 `workflow.py`를 부르고, `workflow.py`가 처리 모듈을 조합합니다. 상태는 `workspace/<세션>/`에 저장하고, AI 호출은 모두 `llm.py`를 거칩니다.

```mermaid
%% 01. 전체 구조: 브라우저 → FastAPI → 모듈 → 저장소·OpenAI
flowchart LR
    subgraph Browser["브라우저 · frontend/index.html"]
        UI["첫 페이지<br/>STEP 01 업로드 · 파일 미리보기<br/>STEP 02 데이터 프로파일<br/>STEP 03 매핑·규칙 + AI Assistant<br/>STEP 04 변환·검증 · STEP 05 결과"]
    end

    subgraph API["backend/main.py · FastAPI"]
        EP["/api/sessions · /mapping · /rules/*<br/>/preserve-column · /chat · /proposals<br/>/run · /finalize · /download"]
    end

    subgraph Core["Workflow Controller · backend/workflow.py"]
        WF["세션 생성 · 매핑 시작<br/>답변 · 다시 선택 · 수정 · 승인<br/>원본 컬럼 유지 · 실행 · 결과 파일"]
    end

    subgraph Modules["처리 모듈"]
        PROF["profiling.py<br/>CSV 읽기 · 컬럼 프로파일"]
        KNOW["knowledge.py<br/>Taxonomy 조회 · metadata 조각 · BM25"]
        AIM["ai_mapping.py<br/>규칙 초안 · Taxonomy 매칭표"]
        MAP["mapping.py<br/>로컬 매핑 (평가 기준선 전용)"]
        RULE["rules.py<br/>규칙 구조 · 확인 질문"]
        SEM["semantic.py<br/>값 검사 · 근거 강도(= AI 확신도)"]
        ENG["engine.py<br/>허용된 변환 실행"]
        VAL["validation.py<br/>제약·행 보존·결측 검증"]
        AGT["agent.py<br/>AI Assistant (도구 호출)"]
        LLM["llm.py · config.py<br/>OpenAI 호출 · .env"]
    end

    subgraph Storage["로컬 저장소"]
        WS["workspace/&lt;세션&gt;/<br/>session.json · sources · references · output"]
    end

    OPENAI[("OpenAI API<br/>Chat")]

    UI -- "HTTP · JSON" --> EP --> WF
    WF --> PROF & KNOW & AIM & RULE & SEM & ENG & VAL & AGT
    AIM --> MAP & RULE & SEM & KNOW
    SEM --> ENG & VAL
    AIM & AGT --> LLM --> OPENAI
    WF <--> WS
```

## 2. 사용자 흐름 (STEP 01 → 05)

업로드와 프로파일은 외부로 아무것도 보내지 않습니다. OpenAI 호출은 STEP 03의 **매핑 시작**과 AI Assistant 대화에서만 일어납니다. 확인·승인이 모두 끝나야 STEP 04로 넘어갈 수 있습니다.

```mermaid
%% 02. 사용자 흐름: 화면 단계와 서버 API
flowchart TD
    HOME["첫 페이지<br/>파일 올리고 시작하기"] --> UP

    subgraph S1["STEP 01 · Upload Files"]
        UP["파일 선택<br/>Source Data CSV (최대 7개) · Target Schema JSON<br/>Taxonomy CSV (선택) · Source File Metadata (선택)"]
        PV["파일 미리보기 (브라우저 안에서만)<br/>역할별 묶음 · 행·컬럼 수 · 필요한 Taxonomy 점검"]
        UP --> PV
    end

    PV -- "분석 시작<br/>POST /api/sessions" --> CREATE

    subgraph C["workflow.create() · 외부 전송 없음"]
        CREATE["CSV 읽기 · 컬럼 프로파일"]
        CLS{"업로드한 참고 파일 분류"}
        TAX["Taxonomy<br/>(Target Schema가 가리키는 CSV)"]
        META["Source file metadata<br/>(JSON·TXT·MD → 조각으로 색인)"]
        CREATE --> CLS
        CLS --> TAX & META
    end

    C --> S2["STEP 02 · Data Profile<br/>요약 타일 · 타입 · 결측률 막대 · 식별자 후보 · 자주 나오는 값"]
    S2 -- "다음 →" --> S3START

    subgraph S3["STEP 03 · Mapping & Rule Review"]
        S3START["매핑 시작 카드<br/>(OpenAI로 보내는 항목 안내)"]
        MAPRUN["POST /mapping<br/>workflow.start_mapping()"]
        TABLE["Source column 기준 규칙 표<br/>미리보기 · 수정 · 설명·근거"]
        ASSIST["AI Assistant<br/>확인 질문 목록 · 진행 막대 · 완료한 질문"]
        ACT{"사용자 처리"}
        S3START -- "매핑 시작" --> MAPRUN --> TABLE & ASSIST
        TABLE & ASSIST --> ACT
        ACT -- "선택지 답변 · POST /answer" --> TABLE
        ACT -- "다시 선택 · POST /reopen" --> ASSIST
        ACT -- "수정 · Taxonomy 값 고르기 · POST /edit" --> TABLE
        ACT -- "원본 컬럼 유지 · POST /preserve-column" --> TABLE
        ACT -- "승인 · POST /approve, /approve-ready" --> READY
        ACT -- "대화 · POST /chat → 수정안 적용 /proposals" --> TABLE
        READY{"확인·승인이<br/>모두 끝났나?<br/>(run_readiness)"}
        READY -- 아니오 --> ACT
    end

    READY -- 예 --> RUN

    subgraph S4["STEP 04 · Transform & Validate"]
        RUN["POST /run<br/>승인된 규칙만 전체 행에 적용 (engine.py)"]
        CHECK["검증 (validation.py)<br/>제약 위반 · 행 보존 · 신규 결측 · 필수 값 누락 · 정보 손실"]
        RUN --> CHECK
        CHECK -- "규칙으로 돌아가기" --> TABLE
    end

    CHECK --> S5["STEP 05 · Result<br/>최종 승인 (POST /finalize)<br/>다운로드: Source별 CSV · 통합 CSV · 규칙 JSON · 보고서"]
```

## 3. 매핑 시작 순서

컬럼 매칭은 LLM만 합니다. AI를 쓸 수 없으면 로컬 매핑으로 바꾸지 않고 경고를 띄웁니다. LLM 결과는 Taxonomy 매칭표 → 단위·후보 질문 → Taxonomy 확인 → 값 검사 → 숫자 Source 중복 확인을 거칩니다. 근거 강도는 LLM이 매긴 확신도입니다.

```mermaid
%% 03. '매핑 시작'을 눌렀을 때 함수 호출 순서 (Source 파일마다, 최대 3개 동시)
sequenceDiagram
    autonumber
    actor U as 사용자
    participant M as main.py
    participant W as workflow.py
    participant A as ai_mapping.propose()
    participant K as knowledge.py (BM25)
    participant L as llm.py → OpenAI
    participant P as mapping.py (로컬)
    participant R as rules.py
    participant S as semantic.py

    U->>M: POST /api/sessions/{id}/mapping
    M->>W: start_mapping(session)
    loop Source 파일마다
        W->>A: propose(파일, 프로파일, 행, Target Schema, kb, Taxonomy, 출처)
        A->>K: retrieve() — Source column과 이름이 같은 metadata 설명 (검색 없음)
        K-->>A: documents (Source file metadata 조각)
        alt API 키 있음
            A->>L: structured(지시문, Target column 정의 + 컬럼 프로파일 + documents)
            alt 성공 + 서버 검증 통과
                L-->>A: 규칙 초안 (sources · transform · reason · evidence_ids · confidence · 질문)
            else 실패 (401·429·형식 오류·없는 컬럼)
                A-->>U: ⚠ 경고 팝업 "OpenAI API에 연결할 수 없습니다" (매핑 저장 안 함)
            end
        else API 키 없음
            A-->>U: ⚠ 매핑 시작 버튼 비활성 · 연결 안 됨 안내
        end
        Note over A,P: mapping.py 로컬 매핑은 평가기 Baseline A에서만 사용
        loop 규칙(Target column)마다
            A->>A: build_value_table() — Taxonomy 파일 대응표 → 남은 값 전부 LLM (계층 참고, 확신도 low·null은 질문)
            A->>R: assess() — 후보 충돌 · 단위(metadata 단위 참고) · 날짜 순서 질문
            A->>A: review_standard_values() — 매칭 못 한 값이 있으면 Taxonomy 확인 질문
            A->>S: review() — 값 검사(80%) · 근거 강도 = LLM 확신도
        end
        A->>S: review_shared_numeric_sources() — 숫자 Source 하나를 여러 Target에 쓰면 확인 질문
        A-->>W: 규칙 목록 · 방법(OpenAI/로컬) · 안내
    end
    W->>W: missing_metadata() — 같은 이름 설명이 없는 컬럼 → 경고 목록
    W->>W: session.json 저장 (mapping 완료)
    W-->>M: 세션 상태
    M-->>U: 규칙 표 + 확인 질문 목록 (+ ⚠ metadata 누락 경고 팝업)
```

## 4. 규칙 상태

규칙 하나는 Target column 하나입니다. 확인 질문이 남은 규칙(CONFLICT, NEEDS_CONFIRMATION)은 승인할 수 없고, 답을 잘못 골랐으면 **다시 선택**으로 질문 상태로 되돌릴 수 있습니다. 사용자 답변은 근거 강도를 바꾸지 않고 변경 이력에만 남습니다.

```mermaid
%% 04. 규칙(Target column 하나) 상태 변화
stateDiagram-v2
    [*] --> UNMAPPED: Source column 후보 없음
    [*] --> CONFLICT: 후보가 여럿 · 숫자 Source 중복
    [*] --> NEEDS_CONFIRMATION: 단위·날짜·의미·Taxonomy 확인 필요
    [*] --> READY: 확인할 것 없음

    CONFLICT --> READY: 질문 답변 (Source 선택)
    CONFLICT --> UNMAPPED: '매핑하지 않음' 선택
    NEEDS_CONFIRMATION --> READY: 질문 답변 · 수정 · Taxonomy 값 선택
    NEEDS_CONFIRMATION --> UNMAPPED: '매핑하지 않음' 선택
    UNMAPPED --> READY: 직접 수정 (Source 지정)

    READY --> APPROVED: 승인 (AI 확신도 낮음은 개별 승인만)
    APPROVED --> READY: 승인 취소 · 규칙 수정
    APPROVED --> FAILED: 실행 중 변환 실패 50% 이상
    FAILED --> APPROVED: 다시 승인

    READY --> NEEDS_CONFIRMATION: 다시 선택 (답변 취소)
    READY --> CONFLICT: 다시 선택 (답변 취소)

    note right of APPROVED
        STEP 04 실행 조건:
        모든 규칙이 APPROVED 또는 UNMAPPED
        (확인·승인 남은 규칙 0개)
    end note
```

## 5. RAG (Source file metadata)

업로드한 Source file metadata에서 Source column과 이름이 같은 설명을 바로 가져와 LLM에 보냅니다. 데이터셋에 따라 다르게 처리하지 않습니다. 규칙의 근거에는 LLM이 실제로 인용한 조각만 남깁니다. Taxonomy는 RAG가 아니라 정확한 사전 조회입니다.

```mermaid
%% 05. RAG: 업로드한 Source file metadata 색인 · 검색 · 사용처 (모든 데이터셋 동일)
flowchart LR
    UPMETA["업로드한 Source file metadata<br/>(JSON · TXT · MD)"]

    subgraph Index["색인 (업로드할 때 · workflow.create)"]
        CHUNK["chunk_document()<br/>JSON variableMeasured: 컬럼 1개 = 조각 1개<br/>'컬럼 이름: 설명 (단위: …)'<br/>파일명 ↔ Source CSV 연결 (forbes_metadata ↔ forbes.csv)"]
        KB[("세션 KnowledgeBase<br/>session.json의 chunks<br/>(BM25 색인은 AI Assistant 검색용)")]
        UPMETA --> CHUNK --> KB
    end

    subgraph Search["가져오기 (매핑 시작 · ai_mapping.retrieve)"]
        BM["Source column마다 같은 이름의 컬럼 설명을 바로 가져옴 (검색 없음)<br/>+ 데이터셋 설명 · 최대 60개<br/>같은 이름이 없으면 매핑 후 ⚠ 경고 팝업"]
        DOCS["documents"]
        KB --> BM --> DOCS
    end

    subgraph Use["사용처"]
        U1["① AI 매핑 요청에 함께 보냄<br/>→ LLM이 인용한 조각(evidence_ids)만 규칙 근거로 저장"]
        U2["② 단위 확인 (rules.assess)<br/>metadata 단위 vs 실제 값"]
        U3["③ AI Assistant search_documents 도구"]
        U4["④ 로컬 매핑 (평가 기준선 전용)"]
    end

    DOCS --> U1
    KB --> U2 & U3 & U4

    TAXNOTE["참고: Taxonomy는 RAG가 아님<br/>(업로드한 Taxonomy CSV를 정확히 사전 조회)"]
```
