"""Offline protocol and route checks; no inference, credentials or production DB needed.

Standalone: PYTHONPATH=backend DATABASE_URL=sqlite:// backend/venv/bin/python -m
unittest discover -s backend/tests -p test_codex_subscription.py -v
"""

import asyncio
import base64
import json
import tempfile
import unittest
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from fastapi import FastAPI
from fastapi.testclient import TestClient

from api import codex as routes
from auth import require_admin
from database import get_db
from services import codex_subscription as service


class ProtocolTests(unittest.IsolatedAsyncioTestCase):
    async def test_notifications_before_rpc_response_are_preserved(self):
        reader = asyncio.StreamReader()
        notification = {"method": "turn/completed", "params": {"turn": {"status": "completed"}}}
        for item in (notification, {"id": 1, "result": {"ok": True}}):
            reader.feed_data((json.dumps(item) + "\n").encode())
        connection = service.CodexConnection(SimpleNamespace(
            stdout=reader, stdin=SimpleNamespace(write=Mock(), drain=AsyncMock())))
        self.assertEqual(await connection.rpc("turn/start", {}), {"ok": True})
        self.assertEqual(await connection.next_event(), notification)

    async def test_interactive_requests_are_not_auto_approved(self):
        reader = asyncio.StreamReader()
        reader.feed_data(b'{"id":72,"method":"item/commandExecution/requestApproval","params":{}}\n')
        writer = Mock()
        connection = service.CodexConnection(SimpleNamespace(
            stdout=reader, stdin=SimpleNamespace(write=writer, drain=AsyncMock())))
        with self.assertRaises(service.CodexError):
            await connection.read()
        response = json.loads(writer.call_args.args[0])
        self.assertIn("error", response)
        self.assertNotIn("result", response)

    async def test_non_subscription_accounts_are_rejected(self):
        for account in (None, {"type": "apiKey"}, {"type": "amazonBedrock"}):
            connection = SimpleNamespace(rpc=AsyncMock(return_value={"account": account}))
            with self.assertRaises(service.CodexError):
                await service.subscription_account(connection)

    async def run_fake(self, notifications, **overrides):
        async def rpc(method, params):
            return {"account/read": {"account": {"type": "chatgpt"}},
                    "thread/start": {"thread": {"id": "test-thread"}}, "turn/start": {}}[method]
        connection = SimpleNamespace(rpc=AsyncMock(side_effect=rpc), next_event=AsyncMock(side_effect=notifications))

        @asynccontextmanager
        async def fake_connect():
            yield connection

        options = dict(user_id=7, prompt="test", history=[], mode="chat", model=None, allow_write=False)
        options.update(overrides)
        with tempfile.TemporaryDirectory() as tmp, patch.object(service, "connect", fake_connect), \
             patch.object(service, "media_root", return_value=Path(tmp)), \
             patch.object(service, "project_root", return_value=Path(tmp)):
            events = [event async for event in service.run(**options)]
        return events, connection.rpc.call_args_list

    async def test_only_public_messages_are_forwarded(self):
        events, calls = await self.run_fake([
            {"method": "item/completed", "params": {"item": {"type": "reasoning", "content": "PRIVATE"}}},
            {"method": "item/completed", "params": {"item": {"type": "commandExecution", "aggregatedOutput": "SECRET"}}},
            {"method": "item/completed", "params": {"item": {"type": "agentMessage", "text": "hello", "phase": "final_answer"}}},
            {"method": "turn/completed", "params": {"turn": {"status": "completed"}}},
        ])
        self.assertEqual([event["type"] for event in events], ["started", "message", "done"])
        self.assertNotIn("PRIVATE", json.dumps(events))
        self.assertNotIn("SECRET", json.dumps(events))
        turn = next(call.args[1] for call in calls if call.args[0] == "turn/start")
        self.assertEqual(turn["sandboxPolicy"]["type"], "readOnly")

    async def test_editing_requires_explicit_code_mode(self):
        events, calls = await self.run_fake([
            {"method": "turn/completed", "params": {"turn": {"status": "completed"}}},
        ], mode="code", allow_write=True)
        turn = next(call.args[1] for call in calls if call.args[0] == "turn/start")
        self.assertEqual(turn["sandboxPolicy"]["type"], "workspaceWrite")
        self.assertEqual(len(turn["sandboxPolicy"]["writableRoots"]), 1)
        self.assertFalse(turn["sandboxPolicy"]["networkAccess"])
        self.assertEqual(events[-1]["type"], "done")

    async def test_usage_limit_is_reported_clearly(self):
        events, _ = await self.run_fake([
            {"method": "turn/completed", "params": {"turn": {
                "status": "failed",
                "error": {"codexErrorInfo": "usageLimitExceeded",
                          "message": "You've hit your usage limit. Try again at 5:00 PM."},
            }}},
        ])
        self.assertEqual(events[-1]["type"], "error")
        self.assertIn("Лимит подписки", events[-1]["message"])
        self.assertIn("5:00 PM", events[-1]["message"])

    async def test_failed_turn_is_not_reported_as_done(self):
        events, _ = await self.run_fake([
            {"method": "turn/completed", "params": {"turn": {"status": "failed", "error": {"message": "SECRET"}}}},
        ])
        self.assertEqual(events[-1]["type"], "error")
        self.assertNotIn("SECRET", json.dumps(events))

    async def test_cancellation_closes_app_server(self):
        process = SimpleNamespace(pid=12345, wait=AsyncMock(), stdout=Mock(), stdin=Mock())
        with patch.object(service.shutil, "which", return_value="/usr/bin/codex"), \
             patch.object(service.asyncio, "create_subprocess_exec", AsyncMock(return_value=process)), \
             patch.object(service.CodexConnection, "rpc", AsyncMock(return_value={})), \
             patch.object(service.CodexConnection, "send", AsyncMock()), \
             patch.object(service.os, "killpg") as kill:
            with self.assertRaises(asyncio.CancelledError):
                async with service.connect():
                    raise asyncio.CancelledError()
            self.assertEqual(kill.call_count, 2)
            process.wait.assert_awaited()


