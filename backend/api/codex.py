"""Admin-only access to the backend owner's local Codex subscription.

Каждый запуск панели `/openai` — это полноценная задача системы (`agent_tasks`,
`task_type="codex"`): ответ сохраняется артефактом, пишется `ExecutionTrace` и
`run_journal` — «что он сделал» не теряется и видно в аналитике/артефактах.
"""

import asyncio
import json
import logging
import mimetypes
import re
import time
import uuid
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import FileResponse, StreamingResponse
from pydantic import BaseModel, Field, model_validator

from auth import require_admin
from database import SessionLocal
from models import AgentTask, ExecutionTrace
from services import artifacts as artifacts_service
from services import codex_subscription as codex

logger = logging.getLogger("contextus.codex_api")

router = APIRouter(prefix="/integrations/codex", dependencies=[Depends(require_admin)])
_running = False

_STATUS_MAP = {"success": "completed", "failed": "failed", "cancelled": "cancelled"}


def _create_task(*, user_id: int, prompt: str) -> str | None:
    """Создаёт задачу-владельца для артефактов/журнала. Без БД панель всё равно работает."""
    task_id = str(uuid.uuid4())
    db = SessionLocal()
    try:
        first_line = (prompt or "").strip().splitlines()[0] if (prompt or "").strip() else "Codex"
        db.add(AgentTask(
            id=task_id,
            owner_id=str(user_id),
            task_type="codex",
            title=("Codex: " + first_line)[:255],
            query=prompt,
            status="running",
        ))
        db.commit()
        return task_id
    except Exception as e:  # noqa: BLE001 — журналирование запуска не должно ломать сам чат
        logger.error(f"codex: не удалось создать задачу: {e}")
        return None
    finally:
        db.close()


def _finalize_run(
    task_id: str,
    *,
    user_id: int,
    prompt: str,
    mode: str,
    model: str | None,
    final_texts: list[str],
    images: list[dict],
    errors: list[str],
    outcome: str,
    duration_ms: int,
) -> None:
    """Сохраняет итог запуска панели: статус задачи, артефакты, трейс и журнал."""
    db = SessionLocal()
    try:
        task = db.query(AgentTask).filter(AgentTask.id == task_id).first()
        if task is None:
            return
        task.status = _STATUS_MAP.get(outcome, "failed")
        db.commit()

        text = "\n\n".join(t for t in final_texts if t.strip()).strip()
        if text:
            artifacts_service.publish(
                db,
                task_id=task_id,
                kind="report",
                title=f"Codex: {prompt.strip().splitlines()[0][:80]}",
                content=text,
                origin="agent:codex",
                meta={"mode": mode, "model": model or "default"},
            )

        saved_images = 0
        root = (codex.media_root() / str(user_id)).resolve()
        for image in images:
            run_id, name = str(image.get("run_id") or ""), str(image.get("name") or "")
            if not re.fullmatch(r"[a-f0-9]{32}", run_id) or not re.fullmatch(r"[a-f0-9]{32}\.(png|jpg|webp)", name):
                continue
            path = (root / run_id / name).resolve()
            if not path.is_relative_to(root) or not path.is_file():
                continue
            try:
                data = path.read_bytes()
                artifacts_service.save_file(
                    db,
                    task_id=task_id,
                    filename=name,
                    data=data,
                    kind="image",
                    title="Codex: изображение",
                    mime=mimetypes.guess_type(name)[0] or "image/png",
                    origin="agent:codex",
                    meta={"mode": "image", "model": model or "default"},
                )
                saved_images += 1
            except Exception as e:  # noqa: BLE001 — картинка не должна ронять фиксацию запуска
                logger.warning(f"codex: не удалось сохранить изображение {name}: {e}")

        trace_status = outcome if outcome in ("success", "failed", "cancelled") else "failed"
        db.add(ExecutionTrace(
            id=str(uuid.uuid4()),
            task_id=task_id,
            session_id=task_id,
            task_type_classified="codex",
            task_type_final="codex",
            model_used=model or "codex-default",
            model_selected=model or "codex-default",
            planner_enabled=False,
            tools_available=0,
            tools_called=0,
            tools_called_names="[]",
            stage_durations=json.dumps({"executor": duration_ms}),
            final_status=trace_status,
            duration_ms=duration_ms,
            actions_log="[]",
            errors=("\n".join(errors) if errors else None),
        ))
        db.commit()

        achievements: list[str] = []
        if text:
            achievements.append(f"Ответ Codex ({len(text)} символов)")
        if saved_images:
            achievements.append(f"Изображений: {saved_images}")
        if errors:
            achievements.append(f"Ошибок: {len(errors)}")

        summary = (
            text[:400]
            if text
            else ("; ".join(errors)[:400] if errors else f"Codex ({mode}) завершил без текстового ответа")
        )
        artifacts_service.finalize_journal(
            db,
            task_id,
            status=trace_status,
            summary=summary,
            achievements=achievements or None,
            errors=errors or None,
            tags="codex",
        )
    except Exception as e:  # noqa: BLE001 — фиксация не должна ронять ответ панели
        logger.error(f"codex: не удалось сохранить итог задачи {task_id}: {e}")
    finally:
        db.close()


