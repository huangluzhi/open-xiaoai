"""Loopback-only console. No cross-origin APIs or device control shell."""
import asyncio
from contextlib import suppress
from http import HTTPStatus
import json
from pathlib import Path
import re

import h11
from pydantic import ValidationError

from keyword_audio import test_audio
from studio import wav_bytes
from virtual_mic import devices
from voice_actions import synthesize, synthesize_speech

ASSETS = Path(__file__).resolve().parent / "panel"
STATIC = {
    b"/": ("index.html", "text/html; charset=utf-8"),
    b"/style.css": ("style.css", "text/css; charset=utf-8"),
    b"/app.js": ("app.js", "text/javascript; charset=utf-8"),
}
SECURITY = (
    b"Cache-Control: no-store\r\nConnection: close\r\n"
    b"X-Content-Type-Options: nosniff\r\nCross-Origin-Resource-Policy: same-origin\r\n"
    b"Content-Security-Policy: default-src 'self'; media-src 'self' blob:; "
    b"frame-ancestors 'none'; base-uri 'none'; form-action 'none'; object-src 'none'\r\n\r\n"
)


def respond(writer, status, payload, mime="application/json; charset=utf-8"):
    if not isinstance(payload, bytes):
        payload = json.dumps(payload, ensure_ascii=False).encode()
    headers = (f"HTTP/1.1 {status} {HTTPStatus(status).phrase}\r\n"
               f"Content-Type: {mime}\r\nContent-Length: {len(payload)}\r\n")
    writer.write(headers.encode() + SECURITY + payload)


