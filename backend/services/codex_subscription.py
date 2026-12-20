"""Personal ChatGPT subscription bridge over the official Codex app-server protocol.

Only public assistant messages and generated images cross this boundary. Credentials,
reasoning, shell output and arbitrary app-server methods are never exposed to the UI.
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import json
import os
import re
import shutil
import signal
import uuid
from collections import deque
from contextlib import asynccontextmanager
from pathlib import Path


class CodexError(RuntimeError):
    pass


#: Имена MCP-инструментов сервера `codex` — единый источник для оркестратора и MCP-сервера.
CODEX_TOOLS = ("codex_ask", "codex_status")

#: Один аккаунт подписки — не больше одной задачи Codex одновременно на процесс.
_lock = asyncio.Lock()


def is_busy() -> bool:
    """Выполняется ли сейчас задача Codex в этом процессе."""
    return _lock.locked()


def codex_home() -> Path:
    """Каталог состояния Codex CLI: DSM_CODEX_HOME → CODEX_HOME → ~/.codex."""
    raw = os.getenv("DSM_CODEX_HOME") or os.getenv("CODEX_HOME")
    return Path(raw).expanduser() if raw else Path.home() / ".codex"


def binary_path() -> str | None:
    """Путь к Codex CLI (или None, если его нет в PATH)."""
    return shutil.which(os.getenv("DSM_CODEX_BIN", "codex"))


def auth_present() -> bool:
    """Есть ли сохранённый вход в ChatGPT (auth.json) — без запуска процесса."""
    try:
        return (codex_home() / "auth.json").is_file()
    except OSError:
        return False


def available() -> tuple[bool, str]:
    """
    Статическая доступность интеграции для реестра/UI: (флаг, причина).

    Не запускает CLI (это дорого на старте): проверяет бинарник и наличие auth.json.
    Реальная авторизация всё равно подтверждается при запуске (`account/read`).
    """
    if not binary_path():
        return False, "Codex CLI не найден (нужен npm install -g @openai/codex)"
    if not auth_present():
        return False, f"Нет входа Codex — выполните codex login (ожидается {codex_home() / 'auth.json'})"
    return True, "Codex CLI и вход ChatGPT на месте"


def project_root() -> Path:
    return Path(os.getenv("PROJECT_ROOT") or Path(__file__).resolve().parents[2]).resolve()


def media_root() -> Path:
    return (Path(os.getenv("ARTIFACTS_DIR") or project_root() / "artifacts") / "codex").resolve()


def child_environment() -> dict[str, str]:
    # Do not give an embedded agent the application's API keys, bot tokens or DB credentials.
    names = ("HOME", "PATH", "USER", "LANG", "LC_ALL", "TMPDIR", "CODEX_HOME",
             "HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY", "SSL_CERT_FILE", "SSL_CERT_DIR")
    env = {name: os.environ[name] for name in names if name in os.environ}
    if os.getenv("DSM_CODEX_HOME"):
        env["CODEX_HOME"] = os.environ["DSM_CODEX_HOME"]
    return env


class CodexConnection:
    def __init__(self, process):
        self.process = process
        self.sequence = 0
        self.pending = deque()

    async def send(self, message: dict):
        self.process.stdin.write((json.dumps(message) + "\n").encode())
        await self.process.stdin.drain()

    async def read(self) -> dict:
        line = await self.process.stdout.readline()
        if not line:
            raise CodexError("Codex завершил соединение. Проверьте установку CLI и вход через ChatGPT.")
        try:
            message = json.loads(line)
        except (ValueError, UnicodeError) as error:
            raise CodexError("Некорректный ответ Codex app-server.") from error
        if "method" in message and "id" in message:
            # This first integration has no interactive approval UI. Never silently approve.
            await self.send({"id": message["id"], "error": {
                "code": -32601, "message": "Interactive requests are not supported by this client",
            }})
            raise CodexError("Codex запросил интерактивное действие. Продолжите эту задачу в приложении Codex.")
        return message

    async def rpc(self, method: str, params: dict) -> dict:
        self.sequence += 1
        request_id = self.sequence
        await self.send({"id": request_id, "method": method, "params": params})
        async with asyncio.timeout(30):
            while True:
                message = await self.read()
                if message.get("id") == request_id:
                    if "error" in message:
                        # Raw server errors can contain local configuration or credentials.
                        raise CodexError(f"Codex отклонил {method}. Проверьте версию CLI и настройки аккаунта.")
                    return message.get("result", {})
                self.pending.append(message)

    async def next_event(self):
        return self.pending.popleft() if self.pending else await self.read()


@asynccontextmanager
async def connect():
    binary = shutil.which(os.getenv("DSM_CODEX_BIN", "codex"))
    if not binary:
        raise CodexError("Codex CLI не найден в окружении backend. Установите @openai/codex и выполните codex login.")
    process = await asyncio.create_subprocess_exec(
        binary, "app-server", "-c", 'model_provider="openai"',
        "-c", 'forced_login_method="chatgpt"',
        stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL, env=child_environment(),
        cwd=str(project_root()), start_new_session=True, limit=40 * 1024 * 1024,
    )
    connection = CodexConnection(process)
    try:
        await connection.rpc("initialize", {"clientInfo": {"name": "contextus", "version": "0.1.0"}})
        await connection.send({"method": "initialized", "params": {}})
        yield connection
    finally:
        # Also stop child tools on disconnect, cancellation, timeout and startup failure.
        try:
            os.killpg(process.pid, signal.SIGTERM)
        except ProcessLookupError:
            pass
        try:
            await asyncio.wait_for(process.wait(), 3)
        except asyncio.TimeoutError:
            pass
        finally:
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            await process.wait()


async def subscription_account(connection: CodexConnection) -> dict:
    result = await connection.rpc("account/read", {"refreshToken": False})
    account = result.get("account") or {}
    if account.get("type") != "chatgpt":
        raise CodexError("Нужен вход через ChatGPT: выполните codex login в окружении backend. API-ключи здесь не используются.")
    return account


async def status() -> dict:
    try:
        async with connect() as connection:
            account = await subscription_account(connection)
            listing = await connection.rpc("model/list", {})
            return {
                "ready": True, "auth": "chatgpt", "plan": account.get("planType"),
                "models": [{"id": model["id"], "name": model.get("displayName", model["id"]),
                            "default": model.get("isDefault", False)}
                           for model in listing.get("data", []) if not model.get("hidden")],
                "detail": "Вход через ChatGPT подтверждён. Используются лимиты вашего аккаунта Codex.",
            }
    except (CodexError, OSError, asyncio.TimeoutError) as error:
        return {"ready": False, "auth": None, "models": [], "detail": public_error(error)}


def public_error(error: Exception) -> str:
    if isinstance(error, CodexError):
        return str(error)
    if isinstance(error, (TimeoutError, asyncio.TimeoutError)):
        return "Время ожидания Codex истекло. Попробуйте снова или проверьте подключение."
    if isinstance(error, PermissionError):
        return "Нет доступа к папке результатов. Настройте ARTIFACTS_DIR на доступную для записи папку backend."
    return "Не удалось запустить Codex. Проверьте окружение backend и доступ к CLI."


def _turn_error_message(turn: dict) -> str:
    """Понятная причина сбоя хода Codex без утечки сырых ошибок сервера."""
    error = turn.get("error") or {}
    info = str(error.get("codexErrorInfo") or "")
    if info == "usageLimitExceeded":
        retry = ""
        match = re.search(r"try again at ([^.\n]+)", str(error.get("message") or ""), re.IGNORECASE)
        if match:
            retry = f" Повторить можно после: {match.group(1)}."
        return (
            "Лимит подписки ChatGPT исчерпан (usageLimitExceeded). "
            "Проверьте лимиты на https://chatgpt.com/settings/usage." + retry
        )
    return "Задача Codex прервана или завершилась ошибкой. Проверьте лимиты аккаунта и повторите запрос."


def save_image(item: dict, directory: Path) -> str:
    """Accept generated image bytes, never an arbitrary filesystem path from a client."""
    result = item.get("result", "")
    if len(result) > 28 * 1024 * 1024:
        raise CodexError("Изображение превышает лимит 20 МБ.")
    try:
        data = base64.b64decode(result, validate=True) if result else b""
    except (ValueError, binascii.Error):
        data = b""
    if not data and item.get("savedPath"):
        path = Path(item["savedPath"]).resolve()
        if not path.is_relative_to(directory.resolve()) or not path.is_file():
            raise CodexError("Codex сохранил изображение вне папки результата; превью недоступно.")
        if path.stat().st_size > 20 * 1024 * 1024:
            raise CodexError("Изображение превышает лимит 20 МБ.")
        data = path.read_bytes()
    if len(data) > 20 * 1024 * 1024:
        raise CodexError("Изображение превышает лимит 20 МБ.")
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        suffix = ".png"
    elif data.startswith(b"\xff\xd8\xff"):
        suffix = ".jpg"
    elif data.startswith(b"RIFF") and data[8:12] == b"WEBP":
        suffix = ".webp"
    else:
        raise CodexError("Codex не вернул поддерживаемое изображение PNG, JPEG или WebP.")
    name = uuid.uuid4().hex + suffix
    (directory / name).write_bytes(data)
    return name


async def run(*, user_id: int, prompt: str, history: list[dict], mode: str,
              model: str | None, allow_write: bool,
              instructions: str | None = None, cwd: str | None = None):
    """
    Потоковый запуск задачи Codex (SSE-события панели /openai и MCP-инструмента).

    Одновременно в процессе выполняется не больше одной задачи: подписка личная.
    `instructions`/`cwd` позволяют вызывающему (MCP) задать свой системный текст и
    рабочую папку, не трогая текст для панели.
    """
    if _lock.locked():
        yield {"type": "error", "message": "Codex уже выполняет задачу. Дождитесь завершения или остановите её."}
        return
    async with _lock:
        async for event in _run_impl(
            user_id=user_id, prompt=prompt, history=history, mode=mode,
            model=model, allow_write=allow_write,
            instructions=instructions, cwd=cwd,
        ):
            yield event


async def _run_impl(*, user_id: int, prompt: str, history: list[dict], mode: str,
                    model: str | None, allow_write: bool,
                    instructions: str | None = None, cwd: str | None = None):
    run_id = uuid.uuid4().hex
    directory = media_root() / str(user_id) / run_id
    work_dir = Path(cwd).expanduser().resolve() if cwd else (directory if mode == "image" else project_root())
    writable = mode == "image" or (mode == "code" and allow_write)
    base_instructions = instructions if instructions is not None else (
        "You are embedded in Contextus. Answer in the user's language. "
        "Use the signed-in ChatGPT subscription only. Never use paid API keys or HTTP API fallbacks. "
        "Do not send messages, publish or deploy unless explicitly requested. "
    )
    instructions = base_instructions
    if mode == "image":
        instructions += (
            "Generate images using the built-in image generation tool. Save outputs in your working directory. "
            "If that tool is unavailable, explain the limitation; do not substitute code-drawn images. "
        )
    elif not writable:
        instructions += "This is a read-only session. Explain or propose code changes without applying them. "
    else:
        instructions += "The user enabled editing files in the project. Keep edits scoped to their request. "
    if history:
        # Bounded conversational text; no private/tool state is replayed from the browser.
        prompt = "Previous conversation (JSON):\n" + json.dumps(history, ensure_ascii=False) + "\n\nCurrent request:\n" + prompt

    try:
        if mode == "image":
            directory.mkdir(parents=True, exist_ok=True)
        async with asyncio.timeout(float(os.getenv("DSM_CODEX_TIMEOUT_SECONDS", "900"))):
            async with connect() as connection:
                await subscription_account(connection)
                params = {"cwd": str(work_dir), "ephemeral": True, "modelProvider": "openai",
                          "approvalPolicy": "never", "sandbox": "workspace-write" if writable else "read-only",
                          "developerInstructions": instructions}
                if model:
                    params["model"] = model
                thread = await connection.rpc("thread/start", params)
                thread_id = thread["thread"]["id"]
                policy = ({"type": "workspaceWrite", "writableRoots": [str(work_dir)], "networkAccess": False,
                           "excludeSlashTmp": True, "excludeTmpdirEnvVar": True}
                          if writable else {"type": "readOnly", "networkAccess": False})
                await connection.rpc("turn/start", {
                    "threadId": thread_id, "input": [{"type": "text", "text": prompt}],
                    "sandboxPolicy": policy, "approvalPolicy": "never",
                })
                yield {"type": "started"}
                while True:
                    try:
                        event = await asyncio.wait_for(connection.next_event(), 15)
                    except asyncio.TimeoutError:
                        yield {"type": "heartbeat"}
                        continue
                    method, params = event.get("method"), event.get("params", {})
                    if method == "item/completed":
                        item = params.get("item", {})
                        if item.get("type") == "agentMessage":
                            yield {"type": "message", "text": item.get("text", ""), "phase": item.get("phase")}
                        elif item.get("type") == "imageGeneration":
                            if item.get("status") in ("failed", "cancelled") or item.get("failure"):
                                yield {"type": "error", "message": "Codex не смог создать изображение. Проверьте доступность функции и лимиты аккаунта."}
                            else:
                                directory.mkdir(parents=True, exist_ok=True)
                                name = save_image(item, directory)
                                yield {"type": "image", "url": f"/api/integrations/codex/media/{run_id}/{name}",
                                       "run_id": run_id, "name": name}
                    elif method == "turn/completed":
                        turn = params.get("turn") or {}
                        if turn.get("status") != "completed":
                            raise CodexError(_turn_error_message(turn))
                        yield {"type": "done"}
                        return
    except (CodexError, OSError, asyncio.TimeoutError) as error:
        yield {"type": "error", "message": public_error(error)}


async def complete(*, prompt: str, system: str | None = None, mode: str = "chat",
                   model: str | None = None, cwd: str | None = None) -> str:
    """
    Один запрос к Codex и итоговый текст — для MCP-инструмента `codex_ask`.

    Всегда read-only по отношению к проекту: агент получает анализ/ответ, а не запись
    файлов (у кодера на запись свой песочный контур). Промежуточные `commentary`
    отбрасываются, если есть финальный ответ; иначе собираются все сообщения.
    """
    text = (prompt or "").strip()
    if not text:
        raise CodexError("Пустой запрос")
    resolved_mode = mode if mode in ("chat", "code") else "chat"

    final_texts: list[str] = []
    commentary: list[str] = []
    async for event in run(
        user_id=0, prompt=text, history=[], mode=resolved_mode, model=model,
        allow_write=False, instructions=system, cwd=cwd,
    ):
        etype = event.get("type")
        if etype == "message":
            body = (event.get("text") or "").strip()
            if not body:
                continue
            (commentary if event.get("phase") == "commentary" else final_texts).append(body)
        elif etype == "error":
            raise CodexError(event.get("message") or "Codex завершился с ошибкой")

    answer = "\n\n".join(final_texts or commentary).strip()
    if not answer:
        raise CodexError("Codex завершил задачу без текстового ответа")
    return answer