class HistoryMessage(BaseModel):
    role: Literal["user", "assistant"]
    content: str = Field(max_length=16000)


class RunRequest(BaseModel):
    prompt: str = Field(min_length=1, max_length=16000)
    history: list[HistoryMessage] = Field(default_factory=list, max_length=24)
    mode: Literal["chat", "code", "image"] = "chat"
    model: str | None = Field(default=None, max_length=120, pattern=r"^[a-zA-Z0-9_.:-]+$")
    allow_write: bool = False

    @model_validator(mode="after")
    def validate_request(self):
        if not self.prompt.strip():
            raise ValueError("Введите запрос")
        if sum(len(message.content) for message in self.history) > 64000:
            raise ValueError("История слишком длинная; начните новый диалог")
        if self.allow_write and self.mode != "code":
            raise ValueError("Правки проекта доступны только в режиме кода")
        return self


@router.get("/status")
async def status():
    return await codex.status()


@router.post("/run")
async def run(body: RunRequest, user=Depends(require_admin)):
    global _running
    # A personal account runs one task at a time in this API process.
    if _running:
        raise HTTPException(409, "Codex уже выполняет задачу. Дождитесь завершения или остановите её.")
    _running = True
    task_id = _create_task(user_id=user.id, prompt=body.prompt)

    async def events():
        global _running
        started = time.perf_counter()
        final_texts: list[str] = []
        images: list[dict] = []
        errors: list[str] = []
        outcome = "cancelled"
        try:
            async for event in codex.run(user_id=user.id, **body.model_dump()):
                etype = event.get("type")
                if etype == "message":
                    text = (event.get("text") or "").strip()
                    if text and event.get("phase") != "commentary":
                        final_texts.append(text)
                elif etype == "image":
                    images.append({"run_id": event.get("run_id"), "name": event.get("name")})
                elif etype == "error":
                    errors.append(str(event.get("message") or "Ошибка Codex"))
                    outcome = "failed"
                elif etype == "done":
                    outcome = "success"
                yield "data: " + json.dumps(event, ensure_ascii=False) + "\n\n"
        except asyncio.CancelledError:
            outcome = "cancelled"
            raise
        except Exception:
            errors.append("Соединение с Codex завершилось с ошибкой.")
            outcome = "failed"
            yield 'data: {"type":"error","message":"Соединение с Codex завершилось с ошибкой."}\n\n'
        finally:
            _running = False
            if task_id:
                _finalize_run(
                    task_id,
                    user_id=user.id,
                    prompt=body.prompt,
                    mode=body.mode,
                    model=body.model,
                    final_texts=final_texts,
                    images=images,
                    errors=errors,
                    outcome=outcome,
                    duration_ms=int((time.perf_counter() - started) * 1000),
                )

    return StreamingResponse(events(), media_type="text/event-stream", headers={
        "Cache-Control": "no-cache, no-transform", "X-Accel-Buffering": "no",
    })


@router.get("/runs")
async def runs(user=Depends(require_admin), limit: int = 20):
    """История запусков панели: что спрашивали, что сохранилось (артефакты/журнал)."""
    db = SessionLocal()
    try:
        tasks = (
            db.query(AgentTask)
            .filter(AgentTask.task_type == "codex", AgentTask.owner_id == str(user.id))
            .order_by(AgentTask.created_at.desc())
            .limit(max(1, min(int(limit), 50)))
            .all()
        )
        result = []
        for task in tasks:
            card = artifacts_service.list_for_task(db, task.id) or {}
            journal = card.get("journal") or {}
            result.append({
                "task_id": task.id,
                "query": (task.query or "")[:200],
                "status": task.status,
                "created_at": task.created_at.isoformat() if task.created_at else None,
                "summary": journal.get("summary"),
                "journal_status": journal.get("status"),
                "artifacts": [
                    {
                        "id": a["id"],
                        "kind": a["kind"],
                        "title": a["title"],
                        "content_url": a["content_url"],
                        "url": a.get("url"),
                    }
                    for a in card.get("artifacts", [])
                ],
            })
        return {"runs": result}
    finally:
        db.close()


@router.get("/media/{run_id}/{name}")
async def media(run_id: str, name: str, user=Depends(require_admin)):
    if not re.fullmatch(r"[a-f0-9]{32}", run_id) or not re.fullmatch(r"[a-f0-9]{32}\.(png|jpg|webp)", name):
        raise HTTPException(404, "Изображение не найдено")
    root = (codex.media_root() / str(user.id)).resolve()
    path = (root / run_id / name).resolve()
    if not path.is_relative_to(root) or not path.is_file():
        raise HTTPException(404, "Изображение не найдено")
    return FileResponse(path, headers={"Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff"})
