"""Only synthetic and mock audio. A stop is a local session event, never a route."""
import asyncio
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import AsyncMock, Mock, patch

from studio import Studio, Settings
from stop_word import is_stop_text, strip_stop
from test_studio import samples

FRAME = b"\x01\x00" * 320


class SessionExitTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.studio = Studio("fake", folder=Path(self.enterContext(TemporaryDirectory())))
        self.play = AsyncMock()

    def test_stop_suffix(self):
        for word in ["小爱停", "小 艾 停！", "小爱婷。", "小爱停，小爱停！"]:
            self.assertTrue(is_stop_text(word))
            self.assertEqual(strip_stop("今天阳光很好，" + word), "今天阳光很好")
        for word in ["小爱听", "小爱同学", "小爱听歌", "小爱停一下再继续", "请告诉我停车位置"]:
            self.assertFalse(is_stop_text(word))

    async def test_stop_ends_every_mode_and_never_falls_back(self):
        for mode in ["live", "text", "audio", "both", "agent", "gate"]:
            with self.subTest(mode=mode):
                self.studio.settings = Settings(
                    mode=mode, integration=dict(kind="webhook", url="https://example.test"),
                    destination="type")
                seen = []

                async def source():
                    for index in range(5):
                        seen.append(index)
                        yield FRAME

                async def chat(key, frames, play, **options):
                    async for frame in frames:
                        await play(frame)

                with patch("studio.StopDetector") as detector, patch("studio.Decoder") as decoder, \
                        patch("studio.converse", side_effect=chat), patch("studio.type_text") as keyboard, \
                        patch("studio.request_reply") as agent:
                    detector.return_value.feed.side_effect = [False, False, True]
                    decoder.return_value.feed.return_value = ("", False)
                    await self.studio.run(source(), self.play)
                    self.assertEqual(seen, [0, 1, 2])
                    self.assertFalse(self.studio.active or self.studio.fallback or self.studio.problem)
                    agent.assert_not_called()
                    keyboard.assert_not_called()

    async def test_stop_while_waiting_for_assistant_response(self):
        self.studio.settings = Settings(mode="agent", integration=dict(kind="webhook", url="https://example.test"))
        pending = asyncio.Event()
        release = asyncio.Event()

        async def source():
            yield FRAME
            await pending.wait()
            yield FRAME
            self.fail("Read more microphone input after stop")

        async def fake_thread(function, *args, **kwargs):
            if function is remote:
                pending.set()
                await release.wait()
            return function(*args, **kwargs)

        with patch("studio.StopDetector") as stop, patch("studio.Decoder") as decoder, \
                patch("studio.request_reply") as remote, patch("studio.asyncio.to_thread", side_effect=fake_thread):
            stop.return_value.feed.side_effect = [False, True]
            decoder.return_value.feed.return_value = ("测试", True)
            await asyncio.wait_for(self.studio.run(source(), self.play), 2)
            self.assertFalse(self.studio.active or self.studio.fallback)
            self.play.assert_not_awaited()

    async def test_text_stop_is_removed_before_keyboard(self):
        self.studio.settings = Settings(mode="text", destination="type")
        with patch("studio.StopDetector") as stop, patch("studio.Decoder") as decoder, \
                patch("studio.type_text") as keyboard:
            stop.return_value.feed.return_value = False
            decoder.return_value.feed.side_effect = [("明天八点开会，小爱停。", True)]
            await self.studio.run(samples(FRAME * 2), self.play)
            keyboard.assert_called_once_with("明天八点开会")
            self.assertEqual(list(self.studio.lines), [dict(role="user", text="明天八点开会")])

    async def test_control_not_sent_to_agent(self):
        self.studio.settings = Settings(mode="agent", integration=dict(kind="webhook", url="https://example.test"))
        with patch("studio.StopDetector") as stop, patch("studio.Decoder") as decoder, \
                patch("studio.request_reply") as agent:
            stop.return_value.feed.return_value = False
            decoder.return_value.feed.return_value = ("小爱停", True)
            await self.studio.run(samples(FRAME), self.play)
            agent.assert_not_called()
            self.assertFalse(self.studio.lines)
