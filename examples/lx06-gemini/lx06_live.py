"""Paired audio-only transport for Open-XiaoAI's Gemini Live example."""

import argparse
import asyncio
from contextlib import suppress
import errno
import json
import logging
import os
from pathlib import Path
import ssl
import time
import struct
import wave

import h11

from gemini_live import DEFAULT_MODEL, smoke_test
from pair_lx06 import PAIR, local_address


PORT = 4399
SESSION_SECONDS = 90
OUTPUT = Path(__file__).resolve().parent / "build" / "gemini-live-check.wav"


def tls_context(folder):
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    context.load_cert_chain(folder / "computer.pem", folder / "computer.key")
    context.load_verify_locations(cafile=str(folder / "ca.pem"))
    context.verify_mode = ssl.CERT_REQUIRED
    return context


def convert_audio(raw):
    # Same A113 24-bit sample alignment as Open-XiaoAI's audio/record.rs.
    output = bytearray(len(raw) // 2)
    for number, (sample,) in enumerate(struct.iter_unpack("<i", raw)):
        mapped = max(-32768, min(32767, sample >> 8))
        struct.pack_into("<h", output, number * 2, mapped)
    return bytes(output)


async def next_event(reader, http):
    while True:
        event = http.next_event()
        if event is not h11.NEED_DATA:
            return event
        http.receive_data(await reader.read(16384))


async def microphone(reader, http):
    # Deliver 20 ms per frame, independent of TLS and HTTP chunk boundaries.
    pending = bytearray()
    while True:
        event = await next_event(reader, http)
        if isinstance(event, h11.Data):
            pending.extend(event.data)
            while len(pending) >= 1280:
                yield convert_audio(pending[:1280])
                del pending[:1280]
        elif isinstance(event, (h11.EndOfMessage, h11.ConnectionClosed)):
            if len(pending) % 4:
                raise ValueError("Incomplete last A113 sample")
            if pending:
                yield convert_audio(pending)
            return
        else:
            raise ValueError("Unexpected HTTP stream event")


class AudioBridge:
    """One paired loudspeaker. No device-control messages or shell interface."""

    def __init__(self, speaker_ip, run_conversation, studio=None):
        self.studio = studio
        self.speaker_ip = speaker_ip
        self.run_conversation = run_conversation
        self.output = None
        self.active = False
        self.conversation = None

    async def handle(self, reader, writer):
        wake_replied = False
        try:
            if writer.get_extra_info("peername")[0] != self.speaker_ip:
                return
            http = h11.Connection(h11.SERVER, max_incomplete_event_size=4096)
            async with asyncio.timeout(8):
                request = await next_event(reader, http)
            if not isinstance(request, h11.Request):
                return
            mode = None
            if self.studio:
                self.studio.last_contact = time.strftime("%H:%M:%S")
                if request.method == b"GET" and request.target.startswith(b"/kws/"):
                    await self.studio.device_wake.handle(request.target, writer)
                    return
                if request.method == b"GET" and request.target == b"/wake/enabled":
                    self.studio.poll_time = time.monotonic()
                    enabled = (self.studio.asr_ready and self.studio.settings.standby
                               and self.studio.settings.engine != "device" and not self.active)
                    body = b"on" if enabled else b""
                    await self.wake_response(writer, body)
                    return
                if request.method == b"PUT" and request.target == b"/wake/in":
                    hit = await self.studio.standby(microphone(reader, http))
                    await self.wake_response(writer, hit.encode("ascii") if hit else b"")
                    wake_replied = True
                    # curl needs the response before it can stop arecord.
                    # Discard frames already in transit before TLS shutdown.
                    if http.their_state is not h11.DONE:
                        with suppress(TimeoutError, h11.RemoteProtocolError):
                            async with asyncio.timeout(1):
                                while isinstance(await next_event(reader, http), h11.Data):
                                    pass
                    return
                if request.target.startswith(b"/audio/in?mode="):
                    mode = request.target.split(b"=", 1)[1].decode("ascii")
            if request.method == b"GET" and request.target in (b"/boot/ready", b"/boot/waiting"):
                if self.studio:
                    self.studio.device_wake.reset_failure()
                state = "语音指令已就绪" if request.target == b"/boot/ready" else "等待原厂语音服务"
                print(f"配对音箱已启动，{state}。", flush=True)
                writer.write(b"HTTP/1.1 204 No Content\r\nConnection: close\r\n\r\n")
                await writer.drain()
            elif request.method == b"GET" and request.target == b"/audio/out":
                if self.output is not None:
                    return
                await self.downstream(reader, writer)
            elif request.method == b"PUT" and (request.target == b"/audio/in" or mode):
                if self.active or self.output is None:
                    writer.write(b"HTTP/1.1 409 Conflict\r\nContent-Length: 0\r\n\r\n")
                    return
                await self.upstream(reader, writer, http, mode)
            else:
                writer.write(b"HTTP/1.1 404 Not Found\r\nContent-Length: 0\r\n\r\n")
        except (TimeoutError, ConnectionError, h11.RemoteProtocolError):
            print("本次音频连接已结束。", flush=True)
        except Exception as error:
            # API exceptions may include a URL or credentials.
            print(f"语音会话失败，错误类型 {type(error).__name__}", flush=True)
        finally:
            writer.close()
            try:
                with suppress(ConnectionError, TimeoutError):
                    await asyncio.wait_for(writer.wait_closed(), timeout=2)
            except ssl.SSLError as error:
                if not wake_replied or error.reason != "APPLICATION_DATA_AFTER_CLOSE_NOTIFY":
                    raise

    async def wake_response(self, writer, body):
        if body:
            writer.write(b"HTTP/1.1 200 OK\r\nContent-Length: %d\r\nConnection: close\r\n\r\n" % len(body) + body)
        else:
            writer.write(b"HTTP/1.1 204 No Content\r\nConnection: close\r\n\r\n")
        await writer.drain()

    async def downstream(self, reader, writer):
        self.output = writer
        try:
            writer.write(b"HTTP/1.1 200 OK\r\nContent-Type: audio/pcm;rate=24000\r\n"
                         b"Connection: close\r\nCache-Control: no-store\r\n\r\n")
            await writer.drain()
            await asyncio.wait_for(reader.read(1), timeout=SESSION_SECONDS + 12)
        finally:
            if self.output is writer:
                self.output = None
                # The mic stream may be idle. Don't wait for more input to
                # discover that the paired speaker can no longer play audio.
                if self.conversation is not None:
                    self.conversation.cancel()

    async def upstream(self, reader, writer, http, mode):
        self.active = True
        output = self.output
        if http.they_are_waiting_for_100_continue:
            writer.write(http.send(h11.InformationalResponse(status_code=100, headers=[])))

        async def play(audio):
            if self.output is not output or output.is_closing():
                raise ConnectionError("Speaker disconnected")
            output.write(audio)
            await output.drain()

        async def samples():
            async for frame in microphone(reader, http):
                if self.output is not output or output.is_closing():
                    return
                yield frame

        try:
            print("Paired speaker session started.", flush=True)
            async with asyncio.timeout(SESSION_SECONDS):
                call = self.run_conversation(samples(), play, mode) if mode else self.run_conversation(samples(), play)
                self.conversation = asyncio.create_task(call)
                await self.conversation
            writer.write(b"HTTP/1.1 204 No Content\r\nConnection: close\r\n\r\n")
            await writer.drain()
        finally:
            self.conversation = None
            self.active = False
            output.close()
            print("已停止传送音频。", flush=True)


async def bind_speaker(bridge, host, context, wait_for_port):
    while True:
        try:
            return await asyncio.start_server(bridge.handle, host, PORT, ssl=context,
                                                ssl_handshake_timeout=8)
        except OSError as error:
            if not wait_for_port:
                raise
            if error.errno in (errno.EADDRNOTAVAIL, 10049):
                bridge.studio.bind_error = f"等待电脑获得配对地址 {host}，联网后自动接入音箱。"
            elif error.errno in (errno.EADDRINUSE, 10048):
                bridge.studio.bind_error = f"端口 {PORT} 被占用，释放后自动接入音箱。"
            else:
                raise
            await asyncio.sleep(3)


async def serve(key, model, wait_for_port=False):
    settings = json.loads((PAIR / "addresses.json").read_text(encoding="ascii"))
    host = str(local_address(settings["computer"]))
    peer = str(local_address(settings["speaker"]))

    from dashboard import Dashboard
    from studio import Studio
    from local_speech import recognizer

    studio = Studio(key, model)
    try:
        await asyncio.to_thread(recognizer)
    except (OSError, ImportError, RuntimeError, ValueError):
        studio.asr_ready = False
        print("本地识别模型不可用，Gemini 和音频输入仍可使用。", flush=True)
    panel = Dashboard(studio, peer)
    bridge = AudioBridge(peer, studio.run, studio)
    context = tls_context(PAIR)
    studio.connected_port = False
    admin = await asyncio.start_server(panel.handle, "127.0.0.1", panel.port)
    async with admin:
        print(f"Dashboard: http://127.0.0.1:{panel.port}/", flush=True)
        server = await bind_speaker(bridge, host, context, wait_for_port)
        async with server:
            studio.connected_port = True
            studio.bind_error = ""
            print(f"等待配对音箱 {peer}。本地服务 {host}:{PORT}，模型 {studio.settings.model}。", flush=True)
            await server.serve_forever()


async def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=["test", "serve"])
    parser.add_argument("--model", default=DEFAULT_MODEL)
    parser.add_argument("--wait-for-port", action="store_true")
    args = parser.parse_args()
    key = os.environ.pop("GEMINI_API_KEY", "")
    if args.mode == "serve":
        await serve(key, args.model, args.wait_for_port)
        return
    audio = await smoke_test(key, model=args.model)
    OUTPUT.parent.mkdir(exist_ok=True)
    with wave.open(str(OUTPUT), "wb") as wav:
        wav.setparams((1, 2, 24000, 0, "NONE", "NONE"))
        wav.writeframes(audio)
    print(f"{args.model}: {len(audio) / 48000:.2f} seconds, {OUTPUT.name}")


if __name__ == "__main__":
    logging.disable(logging.WARNING)
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        pass
    except Exception as error:
        status = getattr(error, "code", None)
        print("Gemini Live error:", type(error).__name__, status if isinstance(status, int) else "")
        raise SystemExit(1) from None
