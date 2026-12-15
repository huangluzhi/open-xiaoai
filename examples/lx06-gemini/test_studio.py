"""Local-only tests, with synthetic input and disposable speaker certificates."""
import asyncio
import json
import os
from pathlib import Path
import ssl
import struct
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import AsyncMock, Mock, patch

from dashboard import Dashboard
from install_asr import MODEL
from local_speech import normalized
from lx06_live import AudioBridge, bind_speaker, tls_context
from pair_lx06 import create_pair
from studio import Settings, Studio
from voice_actions import synthesize

HOST = "127.0.0.1"


async def samples(raw):
    for position in range(0, len(raw), 640):
        yield raw[position:position + 640]


async def discard(_):
    pass


class StudioTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.folder = Path(self.enterContext(TemporaryDirectory()))
        self.studio = Studio(folder=self.folder)

    def test_validate(self):
        for words in [["打开录音", "打开 录音。"], ["小爱同学"], ["!?"], []]:
            with self.assertRaises(ValueError):
                Settings(standby=True, rules=[{"word": word, "mode": "audio"} for word in words])

    async def test_non_disruptive_handoff(self):
        pair = self.folder / "pair"
        await asyncio.to_thread(create_pair, pair, HOST, HOST)
        context = tls_context(pair)
        original = await asyncio.start_server(lambda reader, writer: writer.close(), HOST, 0)
        self.addCleanup(original.close)
        port = original.sockets[0].getsockname()[1]
        bridge = AudioBridge(HOST, self.studio.run, self.studio)
        with patch("lx06_live.PORT", port):
            waiting = asyncio.create_task(bind_speaker(bridge, HOST, context, True))
            await asyncio.sleep(0.2)
            self.assertFalse(waiting.done())
            self.assertTrue(original.is_serving())
            original.close()
            await original.wait_closed()
            new = await asyncio.wait_for(waiting, 5)
            self.addCleanup(new.close)
            self.assertEqual(new.sockets[0].getsockname()[1], port)

    async def test_login_before_lan_is_ready(self):
        bridge = AudioBridge(HOST, self.studio.run, self.studio)
        server = Mock()
        with patch("lx06_live.asyncio.start_server", new_callable=AsyncMock) as start, \
                patch("lx06_live.asyncio.sleep", new_callable=AsyncMock) as delay:
            start.side_effect = [OSError(10049, "address not available"), server]
            result = await bind_speaker(bridge, HOST, None, True)
            self.assertIs(result, server)
            self.assertIn(HOST, self.studio.status()["bind_error"])
            self.assertEqual(start.await_count, 2)
            delay.assert_awaited_once_with(3)
            start.side_effect = PermissionError("access denied")
            with self.assertRaises(PermissionError):
                await bind_speaker(bridge, HOST, None, True)

    def test_key_rotation(self):
        def store(value, target):
            target.write_text(value)

        config = Settings().model_dump()
        config["integration"]["url"] = "https://example.org/chat"
        with patch("studio.save_secret", side_effect=store):
            self.studio.save({"settings": config, "secret": "fake-key-old"})
            old = self.studio.secret
            with patch.object(Path, "replace", side_effect=OSError):
                config["integration"]["url"] = "https://example.net/chat"
                with self.assertRaises(OSError):
                    self.studio.save({"settings": config, "secret": "fake-key-new"})
            restored = Studio(folder=self.folder)
            self.assertEqual(restored.secret, old)
            self.assertEqual(old.read_text(), "fake-key-old")
            self.assertNotIn("fake-key", restored.file.read_text(encoding="utf-8"))
            config["integration"]["url"] = "https://example.org/chat"
            config["integration"]["kind"] = "webhook"
            output = restored.save({"settings": config})
            self.assertFalse(output["integration"]["has_key"])
            self.assertFalse(old.exists())

    async def test_audio_short_tail_and_state(self):
        self.studio.asr_ready = False
        self.studio.settings = Settings(mode="audio", device="test", record=True)
        virtual = Mock()
        virtual.write.return_value = False
        queue = asyncio.Queue()
        self.studio.listeners.add(queue)
        with patch("studio.virtual_mic.VirtualMic", return_value=virtual):
            await self.studio.run(samples(b"\x01\x00"), discard)
        virtual.write.assert_called_once_with(b"\x01" + bytes(639))
        self.assertEqual(queue.get_nowait(), b"\x01\x00")
        self.assertEqual(self.studio.recording, b"\x01\x00")
        self.assertIn("缓存", self.studio.problem)
        virtual.close.assert_called_once()
        self.studio.clear()
        self.assertFalse(self.studio.recording)
        self.studio.settings = Settings(mode="live")
        self.studio.key = "fake"
        with patch("studio.converse") as converse:
            await self.studio.run(samples(bytes(640)), discard)
            converse.assert_awaited_once()

    async def test_control_not_sent_to_desktop(self):
        self.studio.settings = Settings(mode="text", destination="type")
        with patch("studio.Decoder") as decoder, patch("studio.type_text") as send:
            decoder.return_value.feed.side_effect = [("听写内容", True), ("小爱同学，结束双子对话。", True)]
            await self.studio.run(samples(bytes(640)), discard)
            send.assert_called_once_with("听写内容")

    async def test_dashboard_security_and_stream(self):
        panel = Dashboard(self.studio, HOST)
        server = await asyncio.start_server(panel.handle, HOST, 0)
        self.addCleanup(server.close)
        panel.port = server.sockets[0].getsockname()[1]

        async def connect(path, headers, method="GET", body=b""):
            reader, writer = await asyncio.open_connection(HOST, panel.port)
            self.addCleanup(writer.close)
            extra = f"Content-Length: {len(body)}\r\n" if body else ""
            writer.write(f"{method} /api/{path} HTTP/1.1\r\nHost: {HOST}:{panel.port}\r\n{headers}{extra}\r\n".encode() + body)
            return reader, await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 3)

        for headers in ("", "X-LX06: 1\r\nOrigin: https://other.test\r\n"):
            _, response = await connect("config", headers)
            self.assertIn(b"403", response)
        _, response = await connect("trigger", "", method="POST", body=b"{}")
        self.assertIn(b"403", response)
        self.studio.settings = Settings(standby=True, voice_wake=False)
        self.studio.poll_time = 1e18
        reader, response = await connect("trigger", "X-LX06: 1\r\n", method="POST",
                                          body=b'{"mode":"text","destination":"type","toggle":true}')
        self.assertIn(b"200", response)
        self.assertEqual(json.loads(await reader.read())["action"], "triggered")
        reader, response = await connect("state", "X-LX06: 1\r\n")
        self.assertIn(b"200", response)
        self.assertEqual(json.loads(await reader.read())["recorded"], 0)
        reader, response = await connect("pcm", "X-LX06: 1\r\n")
        self.assertIn(b"audio/pcm", response)
        self.studio.settings = Settings(mode="audio")
        await self.studio.run(samples(bytes(640)), discard)
        self.assertEqual(await asyncio.wait_for(reader.readexactly(640), 2), bytes(640))
        self.assertEqual(self.studio.recording, b"")

    async def test_manual_trigger_wakes_standby_without_voice_and_types(self):
        self.studio.settings = Settings(standby=True, voice_wake=False, destination="screen")
        self.studio.poll_time = 1e18

        async def infinite_frames():
            while True:
                yield bytes(640)
                await asyncio.sleep(0.02)

        task = asyncio.create_task(self.studio.standby(infinite_frames()))
        await asyncio.sleep(0.05)
        self.studio.trigger("text", "type")
        mode = await asyncio.wait_for(task, 2)
        self.assertEqual(mode, "text")
        with patch("studio.Decoder") as decoder, patch("studio.type_text") as send:
            decoder.return_value.feed.side_effect = [("快捷键测试", True), ("", True)]
            await self.studio.run(samples(bytes(640)), discard, mode="text")
            send.assert_called_once_with("快捷键测试")

    async def test_silence_idle_timeout_auto_stops(self):
        self.studio.settings = Settings(mode="text", destination="type", idle_timeout=6)
        fed = 0

        def fake_clock():
            return 0.0 if fed < 2 else 7.0

        def fake_feed(_frame, *, finish=False):
            nonlocal fed
            fed += 1
            return ("先说一句", True) if fed == 1 else ("", finish)

        with patch("studio.Decoder") as decoder, patch("studio.type_text") as send, \
                patch("studio.time.monotonic", side_effect=fake_clock):
            decoder.return_value.feed.side_effect = fake_feed
            await self.studio.run(samples(bytes(640 * 10)), discard)
            self.assertTrue(self.studio.voice_stopped)
            self.assertLess(fed, 10)
            send.assert_called_once_with("先说一句")

    async def test_proactive_announce_wakes_standby_and_plays_tts(self):
        self.studio.settings = Settings(standby=True, voice_wake=False)
        self.studio.poll_time = 1e18
        play = AsyncMock()
        queue = asyncio.Queue()
        self.studio.listeners.add(queue)
        res = self.studio.announce("系统已是最新版本。")
        self.assertEqual(res, {"queued": True, "triggered": True})
        mode = await asyncio.wait_for(self.studio.standby(samples(bytes(640))), 2)
        self.assertEqual(mode, "audio")
        with patch("studio.synthesize", return_value=b"\x01\x00" * 120) as tts:
            await self.studio.run(samples(bytes(640)), play, mode="audio")
            tts.assert_called_once_with("系统已是最新版本。")
        play.assert_awaited_once_with(b"\x01\x00" * 120)
        self.assertTrue(self.studio.voice_stopped)
        self.assertTrue(queue.empty())

    async def test_trigger_text_refuses_while_agent_active(self):
        panel = Dashboard(self.studio, HOST)
        server = await asyncio.start_server(panel.handle, HOST, 0)
        self.addCleanup(server.close)
        port = server.sockets[0].getsockname()[1]
        panel.port = port
        self.studio.active = "agent"
        reader, writer = await asyncio.open_connection(HOST, port)
        self.addCleanup(writer.close)
        body = b'{"mode":"text","destination":"type","toggle":true}'
        writer.write(
            f"POST /api/trigger HTTP/1.1\r\nHost: {HOST}:{port}\r\nX-LX06: 1\r\n"
            f"Content-Length: {len(body)}\r\n\r\n".encode() + body
        )
        head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 3)
        payload = json.loads((await asyncio.wait_for(reader.read(), 3)).decode("utf-8"))
        self.assertIn(b"409", head)
        self.assertIn("小爱帮运行中", payload["error"])
        self.assertEqual(self.studio.active, "agent")


