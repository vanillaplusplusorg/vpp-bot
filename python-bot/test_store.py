import asyncio
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

import aiosqlite

from bot import (
    ApplicationBlockedError,
    ApplicationStore,
    ReportLimitError,
    decode_answers,
    encode_answers,
)


class ApplicationStoreTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.store = ApplicationStore(str(root / "applications.db"), str(root / "backups"), 5)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_answers_round_trip_preserves_newlines(self) -> None:
        answers = ["16", "line one\nline two", "forum"]
        self.assertEqual(decode_answers(encode_answers(answers)), answers)
        self.assertEqual(decode_answers("old\nformat"), ["old", "format"])

    def test_pending_gate_and_single_decision(self) -> None:
        async def scenario() -> None:
            await self.store.init()
            app_id = await self.store.create(1, "user", "Steve", ["16", "because"])
            with self.assertRaises(ApplicationBlockedError):
                await self.store.create(1, "user", "Alex", ["16"])

            self.assertTrue(await self.store.decide(app_id, "approved", 9, "Admin"))
            self.assertFalse(await self.store.decide(app_id, "rejected", 8, "Other", "no"))
            saved = await self.store.get_by_id(app_id)
            assert saved is not None
            self.assertEqual(saved.status, "approved")

            await self.store.reopen_pending(app_id, 9)
            self.assertEqual(await self.store.get_latest_status(1), "pending")
            self.assertTrue(await self.store.decide(app_id, "rejected", 9, "Admin", "later"))
            saved = await self.store.get_by_id(app_id)
            assert saved is not None
            self.assertEqual(saved.answers, ["16", "because"])
            self.assertEqual(saved.decision_reason, "later")

        asyncio.run(scenario())

    def test_concurrent_decisions_apply_once(self) -> None:
        async def scenario() -> None:
            await self.store.init()
            app_id = await self.store.create(7, "user", "Steve", ["16"])
            first, second = await asyncio.gather(
                self.store.decide(app_id, "approved", 9, "Admin"),
                self.store.decide(app_id, "banned", 8, "Other"),
            )
            self.assertEqual(sorted([first, second]), [False, True])
            saved = await self.store.get_by_id(app_id)
            assert saved is not None
            self.assertIn(saved.status, {"approved", "banned"})

        asyncio.run(scenario())

    def test_multiline_answers_are_stored_as_one_field(self) -> None:
        async def scenario() -> None:
            await self.store.init()
            answers = ["18", "want to play\nwith friends"]
            app_id = await self.store.create(2, None, "Alex", answers)
            saved = await self.store.get_by_id(app_id)
            assert saved is not None
            self.assertEqual(saved.answers, answers)

        asyncio.run(scenario())

    def test_search_escapes_like_wildcards(self) -> None:
        async def scenario() -> None:
            await self.store.init()
            await self.store.create(3, "a_b", "a_b", ["1"])
            await self.store.create(4, "axb", "axb", ["1"])
            found = await self.store.search("a_b")
            self.assertEqual([item.nickname for item in found], ["a_b"])

        asyncio.run(scenario())

    def test_daily_counts_follow_local_day(self) -> None:
        async def scenario() -> None:
            await self.store.init()
            local_morning = datetime.now().astimezone().replace(
                hour=1, minute=0, second=0, microsecond=0
            )
            if local_morning.date() < datetime.now().date() - timedelta(days=13):
                self.skipTest("local morning is outside the chart window")
            utc_stamp = local_morning.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
            app_id = await self.store.create(5, None, "Notch", ["1"])
            async with aiosqlite.connect(self.store.db_path) as db:
                await db.execute(
                    "UPDATE applications SET created_at = ? WHERE id = ?",
                    (utc_stamp, app_id),
                )
                await db.commit()
            counts = dict(await self.store.daily_counts(14))
            local_day = local_morning.date().isoformat()
            utc_day = local_morning.astimezone(timezone.utc).date().isoformat()
            self.assertEqual(counts[local_day], 1)
            if local_day != utc_day:
                self.assertEqual(counts.get(utc_day, 0), 0)

        asyncio.run(scenario())


    def test_report_can_be_taken_once_then_closed(self) -> None:
        async def scenario() -> None:
            await self.store.init()
            await self.store.create(1, "user", "Steve", ["16"])
            self.assertEqual(await self.store.get_latest_nickname(1), "Steve")
            report_id = await self.store.create_report(
                1, "user", "Steve", "Alex", "grief", "photo", "file"
            )
            first, second = await asyncio.gather(
                self.store.take_report(report_id, 9, "Admin"),
                self.store.take_report(report_id, 8, "Other"),
            )
            self.assertEqual(sorted([first, second]), [False, True])
            self.assertTrue(await self.store.ask_report(report_id, "when?"))
            self.assertTrue(await self.store.answer_report(report_id, "yesterday"))
            self.assertTrue(await self.store.resolve_report(report_id, 9, "Admin"))
            self.assertFalse(await self.store.ask_report(report_id, "again"))
            saved = await self.store.get_report(report_id)
            assert saved is not None
            self.assertEqual(saved.status, "resolved")
            self.assertEqual(saved.answer, "yesterday")

        asyncio.run(scenario())

    def test_only_one_open_report_per_user(self) -> None:
        async def scenario() -> None:
            await self.store.init()
            first = await self.store.create_report(1, "user", "Steve", "Alex", "grief", "photo", "f1")
            self.assertEqual(await self.store.get_open_report_id(1), first)
            with self.assertRaises(ReportLimitError) as caught:
                await self.store.create_report(1, "user", "Steve", "Bob", "spam", "photo", "f2")
            self.assertEqual(caught.exception.open_report_id, first)
            other = await self.store.create_report(2, "other", "Alex", "Bob", "grief", "photo", "f3")
            self.assertNotEqual(other, first)

            self.assertTrue(await self.store.resolve_report(first, 9, "Admin"))
            self.assertIsNone(await self.store.get_open_report_id(1))
            second = await self.store.create_report(1, "user", "Steve", "Bob", "again", "photo", "f4")
            self.assertGreater(second, first)

        asyncio.run(scenario())

    def test_pending_question_survives_restart_and_delete_rolls_back(self) -> None:
        async def scenario() -> None:
            await self.store.init()
            app_id = await self.store.create(10, "u", "Steve", ["18"])
            await self.store.delete_application(app_id)
            self.assertIsNone(await self.store.get_by_id(app_id))

            report_id = await self.store.create_report(
                10, "u", "Steve", "Alex", "grief", "photo", "f1"
            )
            self.assertIsNone(await self.store.get_pending_question_report_id(10))
            self.assertTrue(await self.store.ask_report(report_id, "coords?"))
            self.assertEqual(await self.store.get_pending_question_report_id(10), report_id)
            self.assertTrue(await self.store.answer_report(report_id, "100 64 -20"))
            self.assertIsNone(await self.store.get_pending_question_report_id(10))

            report2 = await self.store.create_report(
                11, "u2", "Alex", "Bob", "spam", "photo", "f2"
            )
            await self.store.delete_report(report2)
            self.assertIsNone(await self.store.get_report(report2))

        asyncio.run(scenario())

    def test_empty_admins_fails_closed_and_escape_capped_stays_within_limit(self) -> None:
        from bot import AppConfig, ApplicationFlow, BotMessages, BridgeConfig, MinecraftBridge
        from chat_bridge import load_chat_bridge_settings

        cfg = AppConfig(
            bot_token="t",
            bot_username="",
            admin_chat_id=-1,
            forum_chat_id=-2,
            admins=set(),
            bridge=BridgeConfig("http://127.0.0.1:8088", "secret", 5),
            db_path=str(self.store.db_path),
            db_backup_dir=str(self.store.backup_dir),
            db_backup_keep_last=5,
            questions=["q1"],
            messages=BotMessages("a", "b", "c", "d", "e", "f", "g", "h"),
            chat_bridge=load_chat_bridge_settings({}, -2),
        )
        flow = ApplicationFlow(cfg, self.store, MinecraftBridge(cfg.bridge))
        self.assertFalse(flow._is_admin(12345))

        capped = ApplicationFlow._escape_capped("<" * 500, 100)
        self.assertLessEqual(len(capped), 100)
        self.assertTrue(capped.endswith("…"))


if __name__ == "__main__":
    unittest.main()
