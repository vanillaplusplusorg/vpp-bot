import unittest

from chat_bridge import (
    ChatBridgeSettings,
    apply_prefix,
    format_server_event,
    load_chat_bridge_settings,
    take_new_events,
)


def settings(**overrides: object) -> ChatBridgeSettings:
    raw = {"CHAT_BRIDGE": overrides}
    return load_chat_bridge_settings(raw, -100)


class ChatBridgeFormatTest(unittest.TestCase):
    def test_status_and_chat_topics_are_separate(self) -> None:
        loaded = load_chat_bridge_settings(
            {"CHAT_BRIDGE": {"STATUS_TOPIC_ID": 4, "CHAT_TOPIC_ID": 9}},
            -100,
        )
        self.assertEqual(loaded.status_topic_id, 4)
        self.assertEqual(loaded.chat_topic_id, 9)
        from chat_bridge import topic_for_event

        self.assertEqual(topic_for_event("server_start", loaded), 4)
        self.assertEqual(topic_for_event("server_stop", loaded), 4)
        for kind in ("chat", "join", "leave", "death", "advancement"):
            self.assertEqual(topic_for_event(kind, loaded), 9)
        empty = load_chat_bridge_settings({}, -100)
        self.assertIsNone(empty.status_topic_id)
        self.assertIsNone(empty.chat_topic_id)
        chat_id = load_chat_bridge_settings(
            {"CHAT_BRIDGE": {"STATUS_TOPIC_ID": "-1003933312845", "CHAT_TOPIC_ID": 7}},
            -100,
        )
        self.assertIsNone(chat_id.status_topic_id)
        self.assertEqual(chat_id.chat_topic_id, 7)

    def test_formats_are_configurable_and_escaped(self) -> None:
        custom = settings(FORMAT={"JOIN": "<b>+</b> {name}", "LEAVE": "", "CHAT": "[{name}] {text}"})
        self.assertEqual(format_server_event({"type": "join", "username": "Steve"}, custom), "<b>+</b> Steve")
        self.assertIsNone(format_server_event({"type": "leave", "username": "Steve"}, custom))
        self.assertEqual(
            format_server_event({"type": "chat", "username": "A<b>", "text": "1 < 2 {x}"}, custom),
            "[A&lt;b&gt;] 1 &lt; 2 {x}",
        )

    def test_startup_skips_events_already_queued(self) -> None:
        old = [{"id": 1, "at": 100}, {"id": 4, "at": 200}]
        cursor, primed, fresh = take_new_events(old, 0, False, 1000)
        self.assertEqual(cursor, 4)
        self.assertTrue(primed)
        self.assertEqual(fresh, [])
        cursor, primed, fresh = take_new_events([{"id": 5, "type": "chat"}], cursor, primed, 1000)
        self.assertEqual(fresh, [{"id": 5, "type": "chat"}])

    def test_start_after_bot_is_not_skipped(self) -> None:
        start = {"id": 1, "type": "server_start", "at": 2000}
        _, _, fresh = take_new_events([start], 0, False, 1000)
        self.assertEqual(fresh, [start])

    def test_reply_can_be_disabled(self) -> None:
        self.assertTrue(settings().minecraft_reply_enabled)
        self.assertFalse(settings(MINECRAFT_FORMAT={"REPLY": ""}).minecraft_reply_enabled)
        self.assertFalse(settings(MINECRAFT_FORMAT={"REPLY": False}).minecraft_reply_enabled)
        self.assertTrue(settings(MINECRAFT_FORMAT={"REPLY": "<gray><reply></gray>"}).minecraft_reply_enabled)

    def test_bot_replies_only_in_the_same_chat(self) -> None:
        from aiogram.methods import EditMessageText, SendMessage

        from reply_context import _should_reply

        self.assertTrue(_should_reply(SendMessage(chat_id=-100, text="x"), -100))
        self.assertFalse(_should_reply(SendMessage(chat_id=-200, text="x"), -100))
        self.assertFalse(_should_reply(EditMessageText(chat_id=-100, message_id=1, text="x"), -100))


    def test_prefix_is_required_and_can_be_kept(self) -> None:
        self.assertIsNone(apply_prefix("hello", "!", False))
        self.assertEqual(apply_prefix("! hello", "!", False), "hello")
        self.assertEqual(apply_prefix("!hello", "!", True), "!hello")

    def test_join_modes_and_advancement_types(self) -> None:
        base = settings()
        self.assertIn("зашёл", format_server_event({"type": "join", "username": "Steve"}, base) or "")
        self.assertIn(
            "Steve was slain",
            format_server_event({"type": "death", "username": "Steve", "text": "Steve was slain"}, base) or "",
        )
        self.assertIn(
            "погиб",
            format_server_event({"type": "death", "username": "Steve", "text": "death.attack.generic"}, base) or "",
        )
        first_only = settings(EVENTS={"JOIN": "first_join_only"})
        self.assertIsNone(format_server_event({"type": "join", "username": "Steve", "first_join": False}, first_only))
        self.assertIn("первый раз", format_server_event({"type": "join", "username": "Steve", "first_join": True}, first_only) or "")

        no_goals = settings(EVENTS={"ADVANCEMENT_GOAL": False})
        goal = {"type": "advancement", "username": "Steve", "advancement_type": "goal", "title": "Цель"}
        task = {"type": "advancement", "username": "Steve", "advancement_type": "task", "title": "Камень", "description": "Добудь"}
        self.assertIsNone(format_server_event(goal, no_goals))
        rendered = format_server_event(task, base) or ""
        self.assertIn("Камень", rendered)
        self.assertIn("Добудь", rendered)

    def test_custom_formats(self) -> None:
        base = settings()
        plain = format_server_event({"type": "custom", "format": "plain", "text": "<b>x</b>"}, base)
        self.assertEqual(plain, "&lt;b&gt;x&lt;/b&gt;")
        html_text = format_server_event({"type": "custom", "format": "html", "text": "<b>x</b>"}, base)
        self.assertEqual(html_text, "<b>x</b>")
        mm = format_server_event({"type": "custom", "format": "mm", "text": "<red>Привет</red>"}, base)
        self.assertEqual(mm, "Привет")
        json_text = format_server_event(
            {"type": "custom", "format": "json", "text": '{"text":"A","extra":[{"text":"B"}]}'},
            base,
        )
        self.assertEqual(json_text, "AB")

    def test_chat_prefix_blocks_unmarked_messages(self) -> None:
        marked = settings(REQUIRE_PREFIX_MINECRAFT="!")
        self.assertIsNone(format_server_event({"type": "chat", "username": "Steve", "text": "hi"}, marked))
        sent = format_server_event({"type": "chat", "username": "Steve", "text": "!hi"}, marked)
        self.assertTrue((sent or "").endswith("<b>Steve</b>: hi"))

    def test_custom_event_respects_chat_target(self) -> None:
        from chat_bridge import topic_for_event

        loaded = load_chat_bridge_settings(
            {"CHAT_BRIDGE": {"STATUS_TOPIC_ID": 4, "CHAT_TOPIC_ID": 9}}, -100
        )
        self.assertEqual(topic_for_event("custom", loaded, "status"), 4)
        self.assertEqual(topic_for_event("custom", loaded, "42"), 42)
        self.assertEqual(topic_for_event("custom", loaded, "chat"), 9)

    def test_forum_edit_respects_prefix_and_ignores_commands(self) -> None:
        import asyncio
        from types import SimpleNamespace
        from chat_bridge import ForumChatBridge

        sent: list[tuple[str, str]] = []

        class FakeServer:
            async def poll_chat_events(self, after: int):
                return "", []

            async def broadcast_chat(
                self, sender, text, reply, message_format=None, reply_format=None, emojis=None, sticker_key=None
            ):
                sent.append((sender, text))

            async def upload_chat_image(self, key: str, png_bytes: bytes) -> None:
                pass

            async def get_tps(self):
                return {}

            async def get_online(self):
                return {}

        bridge = ForumChatBridge(settings(REQUIRE_PREFIX_TELEGRAM="!"), FakeServer())

        def fake_msg(text: str):
            return SimpleNamespace(
                chat=SimpleNamespace(id=-100),
                from_user=SimpleNamespace(is_bot=False, username="Steve", full_name="Steve", id=1),
                text=text,
                caption=None,
                message_thread_id=None,
                animation=None, photo=None, video=None, video_note=None,
                voice=None, audio=None, document=None, sticker=None, poll=None,
            )

        async def scenario() -> None:
            await bridge.on_forum_edit(fake_msg("/list"))
            await bridge.on_forum_edit(fake_msg("plain text"))
            await bridge.on_forum_edit(fake_msg("!hello"))

        asyncio.run(scenario())
        self.assertEqual(sent, [("Steve", "✎ hello")])

    def test_tg_media_converts_and_uploads_emoji_and_animated_sticker_thumb(self) -> None:
        import asyncio
        from io import BytesIO
        from types import SimpleNamespace
        from PIL import Image
        from tg_media import TelegramMediaCache, emoji_key, sticker_key, to_square_png

        # Build tiny WebP image in memory
        buf = BytesIO()
        Image.new("RGBA", (64, 48), (255, 120, 160, 255)).save(buf, format="WEBP")
        webp_bytes = buf.getvalue()

        png32 = to_square_png(webp_bytes, 32)
        assert png32 is not None
        with Image.open(BytesIO(png32)) as out:
            self.assertEqual(out.size, (32, 32))
            self.assertEqual(out.format, "PNG")

        uploaded: dict[str, bytes] = {}

        class FakeUploader:
            async def upload_chat_image(self, key: str, png_bytes: bytes) -> None:
                uploaded[key] = png_bytes

        class FakeBot:
            async def get_custom_emoji_stickers(self, ids: list[str]):
                return [
                    SimpleNamespace(
                        custom_emoji_id=ids[0],
                        is_animated=False,
                        is_video=False,
                        file_id="emoji_file_1",
                        thumbnail=None,
                    )
                ]

            async def get_file(self, file_id: str):
                return SimpleNamespace(file_path=f"path/{file_id}", file_size=len(webp_bytes))

            async def download_file(self, file_path: str, destination: BytesIO):
                destination.write(webp_bytes)

        msg = SimpleNamespace(
            text="hi 🔥!",
            caption=None,
            entities=[SimpleNamespace(type="custom_emoji", offset=3, length=2, custom_emoji_id="5368324170671202286")],
            caption_entities=None,
            sticker=SimpleNamespace(
                file_unique_id="AgAD_test_unique",
                file_id="tgs_file",
                is_animated=True,
                is_video=False,
                thumbnail=SimpleNamespace(file_id="thumb_file"),
                emoji="🔥",
            ),
        )

        cache = TelegramMediaCache(FakeUploader())
        emojis, sk = asyncio.run(cache.prepare_message_media(FakeBot(), msg))
        ek = emoji_key("5368324170671202286")
        expected_sk = sticker_key("AgAD_test_unique")
        self.assertEqual(len(ek), 24)
        self.assertEqual(emojis, [{"offset": 3, "length": 2, "key": ek}])
        self.assertEqual(sk, expected_sk)
        self.assertIn(ek, uploaded)
        self.assertIn(expected_sk, uploaded)


if __name__ == "__main__":
    unittest.main()
