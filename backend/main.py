"""FastAPI 서버: 화면(index.html)과 HTTP·JSON API를 제공한다.

흐름: 업로드(/api/sessions) → 규칙 검토(answer/edit/approve, chat) → 실행·검증(/run) → 최종 승인·다운로드
"""
from pathlib import Path

from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field

from . import agent, themes, workflow
from .ai_mapping import propose
from .knowledge import load_taxonomies
from .profiling import read_csv, profile_rows

app = FastAPI(title="SchemaBridge AI")
INDEX = Path(__file__).resolve().parents[1] / "frontend" / "index.html"


class UploadedFile(BaseModel):
    name: str
    text: str


class SessionInput(BaseModel):
    """목표 스키마는 파일로 올리거나(target_schema), 테마를 골라 불러온다(theme, 예: games/medium)."""
    files: list[UploadedFile]
    target_schema: dict | None = None
    theme: str | None = None
    references: list[UploadedFile] = Field(default_factory=list)


class GlossaryInput(BaseModel):
    text: str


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
    return FileResponse(INDEX)


@app.post("/api/analyze")
def analyze(request: AnalysisInput):
    def run():
        properties = request.target_schema.get("properties")
        if not isinstance(properties, dict) or not properties:
            raise ValueError("목표 스키마에는 비어 있지 않은 properties 객체가 필요합니다.")
        headers, rows = read_csv(request.csv_text)
        profile = profile_rows(headers, rows)
        taxonomies, _ = load_taxonomies(request.target_schema, {})
        rules, method, _ = propose(0, "source.csv", profile, rows, request.target_schema, None, taxonomies)
        mapping = [{"target": r.target, "candidates": r.candidates, "status": r.status, "reason": r.reason}
                   for r in rules]
        return {"profile": profile, "mapping": mapping, "method": method}
    return guard(run)


@app.get("/api/themes")
def list_themes():
    return {"themes": themes.list_themes()}


@app.post("/api/themes/{domain}/glossary")
def add_glossary(domain: str, request: GlossaryInput):
    return guard(lambda: {"added": themes.add_glossary(domain, request.text),
                          "knowledge": len(themes.store(domain).entries)})


@app.post("/api/sessions")
def create_session(request: SessionInput):
    if request.theme and request.target_schema:
        raise HTTPException(status_code=422, detail="테마 선택과 스키마 업로드 중 하나만 사용하세요.")
    return guard(lambda: workflow.create([f.model_dump() for f in request.files], request.target_schema,
                                         [r.model_dump() for r in request.references],
                                         theme=request.theme).public())


@app.get("/api/sessions/{sid}")
def get_session(sid: str):
    return guard(lambda: workflow.load(sid).public())


@app.get("/api/sessions/{sid}/rules/{rid}/preview")
def preview_rule(sid: str, rid: str):
    return guard(lambda: {"rows": workflow.rule_preview(workflow.load(sid), rid)})


@app.get("/api/sessions/{sid}/rules/{rid}/table")
def rule_table(sid: str, rid: str):
    def run():
        rule = workflow.load(sid).rule(rid)
        origin = rule.params.table_origin or {}
        return {"rows": [[k, v, origin.get(k)] for k, v in (rule.params.table or {}).items()]}
    return guard(run)


@app.post("/api/sessions/{sid}/rules/{rid}/answer")
def answer_rule(sid: str, rid: str, request: AnswerInput):
    def run():
        session = workflow.load(sid)
        workflow.answer(session, rid, request.option, request.text)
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


@app.post("/api/sessions/{sid}/run")
def run_session(sid: str):
    def run():
        session = workflow.load(sid)
        workflow.execute(session)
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
