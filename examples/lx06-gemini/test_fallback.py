"""Offline faults against disposable settings. Never invoke actual remote services."""
import asyncio
from contextlib import asynccontextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

import gemini_live
from studio import Settings, Studio
from test_studio import samples

FRAME = b"\x04\x00" * 320


class FallbackTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.studio = Studio("test", folder=Path(self.enterContext(TemporaryDirectory())))
        self.studio.settings = Settings(destination="type", device="test", record=True)
        self.play = AsyncMock()
        self.sinks = [self.enterContext(patch("studio." + name))
                      for name in ("copy_text", "type_text", "virtual_mic.VirtualMic", "synthesize")]
        self.remote = self.enterContext(patch("studio.request_reply"))
        self.decoder = self.enterContext(patch("studio.Decoder")).return_value
        self.decoder.feed.side_effect = lambda data, **kw: ("听写内容" if data else "", True)
        self.stream = asyncio.Queue()
        self.studio.listeners.add(self.stream)

    def assert_private(self, count=1):
        self.assertTrue(self.studio.fallback)
        self.assertIn("仅工作台", self.studio.problem)
        self.assertEqual(len(self.studio.lines), count)
        self.assertFalse(self.studio.recording)
        self.assertTrue(self.stream.empty())
        self.play.assert_not_awaited()
        for target in self.sinks:
            target.assert_not_called()

    async def test_missing_key_does_not_start_client(self):
        self.studio.key = ""
        with patch("studio.converse") as live:
            await self.studio.run(samples(FRAME), self.play)
            live.assert_not_awaited()
        self.assert_private()
        self.remote.assert_not_called()

    async def test_connection_hang_times_out_and_next_session_recovers(self):
        self.studio.settings.destination = "copy"

        @asynccontextmanager
        async def stalled(**options):
            await asyncio.Event().wait()
            yield

        @asynccontextmanager
        async def client():
            yield SimpleNamespace(live=SimpleNamespace(connect=stalled))

        with patch.object(gemini_live, "CONNECT_TIMEOUT", 0.03), \
                patch.object(gemini_live, "_client", return_value=SimpleNamespace(aio=client())):
            await asyncio.wait_for(self.studio.run(samples(FRAME), self.play), 2)
        self.assert_private()
        self.assertIn("超时", self.studio.problem)
        self.assertEqual(self.studio.settings.destination, "copy")
        with patch("studio.converse") as recovered:
            await self.studio.run(samples(FRAME), self.play)
            recovered.assert_awaited_once()
        self.assertFalse(self.studio.fallback)
        self.assertFalse(self.studio.problem)

    async def test_disconnect_does_not_cancel_next_frame_or_duplicate_utterance(self):
        waiting = asyncio.Event()
        release = asyncio.Event()

        async def source():
            yield FRAME
            waiting.set()
            await release.wait()
            yield FRAME

        async def interrupt(key, frames, play, **kwargs):
            self.assertEqual(await anext(frames), FRAME)
            task = asyncio.create_task(anext(frames))
            await waiting.wait()
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            release.set()
            raise ConnectionError("offline")

        with patch("studio.converse", side_effect=interrupt):
            await asyncio.wait_for(self.studio.run(source(), self.play), 2)
        self.assert_private(count=2)

    async def test_manual_stop_is_not_failure(self):
        started = asyncio.Event()

        async def converse(*args, **kwargs):
            started.set()
            await asyncio.Event().wait()

        with patch("studio.converse", side_effect=converse):
            task = asyncio.create_task(self.studio.run(samples(FRAME), self.play))
            await started.wait()
            self.studio.stop()
            with self.assertRaises(asyncio.CancelledError):
                await task
        self.assertFalse(self.studio.fallback)
        self.decoder.feed.assert_not_called()

    async def test_speaker_disconnect_does_not_replay_to_local_asr(self):
        async def output(key, frames, play, **options):
            await anext(frames)
            await play(FRAME)

        self.play.side_effect = ConnectionError("lost speaker")
        with patch("studio.converse", side_effect=output):
            with self.assertRaisesRegex(ConnectionError, "lost speaker"):
                await self.studio.run(samples(FRAME), self.play)
        self.assertFalse(self.studio.fallback)
        self.decoder.feed.assert_not_called()

    async def test_agent_sends_only_first_utterance_then_stays_local(self):
        self.studio.settings = Settings(mode="agent", destination="copy",
                                        integration=dict(kind="webhook", url="https://example.test/api"))
        self.remote.side_effect = RuntimeError("offline")

        async def source():
            yield FRAME
            while self.studio.active != "text":
                await asyncio.sleep(0.005)
            yield FRAME

        await asyncio.wait_for(self.studio.run(source(), self.play), 2)
        self.assert_private(count=2)
        self.remote.assert_called_once()
        self.assertEqual(self.studio.settings.mode, "agent")

    async def test_local_asr_failure_never_routes_to_another_cloud(self):
        self.studio.asr_ready = False
        self.studio.key = ""
        await self.studio.run(samples(FRAME), self.play)
        self.assertIn("原厂小爱", self.studio.problem)
        self.remote.assert_not_called()
        self.assertFalse(self.studio.lines)

    async def test_both_preserves_audio_when_text_unavailable(self):
        self.studio.settings = Settings(mode="both")
        self.decoder.feed.side_effect = RuntimeError("decoder failed")
        await self.studio.run(samples(FRAME * 2), self.play)
        self.assertEqual(self.stream.qsize(), 2)
        self.assertFalse(self.studio.lines)
        self.assertIn("继续输出音频", self.studio.problem)