class Dashboard:
    port = 4400

    def __init__(self, studio, speaker):
        self.studio = studio
        self.speaker = speaker
        self.testing = asyncio.Lock()

    async def handle(self, reader, writer):
        try:
            http = h11.Connection(h11.SERVER, max_incomplete_event_size=8192)
            data = bytearray()
            request = None
            async with asyncio.timeout(8):
                while True:
                    event = http.next_event()
                    if event is h11.NEED_DATA:
                        http.receive_data(await reader.read(16384))
                    elif isinstance(event, h11.Request):
                        request = event
                    elif isinstance(event, h11.Data):
                        data.extend(event.data)
                        if len(data) > 320000:
                            respond(writer, 413, {"error": "最长支持 10 秒测试音频"})
                            return
                    elif isinstance(event, h11.EndOfMessage):
                        break
                    else:
                        return
            headers = dict(request.headers)
            host = f"127.0.0.1:{self.port}".encode()
            if headers.get(b"host") != host or headers.get(b"origin", b"http://" + host) != b"http://" + host:
                respond(writer, 403, {"error": "请通过本机地址访问"})
                return
            path = request.target
            if path in STATIC and request.method == b"GET":
                name, mime = STATIC[path]
                respond(writer, 200, (ASSETS / name).read_bytes(), mime)
            elif headers.get(b"x-lx06") != b"1":
                respond(writer, 403, {"error": "需要本机请求头"})
            elif request.method == b"GET" and path == b"/api/pcm":
                await self.pcm(reader, writer)
            else:
                await self.api(request.method, path, data, writer)
        except ValidationError as error:
            info = error.errors(include_input=False)[0]
            respond(writer, 400, {"error": info["msg"].removeprefix("Value error, ")})
        except (KeyError, ValueError, TypeError, h11.RemoteProtocolError):
            respond(writer, 400, {"error": "配置或请求格式不正确，请检查填写的内容"})
        except (ConnectionError, TimeoutError):
            return
        except Exception as error:
            respond(writer, 500, {"error": "本地操作失败 · " + type(error).__name__})
        finally:
            with suppress(ConnectionError, TimeoutError):
                await asyncio.wait_for(writer.drain(), 2)
            writer.close()

    async def api(self, method, path, data, writer):
        studio = self.studio
        if method == b"GET" and path == b"/api/state":
            respond(writer, 200, studio.status())
        elif method == b"GET" and path == b"/api/config":
            respond(writer, 200, dict(settings=studio.settings.model_dump(),
                                      devices=devices(), speaker=self.speaker))
        elif method == b"GET" and path == b"/api/wav" and studio.recording:
            respond(writer, 200, wav_bytes(studio.recording), "audio/wav")
        elif method == b"POST" and path == b"/api/config":
            try:
                result = studio.save(json.loads(data))
            except ValidationError:
                raise
            except ValueError as error:
                respond(writer, 400, {"error": str(error)})
                return
            respond(writer, 200, result)
        elif method == b"POST" and path == b"/api/stop":
            studio.stop()
            respond(writer, 200, {})
        elif method == b"POST" and path == b"/api/trigger":
            payload = json.loads(data) if data else {}
            if not isinstance(payload, dict):
                raise ValueError("Invalid trigger payload")
            mode = payload.get("mode", "text")
            destination = payload.get("destination")
            toggle = bool(payload.get("toggle", False))
            if toggle and studio.active:
                same_mode = (studio.active == mode) or (mode == "text" and studio.active in ("text", "both"))
                if same_mode:
                    studio.stop()
                    respond(writer, 200, {"action": "stopped"})
                    return
                busy = {
                    "agent": "小爱帮运行中，暂不可用",
                    "live": "小爱聊对话中，暂不可用",
                    "audio": "音箱播报中，暂不可用" if studio.active_announce else "音频输入中，暂不可用",
                    "enroll": "个人校准中，暂不可用",
                }.get(studio.active, "其他模式运行中，暂不可用")
                respond(writer, 409, {"error": busy})
                return
            try:
                result = studio.trigger(mode, destination)
            except ValueError as error:
                message = str(error)
                status = 409 if ("进行中" in message or "校准" in message) else 400
                respond(writer, status, {"error": message})
                return
            respond(writer, 200, {"action": "triggered", **result})
        elif method == b"POST" and path == b"/api/announce":
            payload = json.loads(data) if data else {}
            if not isinstance(payload, dict):
                raise ValueError("Invalid announce payload")
            try:
                result = studio.announce(payload.get("text", ""))
            except ValueError as error:
                respond(writer, 400, {"error": str(error)})
                return
            respond(writer, 200, result)
        elif method == b"GET" and path == b"/api/tasks":
            from agent_bridge import TaskStore
            respond(writer, 200, {"tasks": TaskStore().list_tasks()})
        elif method == b"POST" and path == b"/api/tasks/clear":
            from agent_bridge import TaskStore
            respond(writer, 200, {"tasks": TaskStore().clear_finished()})
        elif method == b"POST" and path == b"/api/tasks/ask":
            from urllib.request import ProxyHandler, Request, build_opener
            from agent_bridge import BRIDGE_PORT
            from install_asr import ROOT
            from integrations import _dpapi
            payload = json.loads(data) if data else {}
            text = (payload.get("text", "") if isinstance(payload, dict) else "").strip()
            if not text:
                respond(writer, 400, {"error": "请输入指令内容"})
                return
            token_file = ROOT / "bridge-token.dpapi"
            token = _dpapi(token_file.read_bytes(), False).decode("ascii") if token_file.is_file() else ""

            def forward():
                headers = {"Content-Type": "application/json", "Accept": "application/json"}
                if token:
                    headers["Authorization"] = "Bearer " + token
                req = Request(
                    f"http://127.0.0.1:{BRIDGE_PORT}/webhook",
                    data=json.dumps({"text": text}, ensure_ascii=False).encode("utf-8"),
                    headers=headers,
                    method="POST",
                )
                opener = build_opener(ProxyHandler({}))
                with opener.open(req, timeout=12) as resp:
                    return json.loads(resp.read().decode("utf-8"))

            result = await asyncio.to_thread(forward)
            respond(writer, 200, result)
        elif method == b"POST" and path == b"/api/clear":
            studio.clear()
            respond(writer, 200, {})
        elif method == b"GET" and path == b"/api/profile/samples":
            respond(writer, 200, studio.profile.get_samples())
        elif method == b"GET" and (sample_match := re.fullmatch(rb"/api/profile/sample/(\d+)/(raw|cut)\.wav", path)):
            index = int(sample_match.group(1))
            cut = sample_match.group(2) == b"cut"
            try:
                wav = await asyncio.to_thread(studio.profile.sample_wav, index, cut)
            except FileNotFoundError:
                respond(writer, 404, {"error": "未找到样本录音"})
                return
            except ValueError as error:
                respond(writer, 400, {"error": str(error)})
                return
            respond(writer, 200, wav, "audio/wav")
        elif method == b"POST" and (trim_match := re.fullmatch(rb"/api/profile/sample/(\d+)/trim", path)):
            if studio.active or studio.profile.preparing:
                respond(writer, 409, {"error": "请先结束当前会话或等待准备完成"})
                return
            index = int(trim_match.group(1))
            payload = json.loads(data) if data else {}
            try:
                entry = await asyncio.to_thread(
                    studio.profile.trim_sample,
                    index,
                    payload.get("start_frame"),
                    payload.get("end_frame"),
                    bool(payload.get("reset", False)),
                )
            except FileNotFoundError:
                respond(writer, 404, {"error": "未找到样本录音"})
                return
            except ValueError as error:
                respond(writer, 400, {"error": str(error)})
                return
            respond(writer, 200, entry)
        elif method == b"POST" and path.startswith(b"/api/profile/"):
            action = path.removeprefix(b"/api/profile/").decode("ascii")
            if studio.active or studio.profile.preparing:
                respond(writer, 409, {"error": "请先结束当前会话或等待准备完成"})
                return
            try:
                if action == "arm":
                    payload = json.loads(data) if data else {}
                    debug = bool(payload.get("debug", False)) if isinstance(payload, dict) else False
                    await studio.profile.arm(studio, synthesize, debug=debug)
                elif action == "reevaluate":
                    status_data = await asyncio.to_thread(studio.profile.reevaluate, studio.settings.rules)
                    studio.pending = None
                    studio.reset_wake()
                    respond(writer, 200, status_data)
                    return
                elif action == "clear-debug":
                    studio.profile.clear_debug()
                else:
                    studio.profile.update(action, studio.settings.rules)
            except ValueError as error:
                respond(writer, 400, {"error": str(error)})
                return
            studio.pending = None
            studio.reset_wake()
            respond(writer, 200, studio.profile.status(studio.settings.rules))
        elif method == b"POST" and path in (b"/api/test", b"/api/say"):
            if self.testing.locked():
                respond(writer, 409, {"error": "请等待上一项测试结束"})
                return
            async with self.testing:
                if path == b"/api/test":
                    if not data or len(data) % 2:
                        raise ValueError("PCM16")
                    text, rule = await asyncio.to_thread(test_audio, data, studio.settings.rules)
                    respond(writer, 200, {"text": text, "mode": rule.mode if rule else "",
                                          "word": rule.word if rule else ""})
                else:
                    text = json.loads(data)["text"]
                    if not isinstance(text, str) or not 1 <= len(text.strip()) <= 160:
                        raise ValueError("Invalid preview")
                    raw = await asyncio.to_thread(synthesize_speech, text)
                    respond(writer, 200, wav_bytes(raw, 24000), "audio/wav")
        else:
            respond(writer, 404, {"error": "未找到内容"})

    async def pcm(self, reader, writer):
        queue = asyncio.Queue(maxsize=50)
        self.studio.listeners.add(queue)
        disconnected = asyncio.create_task(reader.read(1))
        try:
            writer.write(b"HTTP/1.1 200 OK\r\nContent-Type: audio/pcm;rate=16000\r\n" + SECURITY)
            await writer.drain()
            while not disconnected.done():
                pending = asyncio.create_task(queue.get())
                done, _ = await asyncio.wait((pending, disconnected), return_when=asyncio.FIRST_COMPLETED)
                if disconnected in done:
                    pending.cancel()
                    return
                writer.write(pending.result())
                await asyncio.wait_for(writer.drain(), 3)
        finally:
            self.studio.listeners.discard(queue)
            disconnected.cancel()
            await asyncio.gather(disconnected, return_exceptions=True)
