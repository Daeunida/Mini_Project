"""FastAPI 서버 (통합 버전): 화면(index.html)과 HTTP·JSON API를 제공한다.

실행: python -m uvicorn backend.main:app --reload
- STEP 01·02 (업로드·데이터 프로파일): daeun 버전. 업로드한 파일만 사용하고 테마·RAG가 없다.
- STEP 03 (매핑·규칙 검토): yejin 버전의 규칙 검토 로직 (Source column 유지, 표준값 확인, 승인 후 실행).

흐름: 업로드(/api/sessions) → 규칙 검토(answer/edit/approve, chat) → 실행·검증(/run) → 최종 승인·다운로드
"""
from pathlib import Path

from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field

from . import agent, workflow
from .ai_mapping import propose
from .knowledge import load_taxonomies
from .profiling import read_csv, profile_rows

app = FastAPI(title="SchemaBridge")
INDEX = Path(__file__).resolve().parents[1] / "frontend" / "index.html"


class UploadedFile(BaseModel):
    name: str
    text: str


class SessionInput(BaseModel):
    """Source Data CSV(최대 7개) + Target Schema(JSON) + Taxonomy(선택, 스키마가 가리키는 CSV)."""
    files: list[UploadedFile]
    target_schema: dict | None = None
    references: list[UploadedFile] = Field(default_factory=list)


class AnalysisInput(BaseModel):
    """이전 버전 호환용: CSV 하나와 스키마만 받아 매핑 후보를 돌려준다."""
    csv_text: str
    target_schema: dict


class AnswerInput(BaseModel):
    option: int | None = None
    text: str | None = None


class EditInput(BaseModel):
    patch: dict
    note: str = "사용자 직접 수정"


class ChatInput(BaseModel):
    message: str
    rule_id: str | None = None


class PreserveColumnInput(BaseModel):
    """Source column을 Target Schema와 별도로 이름·값 그대로 결과에 남길지 (yejin)."""
    file: str
    column: str
    preserve: bool


def guard(action):
    """도메인 오류를 HTTP 오류로 바꾼다. ValueError → 422, KeyError → 404."""
    try:
        return action()
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc.args[0]) if exc.args else "찾을 수 없습니다.") from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@app.get("/")
def index():
    # 화면을 고친 뒤 브라우저가 예전 index.html을 다시 쓰지 않도록 캐시하지 않는다
    return FileResponse(INDEX, headers={"Cache-Control": "no-store"})


@app.post("/api/analyze")
def analyze(request: AnalysisInput):
    def run():
        properties = request.target_schema.get("properties")
        if not isinstance(properties, dict) or not properties:
            raise ValueError("Target Schema에는 비어 있지 않은 properties 객체가 필요합니다.")
        headers, rows = read_csv(request.csv_text)
        profile = profile_rows(headers, rows)
        taxonomies, _ = load_taxonomies(request.target_schema, {})
        rules, method, _ = propose(0, "source.csv", profile, rows, request.target_schema, None, taxonomies)
        mapping = [{"target": r.target, "candidates": r.candidates, "status": r.status, "reason": r.reason}
                   for r in rules]
        return {"profile": profile, "mapping": mapping, "method": method}
    return guard(run)


@app.post("/api/sessions")
def create_session(request: SessionInput):
    return guard(lambda: workflow.create([f.model_dump() for f in request.files], request.target_schema,
                                         [r.model_dump() for r in request.references]).public())


@app.get("/api/sessions/{sid}")
def get_session(sid: str):
    return guard(lambda: workflow.load(sid).public())


@app.get("/api/sessions/{sid}/rules/{rid}/preview")
def preview_rule(sid: str, rid: str):
    return guard(lambda: {"rows": workflow.rule_preview(workflow.load(sid), rid)})


@app.get("/api/sessions/{sid}/rules/{rid}/table")
def rule_table(sid: str, rid: str):
    def run():
        session = workflow.load(sid)
        rule = session.rule(rid)
        origin, note = rule.params.table_origin or {}, rule.params.table_note or {}
        taxonomy = session.taxonomies.get(rule.target)
        return {"rows": [[k, v, origin.get(k), note.get(k) if origin.get(k) != "user" else None]
                         for k, v in (rule.params.table or {}).items()],
                "standards": taxonomy.values if taxonomy else []}   # 화면에서 표준값을 고를 수 있게 목록도 보낸다
    return guard(run)


@app.post("/api/sessions/{sid}/rules/{rid}/answer")
def answer_rule(sid: str, rid: str, request: AnswerInput):
    def run():
        session = workflow.load(sid)
        workflow.answer(session, rid, request.option, request.text)
        return session.public()
    return guard(run)


@app.post("/api/sessions/{sid}/rules/{rid}/reopen")
def reopen_rule(sid: str, rid: str):
    """확인 질문의 답을 취소하고 다시 선택할 수 있게 한다."""
    def run():
        session = workflow.load(sid)
        workflow.reopen(session, rid)
        return session.public()
    return guard(run)


@app.post("/api/sessions/{sid}/rules/{rid}/edit")
def edit_rule(sid: str, rid: str, request: EditInput):
    def run():
        session = workflow.load(sid)
        workflow.edit(session, rid, request.patch, request.note or "사용자 직접 수정")
        return session.public()
    return guard(run)


@app.post("/api/sessions/{sid}/rules/{rid}/approve")
def approve_rule(sid: str, rid: str, approved: bool = True):
    def run():
        session = workflow.load(sid)
        workflow.approve(session, rid, approved)
        return session.public()
    return guard(run)


@app.post("/api/sessions/{sid}/approve-ready")
def approve_ready(sid: str):
    def run():
        session = workflow.load(sid)
        workflow.approve_ready(session)
        return session.public()
    return guard(run)


@app.post("/api/sessions/{sid}/preserve-column")
def preserve_column(sid: str, request: PreserveColumnInput):
    def run():
        session = workflow.load(sid)
        workflow.preserve_source_column(session, request.file, request.column, request.preserve)
        return session.public()
    return guard(run)


@app.post("/api/sessions/{sid}/chat")
def chat(sid: str, request: ChatInput):
    def run():
        session = workflow.load(sid)
        result = agent.chat(session, request.message, request.rule_id)
        return {**result, "session": session.public()}
    return guard(run)


@app.post("/api/sessions/{sid}/proposals/{pid}")
def decide_proposal(sid: str, pid: str, accept: bool = True):
    def run():
        session = workflow.load(sid)
        agent.accept_proposal(session, pid, accept)
        return session.public()
    return guard(run)


@app.post("/api/sessions/{sid}/mapping")
def start_mapping(sid: str):
    """STEP 03 진입 후 '매핑 시작': 이때 처음으로 AI(OpenAI)를 호출한다."""
    def run():
        session = workflow.load(sid)
        workflow.start_mapping(session)
        return session.public()
    return guard(run)


@app.post("/api/sessions/{sid}/run")
def run_session(sid: str):
    def run():
        session = workflow.load(sid)
        workflow.execute(session, require_approval=True)   # 적용할 규칙이 하나도 없을 때만 막는다 (승인 단계 없음)
        return session.public()
    return guard(run)


@app.post("/api/sessions/{sid}/finalize")
def finalize(sid: str):
    def run():
        session = workflow.load(sid)
        workflow.finalize(session)
        return session.public()
    return guard(run)


@app.get("/api/sessions/{sid}/download/{kind}")
def download(sid: str, kind: str, file: str | None = None):
    path, name, mime = guard(lambda: workflow.download_path(workflow.load(sid), kind, file))
    return FileResponse(path, media_type=mime, filename=name)
