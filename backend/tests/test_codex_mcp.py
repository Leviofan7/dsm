"""MCP-сервер `codex` и сохранение результатов панели /openai.

Проверяем: инструмент codex_ask возвращает ответ, складывает его артефактом в задачу
(через `_meta`), не падает при ошибке Codex; оркестратор передаёт id прогона codex-тулам;
сервер зарегистрирован с проверкой бинарника и входа; запуск панели сохраняется как
задача с артефактом, трейсом и журналом.
"""

import json
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

backend_dir = Path(__file__).parent.parent
sys.path.insert(0, str(backend_dir))

from database import Base
import models
from agent import mcp_manager
from agent.llm_manager import LLMManager
from api import codex as codex_routes
from mcp_servers import codex as codex_mcp
from services import codex_subscription as codex_service
from services.mcp_meta import CALLER_TASK_META_KEY
from services.role_permissions import CALLER_ROLE_META_KEY

engine = create_engine(
    "sqlite:///:memory:", connect_args={"check_same_thread": False}, poolclass=StaticPool
)
TestingSessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine, expire_on_commit=False)


class _Ctx:
    """Минимальный MCP-контекст: инструментам нужен только `request_context.meta`."""

    def __init__(self, meta: dict | None = None):
        self.request_context = SimpleNamespace(meta=meta or {})


def _ctx(task_id: str | None = None, role: str = "code_architect") -> _Ctx:
    meta = {CALLER_ROLE_META_KEY: role}
    if task_id:
        meta[CALLER_TASK_META_KEY] = task_id
    return _Ctx(meta)


@pytest.fixture
def env(tmp_path, monkeypatch):
    Base.metadata.create_all(bind=engine)
    monkeypatch.setattr(codex_mcp, "SessionLocal", TestingSessionLocal)
    monkeypatch.setattr(codex_routes, "SessionLocal", TestingSessionLocal)
    monkeypatch.setenv("ARTIFACTS_DIR", str(tmp_path / "artifacts"))
    project = tmp_path / "project"
    project.mkdir()
    monkeypatch.setenv("PROJECT_ROOT", str(project))

    db = TestingSessionLocal()
    task = models.AgentTask(owner_id="7", status="running", query="вопрос")
    db.add(task)
    db.commit()
    db.refresh(task)
    task_id = task.id
    db.close()

    yield SimpleNamespace(task_id=task_id, tmp=tmp_path)

    Base.metadata.drop_all(bind=engine)


@pytest.mark.asyncio
async def test_codex_ask_saves_answer_as_artifact(env):
    with patch.object(codex_service, "complete", AsyncMock(return_value="архитектура разобрана")):
        out = json.loads(await codex_mcp.codex_ask(_ctx(env.task_id), "разбери цикл"))

    assert out["answer"] == "архитектура разобрана"
    assert out["saved_artifact_id"]
    db = TestingSessionLocal()
    try:
        arts = db.query(models.Artifact).filter(models.Artifact.task_id == env.task_id).all()
        assert len(arts) == 1
        assert arts[0].kind == "report"
        assert arts[0].content == "архитектура разобрана"
        assert arts[0].origin == "agent:code_architect"
    finally:
        db.close()


@pytest.mark.asyncio
async def test_codex_ask_without_task_does_not_publish(env):
    with patch.object(codex_service, "complete", AsyncMock(return_value="ответ")):
        out = json.loads(await codex_mcp.codex_ask(_ctx(), "вопрос"))

    assert out["answer"] == "ответ"
    assert out["saved_artifact_id"] is None
    db = TestingSessionLocal()
    try:
        assert db.query(models.Artifact).filter(models.Artifact.task_id == env.task_id).count() == 0
    finally:
        db.close()


@pytest.mark.asyncio
async def test_codex_ask_reports_error_instead_of_raising(env):
    with patch.object(
        codex_service, "complete", AsyncMock(side_effect=codex_service.CodexError("нет входа"))
    ):
        out = json.loads(await codex_mcp.codex_ask(_ctx(env.task_id), "вопрос"))

    assert "нет входа" in out["error"]


def test_role_meta_passes_task_id_to_codex_tools():
    assert LLMManager._role_meta(None, "codex_ask", "code_architect", "task-1") == {
        CALLER_ROLE_META_KEY: "code_architect",
        CALLER_TASK_META_KEY: "task-1",
    }
    assert LLMManager._role_meta(None, "codex_status", "coder", None) == {CALLER_ROLE_META_KEY: "coder"}


def test_codex_server_meta_and_availability():
    meta = mcp_manager.server_meta("codex")
    assert meta["engine_type"] == "cli_engine"
    assert meta["requires_bin"] == "codex"
    assert meta["requires_auth"] == "codex"

    with patch.object(mcp_manager.shutil, "which", return_value="/usr/bin/codex"), \
         patch.object(codex_service, "auth_present", return_value=True):
        assert mcp_manager.is_server_available("codex") is True
    with patch.object(mcp_manager.shutil, "which", return_value="/usr/bin/codex"), \
         patch.object(codex_service, "auth_present", return_value=False):
        assert mcp_manager.is_server_available("codex") is False


def test_panel_run_persists_task_artifacts_trace_and_journal(env):
    app = FastAPI()
    app.include_router(codex_routes.router)
    app.dependency_overrides[codex_routes.require_admin] = lambda: SimpleNamespace(id=7)
    client = TestClient(app)
    codex_routes._running = False

    async def fake_run(**kwargs):
        yield {"type": "message", "text": "ход работы", "phase": "commentary"}
        yield {"type": "message", "text": "итог запуска", "phase": "final_answer"}
        yield {"type": "done"}

    with patch.object(codex_service, "run", fake_run):
        response = client.post("/integrations/codex/run", json={"prompt": "проверь панель"})

    assert response.status_code == 200
    assert codex_routes._running is False

    db = TestingSessionLocal()
    try:
        task = (
            db.query(models.AgentTask)
            .filter(models.AgentTask.query == "проверь панель")
            .one()
        )
        assert task.task_type == "codex"
        assert task.status == "completed"

        artifact = db.query(models.Artifact).filter(models.Artifact.task_id == task.id).one()
        assert artifact.content == "итог запуска"

        trace = (
            db.query(models.ExecutionTrace)
            .filter(models.ExecutionTrace.task_id == task.id)
            .one()
        )
        assert trace.final_status == "success"

        journal = db.query(models.RunJournal).filter(models.RunJournal.task_id == task.id).one()
        assert journal.status == "success"

        listed = client.get("/integrations/codex/runs")
        assert listed.status_code == 200
        runs = listed.json()["runs"]
        assert any(run["task_id"] == task.id and run["artifacts"] for run in runs)
    finally:
        db.close()