class MediaTests(unittest.TestCase):
    def test_only_backend_owned_images_can_be_read(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            data = b"\x89PNG\r\n\x1a\nimage-content"
            name = service.save_image({"result": base64.b64encode(data).decode()}, root)
            self.assertEqual((root / name).read_bytes(), data)
            with self.assertRaises(service.CodexError):
                service.save_image({"result": "", "savedPath": "/etc/passwd"}, root)
            with self.assertRaises(service.CodexError):
                service.save_image({"result": base64.b64encode(b"<svg/>").decode()}, root)

    def test_child_does_not_inherit_app_secrets(self):
        with patch.dict(service.os.environ, {"OPENAI_API_KEY": "secret", "CODEX_API_KEY": "secret",
                                            "TELEGRAM_BOT_TOKEN": "secret", "DATABASE_URL": "secret"}):
            env = service.child_environment()
        for name in ("OPENAI_API_KEY", "CODEX_API_KEY", "TELEGRAM_BOT_TOKEN", "DATABASE_URL"):
            self.assertNotIn(name, env)


class RouteTests(unittest.TestCase):
    def setUp(self):
        self.app = FastAPI()
        self.app.include_router(routes.router)
        self.app.dependency_overrides[get_db] = lambda: None
        self.app.dependency_overrides[require_admin] = lambda: SimpleNamespace(id=7)
        self.client = TestClient(self.app)
        routes._running = False

    def test_every_endpoint_requires_admin(self):
        del self.app.dependency_overrides[require_admin]
        for user, code in ((None, 401), (SimpleNamespace(id=7, role="user"), 403)):
            with patch("auth.get_current_user", return_value=user), patch("auth.audit.log_action"):
                self.assertEqual(self.client.get("/integrations/codex/status").status_code, code)
                self.assertEqual(self.client.post("/integrations/codex/run", json={"prompt": "test"}).status_code, code)
                self.assertEqual(self.client.get("/integrations/codex/media/a/b").status_code, code)

    def test_invalid_requests_do_not_start_generation(self):
        with patch.object(service, "run") as run:
            for data in ({"prompt": " "}, {"prompt": "test", "mode": "video"},
                         {"prompt": "test", "allow_write": True},
                         {"prompt": "test", "model": "invalid/model"},
                         {"prompt": "x" * 16001}):
                self.assertEqual(self.client.post("/integrations/codex/run", json=data).status_code, 422)
            run.assert_not_called()

    def test_stream_releases_busy_state(self):
        async def run(**kwargs):
            yield {"type": "message", "text": "hello"}
            yield {"type": "done"}
        with patch.object(service, "run", run):
            response = self.client.post("/integrations/codex/run", json={"prompt": "hello"})
        self.assertEqual(response.status_code, 200)
        self.assertIn('"type": "done"', response.text)
        self.assertFalse(routes._running)
        routes._running = True
        self.assertEqual(self.client.post("/integrations/codex/run", json={"prompt": "hello"}).status_code, 409)
        routes._running = False

    def test_media_is_scoped_to_current_admin_and_rejects_symlinks(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(service, "media_root", return_value=Path(tmp)):
            run_id, name = "a" * 32, "b" * 32 + ".png"
            directory = Path(tmp) / "8" / run_id
            directory.mkdir(parents=True)
            (directory / name).write_bytes(b"\x89PNG\r\n\x1a\n")
            url = f"/integrations/codex/media/{run_id}/{name}"
            self.assertEqual(self.client.get(url).status_code, 404)
            owned = Path(tmp) / "7"
            owned.mkdir()
            (owned / run_id).symlink_to(directory, target_is_directory=True)
            self.assertEqual(self.client.get(url).status_code, 404)


class HelperTests(unittest.IsolatedAsyncioTestCase):
    async def test_available_checks_binary_and_auth_file(self):
        with tempfile.TemporaryDirectory() as tmp, patch.dict(
            service.os.environ, {"DSM_CODEX_HOME": tmp}, clear=False
        ):
            with patch.object(service.shutil, "which", return_value=None):
                ok, _reason = service.available()
                self.assertFalse(ok)
            with patch.object(service.shutil, "which", return_value="/usr/bin/codex"):
                ok, _reason = service.available()
                self.assertFalse(ok)  # бинарник есть, входа ещё нет
                (Path(tmp) / "auth.json").write_text("{}")
                ok, _reason = service.available()
                self.assertTrue(ok)
                self.assertTrue(service.auth_present())

    async def test_complete_returns_only_final_answer(self):
        async def fake_run(**kwargs):
            yield {"type": "started"}
            yield {"type": "message", "text": "черновик", "phase": "commentary"}
            yield {"type": "message", "text": "итоговый ответ", "phase": "final_answer"}
            yield {"type": "done"}

        with patch.object(service, "run", fake_run):
            self.assertEqual(await service.complete(prompt="вопрос"), "итоговый ответ")

    async def test_complete_raises_on_error_event(self):
        async def fake_run(**kwargs):
            yield {"type": "error", "message": "нет входа"}

        with patch.object(service, "run", fake_run):
            with self.assertRaises(service.CodexError):
                await service.complete(prompt="вопрос")

    async def test_run_is_single_flight(self):
        async with service._lock:
            self.assertTrue(service.is_busy())
            events = [event async for event in service.run(
                user_id=1, prompt="x", history=[], mode="chat", model=None, allow_write=False
            )]
            self.assertTrue(service.is_busy())  # чужой запуск не должен освобождать лок
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["type"], "error")
        self.assertFalse(service.is_busy())


if __name__ == "__main__":
    unittest.main()