@unittest.skipUnless(os.name == "nt" and (MODEL / "tokens.txt").exists(),
                     "Requires local X-ASR and Windows SAPI")
class PairedRecognitionTest(unittest.IsolatedAsyncioTestCase):
    @classmethod
    def setUpClass(cls):
        import audioop

        def say(text):
            return audioop.ratecv(synthesize(text), 2, 1, 24000, 16000, None)[0] + bytes(44800)

        cls.keyword = say("你好小智")
        cls.message = say("今天阳光很好")
        cls.connected = say("小爱记明天早上八点开会")
        cls.stop = say("小爱停")

    async def asyncSetUp(self):
        folder = Path(self.enterContext(TemporaryDirectory()))
        pair = folder / "pair"
        await asyncio.to_thread(create_pair, pair, HOST, HOST)
        self.studio = Studio(folder=folder)
        self.studio.settings = Settings(
            mode="gate", rules=[dict(word="你好小智", mode="both")], record=True)
        self.queue = asyncio.Queue()
        self.studio.listeners.add(self.queue)
        bridge = AudioBridge(HOST, self.studio.run, self.studio)
        server = await asyncio.start_server(bridge.handle, HOST, 0, ssl=tls_context(pair))
        self.addCleanup(server.close)
        self.port = server.sockets[0].getsockname()[1]
        self.context = ssl.create_default_context(cafile=str(pair / "ca.pem"))
        self.context.load_cert_chain(pair / "speaker.pem", pair / "speaker.key")

    async def request(self, path, pcm=None):
        reader, writer = await asyncio.open_connection(HOST, self.port, ssl=self.context)
        self.addCleanup(writer.close)
        method = "GET" if pcm is None else "PUT"
        head = f"{method} {path} HTTP/1.1\r\nHost: localhost\r\n"
        if pcm is not None:
            data = b"".join(struct.pack("<i", sample << 8) for sample in memoryview(pcm).cast("h"))
            writer.write((head + "Transfer-Encoding: chunked\r\n\r\n").encode())
            writer.write(f"{len(data):x}\r\n".encode() + data + b"\r\n0\r\n\r\n")
        else:
            writer.write((head + "\r\n").encode())
        header = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 15)
        return header, reader

    async def test_wake_then_input_and_no_pre_wake_leak(self):
        head, _ = await self.request("/wake/enabled")
        self.assertIn(b"204", head)
        self.studio.settings.standby = True
        head, reader = await self.request("/wake/enabled")
        self.assertEqual(await reader.read(), b"on")
        head, reader = await self.request("/wake/in", self.keyword)
        self.assertIn(b"200", head)
        self.assertEqual(await reader.read(), b"both")
        self.assertTrue(self.queue.empty())
        self.assertFalse(self.studio.recording or self.studio.lines)
        head, _ = await self.request("/audio/out")
        self.assertIn(b"200", head)
        head, _ = await self.request("/audio/in?mode=both", self.message)
        self.assertIn(b"204", head)
        self.assertEqual(self.message, self.studio.recording)
        self.assertEqual(normalized(self.studio.lines[0]["text"]), "今天阳光很好")
        with self.assertRaises(ValueError):
            self.studio.select("both")

    async def test_joined_wake_only_delivers_post_tone_audio_and_exits(self):
        self.studio.settings = Settings(standby=True, rules=[
            dict(word="小爱记", mode="both"), dict(word="小爱听", mode="audio"),
            dict(word="小爱聊", mode="live"), dict(word="小爱录", mode="audio"),
        ], record=True)
        head, reply = await self.request("/wake/in", self.connected)
        self.assertIn(b"200", head)
        self.assertEqual(await reply.read(), b"both")
        self.assertTrue(self.queue.empty())
        self.assertFalse(self.studio.recording or self.studio.lines)
        await self.request("/audio/out")
        header, _ = await self.request("/audio/in?mode=both", self.message + self.stop + self.connected)
        self.assertIn(b"204", header)
        self.assertTrue(self.studio.voice_stopped)
        self.assertFalse(self.studio.active or self.studio.problem)
        self.assertEqual([normalized(row["text"]) for row in self.studio.lines], ["今天阳光很好"])
        self.assertTrue(self.studio.recording.startswith(self.message))
        self.assertLessEqual(len(self.studio.recording), len(self.message + self.stop))
        self.assertEqual(self.queue.get_nowait(), self.message[:640])

    @unittest.skipUnless((Path(__file__).parent / "build/kws-arm/runtime/kws-manifest").exists(),
                         "Build the pinned ARM runtime for full integration")
    async def test_local_keyword_through_paired_bridge(self):
        from hashlib import sha256
        self.studio.settings = Settings(standby=True, engine="device", rules=[
            dict(word="小爱记", mode="text"), dict(word="小爱听", mode="audio")])
        header, _ = await self.request("/wake/enabled")
        self.assertIn(b"204", header)
        _, response = await self.request("/kws/status?ram=240000&avail=120000&data=0&state=idle")
        value = (await response.read()).decode("ascii")
        self.assertTrue(value.startswith("local-"))
        digest = value[6:]
        _, response = await self.request("/kws/words/" + digest)
        words = await response.read()
        self.assertEqual(sha256(words).hexdigest(), digest)
        self.assertIn(b"@text", words)
        folder = self.studio.device_wake.folder
        for entry in (folder / "kws-manifest").read_text().splitlines():
            checksum, name = entry.split()
            _, response = await self.request("/kws/asset/" + name)
            self.assertEqual(sha256(await response.read()).hexdigest(), checksum)
        _, response = await self.request("/kws/status?ram=240000&avail=90000&data=0&state=local")
        self.assertEqual((await response.read()).decode("ascii"), value)
        self.assertEqual(self.studio.status()["device_wake"]["state"], "local")
        header, reply = await self.request("/kws/hit/" + digest + "/text")
        self.assertEqual(await reply.read(), b"ok")
        self.assertTrue(self.queue.empty())
        self.assertFalse(self.studio.recording or self.studio.lines)
        await self.request("/audio/out")
        header, _ = await self.request("/audio/in?mode=text", self.message)
        self.assertIn(b"204", header)
        self.assertEqual(normalized(self.studio.lines[0]["text"]), "今天阳光很好")

    async def test_auto_cannot_start_pc_capture_while_local_selected(self):
        self.studio.settings = Settings(standby=True, engine="auto")
        with patch.object(self.studio.device_wake, "status", return_value={"online": True, "assigned": "local"}), \
                patch.object(self.studio, "wait_word") as decoder:
            self.assertIsNone(await self.studio.standby(samples(self.keyword)))
            decoder.assert_not_called()

    async def test_original_firmware_gate(self):
        head, downstream = await self.request("/audio/out")
        head, _ = await self.request("/audio/in", self.keyword + self.message)
        self.assertIn(b"204", head)
        self.assertEqual(len(await downstream.read()), 4800)
        self.assertEqual(normalized(self.studio.lines[0]["text"]), "今天阳光很好")
        self.assertTrue(self.studio.recording.endswith(self.message))
        self.assertNotIn(self.keyword[:16000], self.studio.recording)

    async def test_real_asr_after_live_disconnect(self):
        self.studio.key = "dummy"
        self.studio.settings = Settings(mode="live", destination="type", record=True)

        async def fail_during_speech(key, frames, play, **options):
            for _ in range(30):
                await anext(frames)
            raise ConnectionError("offline")

        with patch("studio.converse", side_effect=fail_during_speech), \
                patch("studio.type_text") as keyboard, patch("studio.copy_text") as clipboard, \
                patch("studio.request_reply") as agent:
            await self.request("/audio/out")
            header, _ = await self.request("/audio/in", self.message)
            self.assertIn(b"204", header)
            self.assertTrue(self.studio.fallback)
            self.assertEqual(normalized(self.studio.lines[0]["text"]), "今天阳光很好")
            self.assertFalse(self.studio.recording)
            self.assertTrue(self.queue.empty())
            keyboard.assert_not_called()
            clipboard.assert_not_called()
            agent.assert_not_called()


if __name__ == "__main__":
    unittest.main()
