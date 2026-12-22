"""cinema_storyboard.py — P6.3 MCP-инструменты творческой раскадровки DSM.

Строгий контракт `cinema/storyboard/v1`, версии, согласования, capabilities,
публикация плана и управляемый рендер через существующую очередь Cinema.
Final — только после отдельного явного разрешения пользователя.
"""

from __future__ import annotations

import json
import logging
import sys
from pathlib import Path
from typing import Any

_BACKEND_DIR = Path(__file__).resolve().parent.parent
if str(_BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(_BACKEND_DIR))

from mcp.server.fastmcp import Context, FastMCP

from services import storyboard as sb
from services.mcp_meta import caller_role, caller_task_id

logger = logging.getLogger("contextus.cinema_storyboard")

mcp = FastMCP(
    "cinema-storyboard",
    instructions=(
        "Творческая раскадровка Cinema (P6.3): capabilities, бриф, строгий контракт "
        "cinema/storyboard/v1, версии, согласование, публикация плана, control/draft/preview "
        "через очередь Cinema и отдельное явное final-разрешение пользователя."
    ),
)


def _json(data: Any) -> str:
    return json.dumps(data, ensure_ascii=False, default=str)


def _err(message: str, code: str = "STORYBOARD_ERROR", details: Any = None) -> str:
    return _json({"ok": False, "error": {"code": code, "message": message, "details": details}})


def _guard_coordinator(ctx: Context, *, write: bool = False) -> str | None:
    role = caller_role(ctx)
    if write and role != sb.COORDINATOR_ROLE:
        return _err(
            f"Инструмент доступен только {sb.COORDINATOR_ROLE}, вызывающая роль: {role or '(не передана)'}",
            "ROLE_FORBIDDEN",
            {"caller_role": role or None, "required_role": sb.COORDINATOR_ROLE},
        )
    return None


def _run(fn, *args, **kwargs) -> str:
    try:
        return _json(fn(*args, **kwargs))
    except sb.StoryboardError as exc:
        return _json(exc.as_dict())
    except Exception as exc:  # noqa: BLE001 — инструмент должен вернуть структурированную ошибку
        logger.exception("cinema_storyboard tool failed")
        return _err(f"{type(exc).__name__}: {exc}", "STORYBOARD_INTERNAL")


@mcp.tool()
def cinema_storyboard_capabilities() -> str:
    """Машинно-читаемые возможности/границы P6.3: контракт, камера, свет, звук, рендер и final-гейт."""
    return _json(sb.capabilities())


@mcp.tool()
def cinema_storyboard_start(ctx: Context, brief: str, request_id: str | None = None) -> str:
    """Создать проект раскадровки (статус planning). request_id делает повтор идемпотентным."""
    err = _guard_coordinator(ctx, write=True)
    if err:
        return err
    role = caller_role(ctx)
    if role and role != sb.COORDINATOR_ROLE:
        return _err("Только творческий режиссёр может создать проект", "ROLE_FORBIDDEN")
    return _run(
        sb.start_project,
        brief,
        task_id=caller_task_id(ctx) or None,
        request_id=request_id,
    )


@mcp.tool()
def cinema_storyboard_get(
    ctx: Context,
    project_id: str,
    revision: int | None = None,
) -> str:
    """Прочитать проект/версию, историю, согласование, вклад команды и доступные действия."""
    return _run(sb.get_project, project_id, revision=revision)


@mcp.tool()
def cinema_storyboard_save_revision(
    ctx: Context,
    project_id: str,
    logline: str,
    visual_intent: str,
    shots: list[dict[str, Any]],
    audio: dict[str, Any],
    unresolved_constraints: list[dict[str, Any]] | None = None,
    brief: str | None = None,
) -> str:
    """Проверить и сохранить первую revision по строгому контракту (после вклада 4 специалистов)."""
    err = _guard_coordinator(ctx, write=True)
    if err:
        return err
    return _run(
        sb.save_revision,
        project_id,
        task_id=caller_task_id(ctx) or None,
        logline=logline,
        visual_intent=visual_intent,
        shots=shots,
        audio=audio,
        unresolved_constraints=unresolved_constraints or [],
        brief=brief,
    )


