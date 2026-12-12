import asyncio
from contextlib import asynccontextmanager
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import gemini_live


class FakeSession:
    def __init__(self):
        self.responses = asyncio.Queue()
        self.sent = asyncio.Queue()
        self.receiver_finished = asyncio.Event()
        self.turns = 0

    async def send_realtime_input(self, **data):
        await self.sent.put(data)

    async def receive(self):
        self.turns += 1
        try:
            while (message := await self.responses.get()) is not None:
                if isinstance(message, Exception):
                    raise message
                yield SimpleNamespace(data=message)
        finally:
            self.receiver_finished.set()


class GeminiLiveTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.session = FakeSession()
        self.session_closed = asyncio.Event()
        self.client_closed = asyncio.Event()
        self.model = None
        self.config = None

        @asynccontextmanager
        async def connect(model, config):
            self.model, self.config = model, config
            try:
                yield self.session
            finally:
                self.session_closed.set()

        @asynccontextmanager
        async def aio():
            try:
                yield SimpleNamespace(live=SimpleNamespace(connect=connect))
            finally:
                self.client_closed.set()

        self.client_mock = self.enterContext(
            patch.object(gemini_live.genai, "Client", return_value=SimpleNamespace(aio=aio()))
        )

    async def test_smoke_collects_audio_and_closes(self):
        self.session.responses.put_nowait(b"")
        self.session.responses.put_nowait(b"\x01\x00")
        self.session.responses.put_nowait(b"\x02\x00")
        self.session.responses.put_nowait(None)
        result = await asyncio.wait_for(gemini_live.smoke_test("fake-key"), timeout=1)
        self.assertEqual(result, b"\x01\x00\x02\x00")
        self.assertIn("你好", self.session.sent.get_nowait()["text"])
        self.assertEqual(self.model, "gemini-4-live")
        self.assertIn("AUDIO", self.config.response_modalities)
        self.assertEqual(self.client_mock.call_args.kwargs["http_options"].api_version, "v1beta")
        self.assertTrue(self.session_closed.is_set())
        self.assertTrue(self.client_closed.is_set())

    async def test_smoke_rejects_silence(self):
        self.session.responses.put_nowait(None)
        with self.assertRaisesRegex(RuntimeError, "without returning audio"):
            await asyncio.wait_for(gemini_live.smoke_test("fake-key"), timeout=1)
        self.assertTrue(self.session_closed.is_set())

    async def test_multiturn_echo_suppression_and_input_completion(self):
        mic = asyncio.Queue()
        processed = asyncio.Queue()
        playing = asyncio.Queue()
        playback_unblock = asyncio.Event()

        async def samples():
            while (sample := await mic.get()) is not None:
                yield sample
                processed.put_nowait(sample)

        async def play(chunk):
            await playing.put(chunk)
            await playback_unblock.wait()

        async with asyncio.timeout(2):
            conversation = asyncio.create_task(gemini_live.converse("fake-key", samples(), play))
            try:
                await mic.put(b"\x11\x00")
                sent = await self.session.sent.get()
                self.assertIn("开始双子对话", self.config.system_instruction)
                self.assertIn("结束双子对话", self.config.system_instruction)
                self.assertEqual(
                    self.config.realtime_input_config.automatic_activity_detection.silence_duration_ms,
                    800,
                )
                self.assertEqual(sent["audio"].mime_type, "audio/pcm;rate=16000")
                self.assertEqual(sent["audio"].data, b"\x11\x00")
                await processed.get()
                speech = b"\x01\x00" * 4800
                await self.session.responses.put(speech)
                self.assertEqual(await playing.get(), speech)
                await mic.put(b"\x22\x00")
                self.assertEqual(await processed.get(), b"\x22\x00")
                playback_unblock.set()
                await self.session.responses.put(None)
                await self.session.receiver_finished.wait()
                await mic.put(b"\x33\x00")
                self.assertEqual(await processed.get(), b"\x33\x00")
                self.assertTrue(self.session.sent.empty())
                await asyncio.sleep(0.21)
                await mic.put(b"\x44\x00")
                self.assertEqual((await self.session.sent.get())["audio"].data, b"\x44\x00")
                await self.session.responses.put(b"\x55\x00")
                self.assertEqual(await playing.get(), b"\x55\x00")
                await mic.put(None)
                await conversation
            finally:
                conversation.cancel()
                await asyncio.gather(conversation, return_exceptions=True)
        self.assertEqual(self.session.turns, 2)
        self.assertTrue(self.session_closed.is_set())

    async def test_disconnect_stops_waiting_for_microphone(self):
        ready = asyncio.Event()
        closed = asyncio.Event()
        unblock = asyncio.Event()

        async def samples():
            try:
                ready.set()
                await unblock.wait()
                yield b"\x00\x00"
            finally:
                closed.set()

        async def play(_):
            self.fail("Disconnected session must not play audio")

        async with asyncio.timeout(1):
            conversation = asyncio.create_task(gemini_live.converse("fake-key", samples(), play))
            try:
                await ready.wait()
                self.session.responses.put_nowait(ConnectionError("stream closed"))
                with self.assertRaisesRegex(ConnectionError, "stream closed"):
                    await conversation
            finally:
                conversation.cancel()
                await asyncio.gather(conversation, return_exceptions=True)
        self.assertTrue(closed.is_set())
        self.assertTrue(self.client_closed.is_set())

    async def test_missing_key_does_not_create_sdk_client(self):
        with self.assertRaisesRegex(ValueError, "GEMINI_API_KEY"):
            await gemini_live.smoke_test(" ")
        self.client_mock.assert_not_called()


if __name__ == "__main__":
    unittest.main()
