"""Paired audio-only transport for Open-XiaoAI's Gemini Live example."""

import argparse
import asyncio
from contextlib import suppress
import json
import logging
import os
from pathlib import Path
import ssl
import struct
import wave

import h11

from gemini_live import DEFAULT_MODEL, converse, smoke_test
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

    def __init__(self, speaker_ip, run_conversation):
        self.speaker_ip = speaker_ip
        self.run_conversation = run_conversation
        self.output = None
        self.active = False
        self.conversation = None

    async def handle(self, reader, writer):
        try:
            if writer.get_extra_info("peername")[0] != self.speaker_ip:
                return
            http = h11.Connection(h11.SERVER, max_incomplete_event_size=4096)
            async with asyncio.timeout(8):
                request = await next_event(reader, http)
            if not isinstance(request, h11.Request):
                return
            if request.method == b"GET" and request.target in (b"/boot/ready", b"/boot/waiting"):
                state = "语音指令已就绪" if request.target == b"/boot/ready" else "等待原厂语音服务"
                print(f"配对音箱已启动，{state}。", flush=True)
                writer.write(b"HTTP/1.1 204 No Content\r\nConnection: close\r\n\r\n")
                await writer.drain()
            elif request.method == b"GET" and request.target == b"/audio/out":
                if self.output is not None:
                    return
                await self.downstream(reader, writer)
            elif request.method == b"PUT" and request.target == b"/audio/in":
                if self.active or self.output is None:
                    writer.write(b"HTTP/1.1 409 Conflict\r\nContent-Length: 0\r\n\r\n")
                    return
                await self.upstream(reader, writer, http)
            else:
                writer.write(b"HTTP/1.1 404 Not Found\r\nContent-Length: 0\r\n\r\n")
        except (TimeoutError, ConnectionError, h11.RemoteProtocolError):
            print("本次音频连接已结束。", flush=True)
        except Exception as error:
            # API exceptions may include a URL or credentials.
            print(f"语音会话失败，错误类型 {type(error).__name__}", flush=True)
        finally:
            writer.close()
            with suppress(ConnectionError, TimeoutError):
                await asyncio.wait_for(writer.wait_closed(), timeout=2)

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

    async def upstream(self, reader, writer, http):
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
            print("音箱已启动 Gemini 语音会话。", flush=True)
            async with asyncio.timeout(SESSION_SECONDS):
                self.conversation = asyncio.create_task(self.run_conversation(samples(), play))
                await self.conversation
            writer.write(b"HTTP/1.1 204 No Content\r\nConnection: close\r\n\r\n")
            await writer.drain()
        finally:
            self.conversation = None
            self.active = False
            output.close()
            print("已停止传送音频。", flush=True)


async def serve(key, model):
    settings = json.loads((PAIR / "addresses.json").read_text(encoding="ascii"))
    host = str(local_address(settings["computer"]))
    peer = str(local_address(settings["speaker"]))

    async def call(samples, play):
        started = asyncio.get_running_loop().time()
        input_count = 0
        output_count = 0
        peak = 0

        async def input_audio():
            nonlocal input_count, peak
            async for data in samples:
                input_count += len(data)
                peak = max(peak, max(abs(sample[0]) for sample in struct.iter_unpack("<h", data)))
                if input_count % 64000 == 0:
                    print(f"音箱上行 {input_count / 32000:.1f} 秒，近 2 秒峰值 {peak}", flush=True)
                    peak = 0
                yield data

        async def output_audio(data):
            nonlocal output_count
            await play(data)
            if not output_count:
                print("已收到 Gemini 返回的首段语音。", flush=True)
            output_count += len(data)

        try:
            await converse(key, input_audio(), output_audio, model=model)
        finally:
            duration = asyncio.get_running_loop().time() - started
            print(f"用时 {duration:.1f} 秒，输入 {input_count} 字节，模型音频 {output_count} 字节。", flush=True)

    bridge = AudioBridge(peer, call)
    server = await asyncio.start_server(bridge.handle, host, PORT, ssl=tls_context(PAIR),
                                        ssl_handshake_timeout=8)
    print(f"等待配对音箱 {peer}。本地服务 {host}:{PORT}，模型 {model}。", flush=True)
    async with server:
        await server.serve_forever()


async def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=["test", "serve"])
    parser.add_argument("--model", default=DEFAULT_MODEL)
    args = parser.parse_args()
    key = os.environ.pop("GEMINI_API_KEY")
    if args.mode == "serve":
        await serve(key, args.model)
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
