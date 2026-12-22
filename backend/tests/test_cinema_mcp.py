"""P5: мост DSM → Cinema MCP, роль cinema_director и маршрутизация _meta.

Запуск в контейнере backend:
    python -m pytest tests/test_cinema_mcp.py -q
"""
from __future__ import annotations

import asyncio
import json
import os
import sys
import types
from pathlib import Path

BACKEND_DIR = Path(__file__).resolve().parent.parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

os.environ.setdefault("TELEGRAM_WEBHOOK_SECRET", "test_webhook_secret_12345")
os.environ.setdefault("WEB_AUTH_SECRET", "test_web_auth_secret_67890")

from agent import llm_manager, mcp_manager
from agent.llm_manager import CALLER_ROLE_META_KEY, CALLER_TASK_META_KEY, LLMManager
from services import artifacts as artifacts_service
from services import identity
from services.role_permissions import load_role_yaml
from mcp_servers import cinema_mcp


CINEMA_TOOLS = (
    "cinema_list_templates",
    "cinema_create_scene",
    "cinema_get_scene",
    "cinema_revise_scene",
    "cinema_render",
    "cinema_job_status",
    "cinema_wait_job",
    "cinema_cancel_job",
    "cinema_resume_job",
    "cinema_list_jobs",
    "cinema_list_artifacts",
    "cinema_encode",
    "cinema_qa_report",
    "cinema_publish_preview",
)


def _bridge_tool_names() -> set[str]:
    tools = asyncio.run(cinema_mcp.mcp.list_tools())
    return {t.name for t in tools}


def test_cinema_bridge_is_discovered_by_mcp_manager():
    assert "cinema-mcp" in mcp_manager.known_server_names()


def test_cinema_bridge_imports_cinema_and_registers_all_tools():
    assert cinema_mcp._IMPORT_ERROR is None, cinema_mcp._IMPORT_ERROR
    names = _bridge_tool_names()
    assert set(CINEMA_TOOLS) <= names
    assert len(names) >= len(CINEMA_TOOLS)


def test_cinema_director_role_and_config_are_consistent():
    role = load_role_yaml("cinema_director")
    assert role["name"]
    assert role["planner"] is False
    assert role["write_scope"] == "none"
    assert set(CINEMA_TOOLS) <= set(role["tools"])

    configs = json.loads(
        (BACKEND_DIR / "config" / "agent_configs.json").read_text(encoding="utf-8")
    )
    cinema_cfg = configs["cinema_director"]
    for mode in ("light", "heavy"):
        assert "cinema-mcp" in cinema_cfg[mode]["extra_mcps"]
        assert "deepseek-chat" in cinema_cfg[mode]["models"]
    assert llm_manager.ROLE_DEFAULTS.get("cinema_director") == "light"


def test_cinema_role_is_visible_in_roster_and_capabilities():
    roster_ids = {r["id"] for r in identity.agent_roster()}
    assert "cinema_director" in roster_ids
    rendered = identity.render_capabilities()
    assert "Cinema MCP" in rendered


def test_doorman_routes_cinema_job_management_to_director():
    doorman = load_role_yaml("doorman")
    prompt = doorman["system_instruction"]
    assert "cinema_director" in prompt
    assert "job_" in prompt and "prj_" in prompt
    assert "НЕ `coder`" in prompt


def test_cinema_publish_preview_gets_task_id_meta():
    meta = LLMManager._role_meta(
        object(), "cinema_publish_preview", "cinema_director", "task-123"
    )
    assert meta == {
        CALLER_ROLE_META_KEY: "cinema_director",
        CALLER_TASK_META_KEY: "task-123",
    }

    # Без прогона task_id не подставляется: инструмент сам откажет fail-closed.
    meta_without_task = LLMManager._role_meta(
        object(), "cinema_publish_preview", "cinema_director", None
    )
    assert meta_without_task == {CALLER_ROLE_META_KEY: "cinema_director"}

    # Обычные инструменты Cinema не получают служебный _meta.
    assert (
        LLMManager._role_meta(object(), "cinema_render", "cinema_director", "task-123")
        is None
    )


def test_artifacts_constants_include_cinema_preview_publisher():
    assert "cinema_publish_preview" in artifacts_service.CINEMA_ARTIFACT_TOOLS


def test_publish_preview_refuses_without_task_id():
    ctx = types.SimpleNamespace(
        request_context=types.SimpleNamespace(meta={})
    )
    result = json.loads(
        cinema_mcp.cinema_publish_preview(ctx, "job_does_not_exist")
    )
    assert result["ok"] is False
    assert result["error"]["code"] == "TASK_ID_REQUIRED"
