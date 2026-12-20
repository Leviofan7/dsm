"""codex.py — MCP-сервер `codex`: ChatGPT/Codex по подписке владельца.

Тонкий слой над `services/codex_subscription.py`: инструмент `codex_ask` запускает
Codex app-server в read-only песочнице и возвращает итоговый текст. Ответ сохраняется
артефактом прогона через служебный `_meta` (`contextus/task_id`) — «что он сделал»
не теряется и видно в панели «Артефакты».

Почему read-only: запись файлов в проекте у кодера идёт через отдельный песочный
контур с подтверждениями (`write_scope`, Gate 2.0); Codex как инструмент анализа
не должен обходить этот периметр.
"""

import json
import logging
import os
import sys
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from mcp.server.fastmcp import Context, FastMCP

from database import SessionLocal
from services import artifacts as artifacts_service
from services import codex_subscription as codex
from services.mcp_meta import caller_role, caller_task_id

logger = logging.getLogger("contextus.codex_mcp")

mcp = FastMCP(
    "codex",
    instructions="ChatGPT/Codex по подписке владельца: анализ, ответы, ревью кода (read-only).",
)

_DEFAULT_SYSTEM = (
    "You are invoked as a tool by another agent inside Contextus. "
    "Answer in the user's language, concretely and factually. "
    "You may inspect the project workspace in read-only mode, but do not modify files "
    "and never claim to have changed anything. "
)
_DEFAULT_SYSTEM_READONLY = (
    "This is a read-only session: explain or propose changes, do not apply them. "
    "Return the final answer as text — it will be saved as an artifact of the run."
)


def _err(message: str) -> str:
    return json.dumps({"error": message}, ensure_ascii=False)


def _origin(role: str) -> str:
    return f"agent:{role}" if role else "agent:codex"


@mcp.tool()
async def codex_ask(ctx: Context, prompt: str, mode: str = "chat") -> str:
    """
    Передаёт задачу ChatGPT/Codex (подписка владельца) и возвращает итоговый текст.

    prompt — полное ТЗ или вопрос (Codex не видит историю чата, только prompt);
    mode: chat — вопрос/объяснение; code — анализ кода и предложения изменений
    (файлы не изменяются — read-only песочница).

    Ответ автоматически сохраняется артефактом прогона вызывающей роли (если передан
    id прогона). Стоит лимитов подписки — в режиме «Спрашивать» требуется подтверждение.
    """
    text = (prompt or "").strip()
    if not text:
        return _err("prompt обязателен")
    resolved_mode = mode if mode in ("chat", "code") else "chat"
    role = caller_role(ctx)
    task_id = caller_task_id(ctx)

    try:
        answer = await codex.complete(
            prompt=text,
            system=_DEFAULT_SYSTEM + " " + _DEFAULT_SYSTEM_READONLY,
            mode=resolved_mode,
        )
    except codex.CodexError as e:
        logger.warning(f"⛔ codex_ask: {e}")
        return _err(str(e))
    except Exception as e:  # noqa: BLE001 — инструмент обязан вернуть причину, а не упасть
        logger.exception("codex_ask: неожиданная ошибка")
        return _err(f"не удалось выполнить запрос Codex: {e}")

    artifact_id = None
    if task_id:
        db = SessionLocal()
        try:
            row = artifacts_service.publish(
                db,
                task_id=task_id,
                kind="report",
                title=f"Codex: {text.splitlines()[0][:80]}",
                content=answer,
                origin=_origin(role),
                meta={"tool": "codex_ask", "mode": resolved_mode, "role": role or None},
            )
            artifact_id = row.id
        except Exception as e:  # noqa: BLE001 — ответ важнее сохранения карточки
            logger.error(f"codex_ask: не удалось сохранить артефакт: {e}")
        finally:
            db.close()

    return json.dumps(
        {
            "answer": answer,
            "saved_artifact_id": artifact_id,
            "hint": (
                "Ответ сохранён в артефактах прогона."
                if artifact_id
                else "id прогона не передан — ответ не сохранён."
            ),
        },
        ensure_ascii=False,
    )


@mcp.tool()
async def codex_status(ctx: Context) -> str:
    """Проверяет вход в ChatGPT/Codex и возвращает доступные модели."""
    return json.dumps(await codex.status(), ensure_ascii=False)


if __name__ == "__main__":
    mcp.run()