@mcp.tool()
def cinema_storyboard_revise_shot(
    ctx: Context,
    project_id: str,
    revision: int,
    shot_id: str,
    patch: dict[str, Any],
    redistributions: dict[str, dict[str, Any]] | None = None,
    reason: str = "",
) -> str:
    """Изменить только указанный shot (и явные redistributions duration_ms), создать новую revision."""
    err = _guard_coordinator(ctx, write=True)
    if err:
        return err
    return _run(
        sb.revise_shot,
        project_id,
        revision=revision,
        shot_id=shot_id,
        patch=patch,
        task_id=caller_task_id(ctx) or None,
        redistributions=redistributions or {},
        reason=reason,
    )


@mcp.tool()
def cinema_storyboard_approve(
    ctx: Context,
    project_id: str,
    revision: int,
    storyboard_hash: str,
) -> str:
    """Согласовать ожидающую revision; сервер проверяет реальное одобрение пользователя в тексте задачи."""
    err = _guard_coordinator(ctx, write=True)
    if err:
        return err
    return _run(
        sb.approve_revision,
        project_id,
        revision=revision,
        storyboard_hash=storyboard_hash,
        task_id=caller_task_id(ctx) or None,
    )


@mcp.tool()
def cinema_storyboard_approve_final(
    ctx: Context,
    project_id: str,
    revision: int,
    storyboard_hash: str,
    draft_job_id: str | None = None,
) -> str:
    """P6.3: отдельное явное разрешение пользователя на final конкретной revision/hash.

    Требует успешный показанный draft/preview и реальное сообщение пользователя вида
    «Разрешаю финальный рендер версии N [проекта sbp_...]»; не заменяет обычное согласование.
    """
    err = _guard_coordinator(ctx, write=True)
    if err:
        return err
    return _run(
        sb.approve_final_revision,
        project_id,
        revision=revision,
        storyboard_hash=storyboard_hash,
        draft_job_id=draft_job_id,
        task_id=caller_task_id(ctx) or None,
    )


@mcp.tool()
def cinema_storyboard_cancel(ctx: Context, project_id: str, reason: str = "") -> str:
    """Отменить проект раскадровки по явному намерению пользователя; запоздавшие вклады не запустят рендер."""
    err = _guard_coordinator(ctx, write=True)
    if err:
        return err
    return _run(
        sb.cancel_project,
        project_id,
        reason=reason,
        task_id=caller_task_id(ctx) or None,
    )


@mcp.tool()
def cinema_storyboard_publish_plan(
    ctx: Context,
    project_id: str,
    revision: int | None = None,
) -> str:
    """Опубликовать план (markdown + JSON) в артефакты текущей задачи DSM."""
    err = _guard_coordinator(ctx, write=True)
    if err:
        return err
    return _run(
        sb.publish_plan,
        project_id,
        revision=revision,
        task_id=caller_task_id(ctx) or None,
    )


@mcp.tool()
def cinema_storyboard_enqueue_render(
    ctx: Context,
    project_id: str,
    revision: int,
    storyboard_hash: str,
    profile: str = "draft",
) -> str:
    """P6.3: поставить согласованную revision в очередь Cinema (control/draft/preview/final).

    control — не более 9 контрольных кадров без MP4; draft/preview — полный ролик;
    final — только при действующем отдельном явном разрешении пользователя этой revision/hash.
    """
    err = _guard_coordinator(ctx, write=True)
    if err:
        return err
    return _run(
        sb.enqueue_render,
        project_id,
        revision=revision,
        storyboard_hash=storyboard_hash,
        profile=profile,
        task_id=caller_task_id(ctx) or None,
    )


@mcp.tool()
def cinema_storyboard_publish_preview(
    ctx: Context,
    project_id: str,
    revision: int,
    job_id: str | None = None,
    frames: str = "",
    include_video: bool = False,
) -> str:
    """Опубликовать до 9 уменьшенных контрольных кадров (и при include_video видео/лист) задания storyboard в артефакты DSM."""
    err = _guard_coordinator(ctx, write=True)
    if err:
        return err
    selected: list[int] = []
    for part in str(frames or "").replace(";", ",").split(","):
        part = part.strip()
        if part.isdigit():
            selected.append(int(part))
    return _run(
        sb.publish_preview,
        project_id,
        revision=revision,
        job_id=job_id,
        frames=selected or None,
        include_video=include_video,
        task_id=caller_task_id(ctx) or None,
    )


if __name__ == "__main__":
    mcp.run()
