"""Dispatch actual Telegram updates through the admin and FSM filters, with transport faked."""
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch

from aiogram import Bot, Dispatcher
from aiogram.types import Update

from app import config
from app.bot import setup


class MigrationUITests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.data = Path(temp.name)
        for key, value in (("DATA_DIR", self.data), ("ADMIN_IDS", {101, 202})):
            p = patch.object(config, key, value)
            p.start()
            self.addCleanup(p.stop)
        self.bot = Bot(token="123456:synthetic")
        self.addAsyncCleanup(self.bot.session.close)
        self.out = AsyncMock(return_value=True)
        p = patch.object(self.bot.session, "make_request", self.out)
        p.start()
        self.addCleanup(p.stop)
        self.dp = Dispatcher()
        self.dp.include_router(setup(Mock()))
        self.sequence = 0

    async def event(self, user_id, value, *, message=False, chat_type="private"):
        self.sequence += 1
        user = {"id": user_id, "is_bot": False, "first_name": "Test"}
        msg = {"message_id": self.sequence, "chat": {"id": user_id, "type": chat_type},
               "date": 1700000000, "from": user, "text": value if message else "Menu"}
        update = {"update_id": self.sequence}
        if message:
            update["message"] = msg
        else:
            update["callback_query"] = {"id": str(self.sequence), "from": user,
                                        "message": msg, "data": value, "chat_instance": "test"}
        await self.dp.feed_update(self.bot, Update.model_validate(update, context={"bot": self.bot}))

    async def test_only_admin_in_private_chat_can_stage_and_code_is_not_echoed(self):
        code = "f" * 64 + "." + "s" * 43
        path = self.data / "migration.request"
        for uid, chat_type in ((303, "private"), (101, "group")):
            await self.event(uid, "migpair", chat_type=chat_type)
            await self.event(uid, "8.8.8.8 " + code, message=True, chat_type=chat_type)
            self.assertFalse(path.exists())
        await self.event(202, "migpair")
        await self.event(202, "127.0.0.1 " + code, message=True)
        self.assertFalse(path.exists())
        await self.event(202, "8.8.8.8 " + code, message=True)
        self.assertEqual(json.loads(path.read_text()),
                         {"action": "stage", "ip": "8.8.8.8", "code": code, "admin": 202})
        self.assertEqual(path.stat().st_mode & 0o077, 0)
        methods = [c.args[1] for c in self.out.await_args_list]
        self.assertIn("DeleteMessage", [m.__class__.__name__ for m in methods])
        self.assertTrue(all(code not in str(m.model_dump()) for m in methods))

    async def test_stale_and_concurrent_confirmations(self):
        sid = "session1"
        (self.data / "migration.status").write_text(json.dumps(
            {"state": "ready", "id": sid, "ip": "8.8.8.8", "preview": {"admin_ids": [101, 202]}}))
        path = self.data / "migration.request"
        await self.event(101, "migactivate:previous")
        self.assertFalse(path.exists())
        await self.event(101, "migconfirm:" + sid)
        self.assertFalse(path.exists())
        await self.event(101, "migactivate:" + sid)
        initial = path.read_bytes()
        self.assertEqual(json.loads(initial), {"action": "activate", "id": sid, "admin": 101})
        await self.event(202, "migabort:" + sid)
        self.assertEqual(path.read_bytes(), initial)
