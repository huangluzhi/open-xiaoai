"""Loopback integration tests for the LX06 paired PCM audio transport."""

import asyncio
from contextlib import suppress
import json
from pathlib import Path
import ssl
import struct
import tempfile
import unittest
from unittest.mock import AsyncMock, Mock, patch

from lx06_live import AudioBridge, tls_context
from pair_lx06 import create_pair


HOST = "127.0.0.1"
GET_AUDIO = b"GET /audio/out HTTP/1.1\r\nHost: localhost\r\n\r\n"
PUT_AUDIO = (
    b"PUT /audio/in HTTP/1.1\r\nHost: localhost\r\n"
    b"Transfer-Encoding: chunked\r\nExpect: 100-continue\r\n\r\n"
)
IO_TIMEOUT = 3


def encode_chunk(data):
    return f"{len(data):x}\r\n".encode("ascii") + data + b"\r\n"


class WakeCloseTest(unittest.IsolatedAsyncioTestCase):
    async def test_audio_close_after_timeout_and_cancel(self):
        for failure in (TimeoutError(), ConnectionResetError(), asyncio.CancelledError()):
            bridge = AudioBridge(HOST, AsyncMock())
            bridge.output = Mock()
            bridge.upstream = AsyncMock(side_effect=failure)
            reader = asyncio.StreamReader()
            reader.feed_data(PUT_AUDIO + encode_chunk(bytes(1280)))
            reader.feed_eof()
            writer = Mock()
            writer.get_extra_info.return_value = (HOST, 12345)
            late = ssl.SSLError("application data after close notify")
            late.reason = "APPLICATION_DATA_AFTER_CLOSE_NOTIFY"
            writer.wait_closed = AsyncMock(side_effect=late)
            if isinstance(failure, asyncio.CancelledError):
                with self.assertRaises(asyncio.CancelledError):
                    await bridge.handle(reader, writer)
            else:
                await bridge.handle(reader, writer)
            writer.close.assert_called_once()
            writer.wait_closed.side_effect = ssl.SSLError("other TLS error")
            other = asyncio.StreamReader()
            other.feed_data(PUT_AUDIO)
            other.feed_eof()
            with self.assertRaisesRegex(ssl.SSLError, "other TLS error"):
                await bridge.handle(other, writer)

    async def test_early_hit_can_race_last_upload_frame(self):
        studio = Mock()
        studio.standby = AsyncMock(return_value="text")
        bridge = AudioBridge(HOST, studio.run, studio)
        reader = asyncio.StreamReader()
        reader.feed_data(b"PUT /wake/in HTTP/1.1\r\nHost: localhost\r\nTransfer-Encoding: chunked\r\n\r\n")
        async def finish_upload():
            reader.feed_data(encode_chunk(bytes(1280)) + b"0\r\n\r\n")
            reader.feed_eof()

        writer = Mock()
        writer.get_extra_info.return_value = (HOST, 12345)
        writer.drain = AsyncMock(side_effect=finish_upload)
        late = ssl.SSLError("late microphone frame")
        late.reason = "APPLICATION_DATA_AFTER_CLOSE_NOTIFY"
        writer.wait_closed = AsyncMock(side_effect=late)
        await bridge.handle(reader, writer)
        self.assertTrue(writer.write.call_args.args[0].endswith(b"\r\n\r\ntext"))
        writer.close.assert_called_once()
        self.assertTrue(reader.at_eof())


class PairedAudioTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        temp = self.enterContext(tempfile.TemporaryDirectory())
        self.folder = Path(temp)
        self.pair = self.folder / "paired"
        create_pair(self.pair, HOST, HOST)
        self.writers = []
        self.handlers = set()
        self.accepted = 0
        self.frames = asyncio.Queue()
        self.sessions = asyncio.Queue()
        self.session_ended = asyncio.Event()

        async def mock_converse(samples, play):
            self.sessions.put_nowait("started")
            try:
                async for frame in samples:
                    self.frames.put_nowait(frame)
                    await play(frame[:4])
            finally:
                self.session_ended.set()

        self.bridge = AudioBridge(HOST, mock_converse)

        async def handle(reader, writer):
            self.accepted += 1
            task = asyncio.current_task()
            self.handlers.add(task)
            try:
                await self.bridge.handle(reader, writer)
            finally:
                self.handlers.discard(task)

        self.server = await asyncio.start_server(handle, HOST, 0, ssl=tls_context(self.pair))
        self.port = self.server.sockets[0].getsockname()[1]
        self.addAsyncCleanup(self.close_connections)

    async def close_connections(self):
        self.server.close()
        for writer in self.writers:
            writer.close()
        for writer in self.writers:
            with suppress(ConnectionError, OSError, TimeoutError):
                await asyncio.wait_for(writer.wait_closed(), IO_TIMEOUT)
        if self.handlers:
            _, pending = await asyncio.wait(set(self.handlers), timeout=IO_TIMEOUT)
            for task in pending:
                task.cancel()
            await asyncio.gather(*pending, return_exceptions=True)
        await self.server.wait_closed()

    def client_context(self, credentials):
        context = ssl.create_default_context(cafile=str(self.pair / "ca.pem"))
        context.maximum_version = ssl.TLSVersion.TLSv1_2
        if credentials:
            context.load_cert_chain(credentials / "speaker.pem", credentials / "speaker.key")
        return context

    async def connect(self, credentials):
        reader, writer = await asyncio.open_connection(
            HOST, self.port, ssl=self.client_context(credentials), server_hostname=HOST,
        )
        self.writers.append(writer)
        return reader, writer

    async def begin_audio(self):
        output_reader, output_writer = await self.connect(self.pair)
        self.assertEqual(output_writer.get_extra_info("ssl_object").version(), "TLSv1.2")
        output_writer.write(GET_AUDIO)
        await output_writer.drain()
        header = await output_reader.readuntil(b"\r\n\r\n")
        self.assertTrue(header.startswith(b"HTTP/1.1 200 "))
        self.assertIn(b"Content-Type: audio/pcm;rate=24000", header)

        input_reader, input_writer = await self.connect(self.pair)
        input_writer.write(PUT_AUDIO)
        await input_writer.drain()
        header = await input_reader.readuntil(b"\r\n\r\n")
        self.assertTrue(header.startswith(b"HTTP/1.1 100 "))
        self.assertEqual(await self.sessions.get(), "started")
        return output_reader, output_writer, input_reader, input_writer

    async def test_live_reply_survives_two_segment_boundaries(self):
        from studio import Studio, Settings
        studio = Studio("fake", folder=self.folder)
        studio.settings = Settings(standby=True, mode="live")
        self.bridge.studio = studio
        self.bridge.run_conversation = studio.run

        async def answer(key, frames, play, **options):
            self.sessions.put_nowait("started")
            async for frame in frames:
                await play(frame[:4])

        async with asyncio.timeout(8):
            with patch("studio.converse", side_effect=answer) as chat, \
                    patch("studio.StopDetector") as stop, patch("lx06_live.RENEW_AFTER", .05):
                stop.return_value.feed.return_value = False
                out, _, _, mic = await self.begin_audio()
                for turn in (1, 2):
                    await asyncio.sleep(.08)
                    mic.write(encode_chunk(struct.pack("<i", turn << 8) * 320))
                    self.assertEqual(await out.readexactly(4), struct.pack("<hh", turn, turn))
                    self.assertEqual(await out.read(), b"")
                    mic.close()
                    reply, wake = await self.connect(self.pair)
                    wake.write(b"PUT /wake/in HTTP/1.1\r\nHost: localhost\r\nContent-Length: 0\r\n\r\n")
                    self.assertTrue((await reply.read()).endswith(b"\r\n\r\nlive"))
                    out, down = await self.connect(self.pair)
                    down.write(GET_AUDIO)
                    await out.readuntil(b"\r\n\r\n")
                    status, mic = await self.connect(self.pair)
                    mic.write(PUT_AUDIO.replace(b"/audio/in ", b"/audio/in?mode=live "))
                    await status.readuntil(b"\r\n\r\n")
                    mic.write(encode_chunk(bytes(1280)))
                    self.assertEqual(await out.readexactly(4), bytes(4))
                    self.assertEqual(studio.live_segments, turn + 1)
                mic.write(b"0\r\n\r\n")
                self.assertIn(b"204", await status.read())
                self.assertIsNone(self.bridge.rejoin)
                chat.assert_awaited_once()

    async def test_cancel_while_waiting_for_renewed_upload(self):
        from studio import Studio, Settings
        studio = Studio("fake", folder=self.folder)
        studio.settings = Settings(standby=True, mode="live")
        self.bridge.studio = studio
        self.bridge.run_conversation = studio.run

        async def chat(key, frames, play, **options):
            self.sessions.put_nowait("started")
            async for frame in frames:
                await play(frame[:4])

        with patch("studio.converse", side_effect=chat), patch("studio.StopDetector") as stop, \
                patch("lx06_live.RENEW_AFTER", 0):
            stop.return_value.feed.return_value = False
            async with asyncio.timeout(5):
                out, _, _, mic = await self.begin_audio()
                mic.write(encode_chunk(bytes(1280)))
                self.assertEqual(await out.read(), bytes(4))
                out, down = await self.connect(self.pair)
                down.write(GET_AUDIO)
                await out.readuntil(b"\r\n\r\n")
                studio.stop()
                await out.read()
                self.assertFalse(self.bridge.active)
                self.assertIsNone(self.bridge.output)
                self.assertIsNone(self.bridge.rejoin)

    async def test_paired_audio_with_multiple_frames_and_sessions(self):
        self.assertEqual(
            json.loads((self.pair / "addresses.json").read_text(encoding="ascii")),
            {"computer": HOST, "speaker": HOST},
        )
        self.assertEqual(
            {entry.name for entry in self.pair.iterdir()},
            {"addresses.json", "ca.pem", "computer.key", "computer.pem", "speaker.key", "speaker.pem"},
        )
        s32 = struct.pack("<320i", -8388608, 8388352, *([-256, 256] * 159))
        expected = struct.pack("<320h", -32768, 32767, *([-1, 1] * 159))
        async with asyncio.timeout(IO_TIMEOUT):
            for _ in range(2):
                self.session_ended.clear()
                out, _, status, upstream = await self.begin_audio()
                # Split an individual PCM sample across HTTP chunks.
                for piece in (s32[:3], s32[3:705], s32[705:], s32):
                    upstream.write(encode_chunk(piece))
                    await upstream.drain()
                for _ in range(2):
                    self.assertEqual(await self.frames.get(), expected)
                    self.assertEqual(await out.readexactly(4), expected[:4])
                upstream.write(b"0\r\n\r\n")
                await upstream.drain()
                self.assertTrue((await status.readuntil(b"\r\n\r\n")).startswith(b"HTTP/1.1 204 "))
                self.assertEqual(await out.read(), b"")
                await self.session_ended.wait()
                while self.bridge.output is not None:
                    await asyncio.sleep(0)
        self.assertFalse(self.bridge.active)

    async def test_refuses_missing_or_untrusted_client_certificate(self):
        other_pair = self.folder / "unpaired"
        create_pair(other_pair, HOST, HOST)
        for credentials in (None, other_pair):
            with self.subTest(credentials=credentials is not None):
                # Handle rejection during negotiation or the first read.
                async with asyncio.timeout(IO_TIMEOUT):
                    try:
                        reader, writer = await self.connect(credentials)
                        writer.write(GET_AUDIO)
                        await writer.drain()
                        self.assertEqual(await reader.read(1), b"")
                    except (ssl.SSLError, ConnectionError):
                        pass
                self.assertEqual(self.accepted, 0)
                self.assertTrue(self.sessions.empty())

    async def test_upload_socket_loss_cleans_up_both_streams(self):
        async with asyncio.timeout(IO_TIMEOUT):
            out, _, _, upstream = await self.begin_audio()
            upstream.close()
            await upstream.wait_closed()
            self.assertEqual(await out.read(), b"")
            await self.session_ended.wait()
        self.assertFalse(self.bridge.active)

    async def test_playback_socket_loss_ends_idle_upload(self):
        async with asyncio.timeout(IO_TIMEOUT):
            _, playback, status, _ = await self.begin_audio()
            playback.close()
            await playback.wait_closed()
            await self.session_ended.wait()
            # No more HTTP audio data may be accepted after the session ends.
            await status.read()
        self.assertFalse(self.bridge.active)


if __name__ == "__main__":
    unittest.main()
