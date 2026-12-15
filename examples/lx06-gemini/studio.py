"""One paired speaker, a local recognizer and explicitly selected destinations."""
import asyncio
from collections import deque
from contextlib import suppress
import hashlib
import io
import json
import math
import secrets
import struct
import time
from typing import Literal
import wave

from pydantic import BaseModel, ConfigDict, Field, model_validator

from gemini_live import DEFAULT_MODEL, converse
from install_asr import ROOT
from integrations import Integration, request_reply, save_secret
from local_speech import Decoder, normalized, pronunciation
from keyword_audio import WakeDetector
from stop_word import StopDetector, is_stop_text, strip_stop
from personal_wake import PersonalWake
from device_wake import DeviceWake
import virtual_mic
from voice_actions import copy_text, synthesize_speech as synthesize, type_text

Mode = Literal["live", "text", "audio", "both", "agent"]
RETENTION = 600
CONTROLS = {"小爱同学", "小爱停", "开始双子对话", "结束双子对话",
            "小爱同学开始双子对话", "小爱同学结束双子对话"}


class Rule(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    word: str = Field(min_length=2, max_length=32)
    mode: Mode
    aliases: list[str] = Field(default_factory=list, max_length=8)


class Settings(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    mode: Literal["live", "text", "audio", "both", "agent", "gate"] = "live"
    standby: bool = False
    voice_wake: bool = True
    engine: Literal["pc", "auto", "device"] = "pc"
    rules: list[Rule] = Field(default_factory=lambda: [
        Rule(word="你好小智", mode="live"),
        Rule(word="开始听写", mode="text"),
        Rule(word="打开录音", mode="both"),
    ], max_length=20)
    destination: Literal["screen", "copy", "type"] = "screen"
    device: str = Field(default="", max_length=120)
    record: bool = False
    timeout: int = Field(default=90, ge=10, le=90)
    idle_timeout: int = Field(default=6, ge=0, le=90)
    voice: str = Field(default="", max_length=64)
    model: str = Field(default=DEFAULT_MODEL, min_length=1, max_length=100)
    instruction: str = Field(default="请用简洁、自然的中文回答用户的问题。", max_length=2000)
    speak: bool = True
    integration: Integration = Field(default_factory=Integration)

    @model_validator(mode="after")
    def validate_routes(self):
        words = [normalized(word) for rule in self.rules for word in (rule.word, *rule.aliases)]
        if any(not 2 <= len(word) <= 32 for word in words) or len(set(words)) != len(words):
            raise ValueError("唤醒词和别名需包含 2 至 32 个有效字，且不能重复")
        if CONTROLS.intersection(words) or {pronunciation(word) for word in words}.intersection(
                pronunciation(word) for word in CONTROLS):
            raise ValueError("请避开小爱同学和原有控制口令")
        if (self.standby or self.mode == "gate") and not words:
            raise ValueError("请至少添加一个唤醒词")
        modes = {self.mode} | {rule.mode for rule in self.rules}
        if "agent" in modes and not self.integration.url:
            raise ValueError("请先配置助手接口")
        if "agent" in modes and self.integration.kind == "chat" and not self.integration.model:
            raise ValueError("请填写兼容接口的模型名")
        return self


def wav_bytes(raw, rate=16000):
    stream = io.BytesIO()
    with wave.open(stream, "wb") as sound:
        sound.setparams((1, 2, rate, 0, "NONE", "NONE"))
        sound.writeframes(raw)
    return stream.getvalue()


def confirmation():
    return b"".join(struct.pack("<h", int(3800 * math.sin(i * math.pi / 12)
                                        * min(1, i / 120, (2400 - i) / 120)))
                    for i in range(2400))


class Studio:
    def __init__(self, key="", model=DEFAULT_MODEL, folder=ROOT):
        self.key = key
        self.file = folder / "voice.json"
        data = json.loads(self.file.read_bytes()) if self.file.exists() else {"model": model}
        self.key_id = data.pop("key_id", "")
        self.settings = Settings.model_validate(data)
        self.secret = self.secret_path(self.settings.integration, self.key_id)
        self.settings.integration.has_key = self.secret.exists()
        self.device_wake = DeviceWake(self)
        self.profile = PersonalWake(folder)
        self.asr_ready = True
        self.connected_port = True
        self.bind_error = ""
        self.active = ""
        self.problem = ""
        self.fallback = ""
        self.poll_time = None
        self.waking = False
        self.wake_decoder = None
        self.wake_expiry = None
        self.last_contact = None
        self.started = None
        self.level = 0
        self.partial = ""
        self.lines = deque(maxlen=150)
        self.recording = bytearray()
        self.expires = None
        self.listeners = set()
        self.pending = None
        self.pending_destination = None
        self.active_destination = None
        self.announce_queue = deque(maxlen=10)
        self.pending_announce = None
        self.active_announce = None
        self.trigger_event = asyncio.Event()
        self.manual_trigger = None
        self.task = None
        self.voice_stopped = False
        self.live_deadline = None
        self.live_segments = 0

    def secret_path(self, integration, key_id):
        binding = json.dumps([integration.kind, integration.url, key_id]).encode()
        return self.file.parent / ("agent-" + hashlib.sha256(binding).hexdigest() + ".dpapi")

    def save(self, data):
        if self.profile.armed or self.profile.preparing or self.active == "enroll":
            raise ValueError("请先完成或取消个人校准")
        settings = Settings.model_validate(data["settings"])
        if settings.device and settings.device not in virtual_mic.devices():
            raise ValueError("虚拟声卡不可用，请重新选择")
        changed = (settings.integration.url != self.settings.integration.url or
                   settings.integration.kind != self.settings.integration.kind)
        secret = data.get("secret")
        if secret is not None and (not isinstance(secret, str) or len(secret) > 4096):
            raise ValueError("密钥格式不正确")
        if self.active and (changed or secret is not None):
            raise ValueError("请先停止会话再更换接口或密钥")
        if secret and not settings.integration.url:
            raise ValueError("保存密钥前请填写接口地址")
        replace = secret is not None or changed
        key_id = (secrets.token_hex(16) if secret else "") if replace else self.key_id
        target = self.secret_path(settings.integration, key_id)
        if secret:
            save_secret(secret, target)
        settings.integration.has_key = target.exists()
        stage = self.file.with_suffix(".tmp")
        try:
            data = dict(settings.model_dump(), key_id=key_id)
            stage.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
            stage.replace(self.file)
        except OSError:
            if secret:
                target.unlink(missing_ok=True)
            raise
        old = self.secret
        self.secret, self.key_id = target, key_id
        self.settings = settings
        self.reset_wake()
        if old != target:
            old.unlink(missing_ok=True)
        self.pending = None
        return settings.model_dump()

    def clear(self):
        if self.expires:
            self.expires.cancel()
        self.recording.clear()
        self.lines.clear()
        self.partial = ""
        self.expires = None

    def status(self):
        now = time.monotonic()
        return dict(active=self.active, level=self.level, partial=self.partial, asr=self.asr_ready,
                    voice_stopped=self.voice_stopped, live_segments=self.live_segments,
                    profile=self.profile.status(self.settings.rules),
                    bridge=self.connected_port, bind_error=self.bind_error, device_wake=self.device_wake.status(),
                    last_contact=self.last_contact, problem=self.problem, fallback=self.fallback,
                    poll=self.poll_time is not None and now - self.poll_time < 40,
                    waking=self.waking, triggering=bool(self.manual_trigger and self.manual_trigger[2] > now),
                    trigger_mode=self.manual_trigger[0] if (self.manual_trigger and self.manual_trigger[2] > now) else "",
                    announcing=bool(self.active_announce),
                    lines=list(self.lines), recorded=len(self.recording),
                    gemini=bool(self.key), seconds=int(now - self.started) if self.active else 0)

    def stop(self):
        if self.task:
            self.task.cancel()

    def select(self, mode):
        if mode is None:
            self.pending = None
            self.pending_destination = None
            self.active_destination = None
            self.pending_announce = None
            self.active_announce = None
            return self.settings.mode
        hit, self.pending = self.pending, None
        dest, self.pending_destination = self.pending_destination, None
        ann, self.pending_announce = self.pending_announce, None
        if not hit or hit[0] != mode or hit[1] < time.monotonic() or not self.settings.standby:
            raise ValueError("没有匹配的待机口令")
        self.active_destination = dest
        self.active_announce = ann
        return mode

    def announce(self, text):
        if not isinstance(text, str) or not text.strip():
            raise ValueError("播报内容不能为空")
        clean = text.strip()[:300]
        self.lines.append({"role": "assistant", "text": clean})
        self.announce_queue.append(clean)
        online = (self.waking or self.device_wake.status()["online"]
                  or (self.poll_time is not None and time.monotonic() - self.poll_time < 40))
        if (not self.active and not self.profile.armed and self.settings.standby
                and self.settings.engine != "device" and online):
            self.manual_trigger = ("audio", None, time.monotonic() + 15)
            self.trigger_event.set()
            return {"queued": True, "triggered": True}
        return {"queued": True, "triggered": False}

    def trigger(self, mode="text", destination=None):
        if mode not in ("live", "text", "audio", "both", "agent"):
            raise ValueError("不支持的触发模式")
        if destination not in (None, "screen", "copy", "type"):
            raise ValueError("不支持的输出去向")
        if self.active:
            raise ValueError("当前已有进行中的会话")
        if self.profile.armed or self.profile.preparing:
            raise ValueError("请先完成或取消个人校准")
        if not self.settings.standby or self.settings.engine == "device":
            raise ValueError("免语音触发需要开启待机直唤并使用电脑识别模式")
        online = (self.waking or self.device_wake.status()["online"]
                  or (self.poll_time is not None and time.monotonic() - self.poll_time < 40))
        if not online:
            raise ValueError("未检测到在线音箱，请确认音箱已连网并处于待机状态")
        self.manual_trigger = (mode, destination, time.monotonic() + 15)
        self.trigger_event.set()
        return {"mode": mode, "destination": destination or self.settings.destination}

    def reset_wake(self):
        if self.wake_expiry is not None:
            self.wake_expiry.cancel()
            self.wake_expiry = None
        self.wake_decoder = None

    async def wait_word(self, frames, standby=False):
        settings = self.settings
        decoder = self.wake_decoder if standby else None
        self.reset_wake()
        if decoder is None:
            decoder = await asyncio.to_thread(WakeDetector, settings.rules, Decoder,
                                              require_endpoint=not standby,
                                              profile=self.profile.enabled(settings.rules) if standby else None)
        async for frame in frames:
            if standby and (settings is not self.settings or not settings.standby or self.active
                            or self.profile.armed):
                return
            result = await asyncio.to_thread(decoder.feed, frame)
            if result and result[1] and settings is self.settings:
                return result[1].mode
        if standby:
            # The LX06 rotates HTTP uploads every 15 seconds, independently
            # of speech. Only the recognizer can decide a phrase has ended.
            if settings is self.settings and settings.standby and not self.active and not self.profile.armed:
                self.wake_decoder = decoder
                self.wake_expiry = asyncio.get_running_loop().call_later(2, self.reset_wake)
            return
        result = await asyncio.to_thread(decoder.feed, b"", finish=True)
        if result and result[1]:
            return result[1].mode

    async def _drain(self, frames):
        settings = self.settings
        async for _ in frames:
            if settings is not self.settings or not settings.standby or self.active or self.profile.armed:
                return

    async def standby(self, frames):
        assignment = self.device_wake.status()
        if assignment["online"] and assignment["assigned"] != "pc":
            return
        if (not self.asr_ready or self.waking or not self.settings.standby or self.active or self.profile.armed
                or self.settings.engine == "device"):
            return
        self.waking = True
        try:
            if self.announce_queue and not self.manual_trigger:
                text = self.announce_queue.popleft()
                self.pending = ("audio", time.monotonic() + 10)
                self.pending_destination = None
                self.pending_announce = text
                return "audio"
            if self.manual_trigger and self.manual_trigger[2] > time.monotonic():
                mode, dest, _ = self.manual_trigger
                self.manual_trigger = None
                self.trigger_event.clear()
                self.pending = (mode, time.monotonic() + 10)
                self.pending_destination = dest
                if mode == "audio" and self.announce_queue:
                    self.pending_announce = self.announce_queue.popleft()
                return mode
            self.manual_trigger = None
            self.trigger_event.clear()
            async with asyncio.timeout(20):
                wait_coro = self.wait_word(frames, True) if self.settings.voice_wake else self._drain(frames)
                wait_task = asyncio.create_task(wait_coro)
                trig_task = asyncio.create_task(self.trigger_event.wait())
                done, pending = await asyncio.wait((wait_task, trig_task), return_when=asyncio.FIRST_COMPLETED)
                for task in pending:
                    task.cancel()
                await asyncio.gather(*pending, return_exceptions=True)
                if trig_task in done and self.manual_trigger and self.manual_trigger[2] > time.monotonic():
                    mode, dest, _ = self.manual_trigger
                    self.manual_trigger = None
                    self.trigger_event.clear()
                    if self.settings.standby and not self.active and not self.profile.armed:
                        self.pending = (mode, time.monotonic() + 10)
                        self.pending_destination = dest
                        if mode == "audio" and self.announce_queue:
                            self.pending_announce = self.announce_queue.popleft()
                        return mode
                    return None
                mode = wait_task.result() if wait_task in done and not wait_task.cancelled() else None
            if self.problem.startswith("待机识别中断 · "):
                self.problem = ""
            if mode and self.settings.standby and not self.active and not self.profile.armed:
                self.pending = (mode, time.monotonic() + 10)
                self.pending_destination = None
                return mode
        except Exception as error:
            self.problem = "待机识别中断 · " + type(error).__name__
        finally:
            self.waking = False

    async def run(self, frames, play, mode=None):
        settings = self.settings
        self.reset_wake()
        self.active = self.select(mode)
        if self.profile.armed:
            self.active = "enroll"
        self.started = time.monotonic()
        self.live_segments = 0
        self.problem = ""
        self.fallback = ""
        self.task = asyncio.current_task()
        self.voice_stopped = False
        self.clear()
        try:
            async with asyncio.timeout(88 if self.active == "enroll" else settings.timeout) as deadline:
                if self.active == "enroll":
                    await self.profile.collect(frames, play, settings.rules)
                    return
                if self.active_announce:
                    pcm = await asyncio.to_thread(synthesize, self.active_announce[:300])
                    await play(pcm)
                    await asyncio.sleep(len(pcm) / 48000 + 0.4)
                    self.voice_stopped = True
                    return
                frames = self.with_voice_stop(frames)
                if self.active == "gate":
                    route = await self.wait_word(frames)
                    if not route or self.voice_stopped:
                        return
                    self.active = route
                    await play(confirmation())
                    # Do not pass the 100 ms routing cue into the chosen mode.
                    for _ in range(5):
                        if await anext(frames, None) is None:
                            return
                if self.active == "live":
                    if settings.timeout == 90:
                        self.live_deadline = deadline
                        self.live_segments = 1
                    await self.live_or_local(self.meter(frames), play, settings)
                else:
                    await self.capture(self.meter(frames), play, settings)
        except TimeoutError:
            pass
        except Exception as error:
            self.problem = "会话中断 · " + type(error).__name__
            raise
        finally:
            self.live_deadline = None
            self.task = None
            self.active = ""
            self.active_destination = None
            self.active_announce = None
            self.level = 0
            self.partial = ""
            self.expires = asyncio.get_running_loop().call_later(RETENTION, self.clear)

    async def with_voice_stop(self, frames):
        """Keep the control audible even when a reply suppresses model input."""
        detector = await asyncio.to_thread(StopDetector)
        async for frame in frames:
            if await asyncio.to_thread(detector.feed, frame):
                self.voice_stopped = True
                return
            yield frame

    def local_only(self, reason):
        self.active = "text"
        self.fallback = reason
        self.problem = f"{reason}，本次转为本地听写，仅工作台显示。下次唤醒再尝试原服务。"

    async def live_or_local(self, frames, play, settings):
        # The SDK cancels its microphone sender when the cloud connection
        # closes. Keep the current read alive for the local decoder.
        pending = None
        output_failed = False
        unread = deque(maxlen=400)
        playback_until = 0

        async def microphone():
            nonlocal pending
            while True:
                if pending is None:
                    pending = asyncio.create_task(anext(frames, None))
                frame = await asyncio.shield(pending)
                pending = None
                if frame is None:
                    return
                if time.monotonic() >= playback_until:
                    unread.append(frame)
                yield frame

        async def output(pcm):
            nonlocal playback_until, output_failed
            try:
                await play(pcm)
            except Exception:
                output_failed = True
                raise
            unread.clear()
            playback_until = max(playback_until, time.monotonic()) + len(pcm) / 48000

        async def local_frames():
            while unread:
                yield unread.popleft()
            if pending is not None:
                frame = await pending
                if frame is not None and time.monotonic() >= playback_until:
                    yield frame
            async for frame in frames:
                if time.monotonic() >= playback_until:
                    yield frame

        try:
            if self.key:
                try:
                    await converse(self.key, microphone(), output, model=settings.model,
                                   voice=settings.voice, instruction=settings.instruction)
                    return
                except Exception as error:
                    if self.voice_stopped:
                        return
                    if output_failed or (pending is not None and pending.done() and pending.exception()):
                        raise
                    reason = "Gemini 连接超时" if isinstance(error, TimeoutError) else "Gemini 服务不可用"
            else:
                reason = "未读取到 Gemini 密钥"
            if not self.asr_ready:
                self.problem = reason + "，本地识别也不可用。请使用原厂小爱。"
                return
            self.local_only(reason)
            await self.capture(local_frames(), play, settings)
        finally:
            if pending is not None:
                pending.cancel()
                await asyncio.gather(pending, return_exceptions=True)

    async def meter(self, frames):
        async for frame in frames:
            self.level = round(100 * min(1, max(map(abs, memoryview(frame).cast("h"))) / 32768))
            yield frame

    def distribute(self, frame, virtual, record):
        if record and len(self.recording) + len(frame) <= 90 * 32000:
            self.recording.extend(frame)
        if virtual:
            try:
                if not virtual.write(frame.ljust(640, b"\0")):
                    self.problem = "虚拟麦克风缓存已满，部分声音未送达"
            except Exception as error:
                self.problem = "虚拟麦克风写入失败 · " + type(error).__name__
        for queue in self.listeners:
            if queue.full():
                queue.get_nowait()
            queue.put_nowait(frame)

    async def capture(self, frames, play, settings):
        audio = self.active in ("both", "audio")
        decoder = None
        if self.active != "audio":
            try:
                decoder = await asyncio.to_thread(Decoder)
            except (ImportError, OSError, RuntimeError, ValueError):
                if not audio:
                    raise
                self.active = "audio"
                self.problem = "本地识别不可用，本次仅输出已启用的音频。"
        history = []
        virtual = None
        if audio and settings.device:
            try:
                virtual = virtual_mic.VirtualMic(settings.device)
            except Exception as error:
                self.problem = "虚拟麦克风未连接 · " + type(error).__name__

        async def deliver(text):
            text = strip_stop(text)
            if self.voice_stopped and normalized(text) in {"想要停", "小二停", "小爱听", "小艾听"}:
                return
            if not normalized(text) or normalized(text) in CONTROLS:
                return
            self.lines.append({"role": "user", "text": text})
            dest = self.active_destination or settings.destination
            if self.active == "agent":
                try:
                    async with asyncio.timeout(16):
                        reply = await asyncio.to_thread(request_reply, settings.integration,
                                                        self.secret, history, text)
                except Exception:
                    self.local_only("外部助手请求失败")
                    return
                if reply:
                    history.extend([{"role": "user", "content": text},
                                    {"role": "assistant", "content": reply}])
                    del history[:-12]
                    self.lines.append({"role": "assistant", "text": reply})
                    if settings.speak:
                        try:
                            pcm = await asyncio.to_thread(synthesize, reply[:300])
                        except Exception:
                            self.local_only("本地语音合成失败")
                            return
                        await play(pcm)
                        await asyncio.sleep(len(pcm) / 48000 + 0.2)
            elif not self.fallback and dest != "screen":
                action = type_text if dest == "type" else copy_text
                try:
                    await asyncio.to_thread(action, text)
                except RuntimeError as error:
                    self.problem = f"桌面输入失败。{error}"
                except (OSError, ValueError):
                    self.problem = "桌面输入失败，请从工作台复制。"

        reply_task = None
        last_activity = time.monotonic()
        last_partial = ""
        peaks = deque(maxlen=60)
        try:
            async for frame in frames:
                now = time.monotonic()
                if audio:
                    self.distribute(frame, virtual, settings.record)
                if reply_task and reply_task.done():
                    reply_task.result()
                    reply_task = None
                if reply_task:
                    last_activity = now
                elif frame:
                    peak = max(map(abs, memoryview(frame[:len(frame) // 2 * 2]).cast("h")), default=0)
                    peaks.append(peak)
                    if len(peaks) >= 10 and peak > max(1200, sorted(peaks)[len(peaks) // 4] * 2.5):
                        last_activity = now
                if (settings.idle_timeout and self.active in ("text", "both", "agent") and not reply_task
                        and now - last_activity >= settings.idle_timeout):
                    if decoder and self.active != "agent":
                        tail, _ = await asyncio.to_thread(decoder.feed, b"", finish=True)
                        if normalized(tail):
                            await deliver(tail)
                    self.voice_stopped = True
                    return
                if not decoder or reply_task:
                    continue
                try:
                    result = await asyncio.to_thread(decoder.feed, frame)
                except (RuntimeError, ValueError, OSError):
                    if not audio:
                        raise
                    decoder = None
                    self.partial = ""
                    self.active = "audio"
                    self.problem = "听写中断，本次继续输出音频。"
                    continue
                if result:
                    text, final = result
                    if (text and text != last_partial) or (final and normalized(text)):
                        last_activity = now
                    last_partial = "" if final else text
                    self.partial = "" if final else text
                    if final and is_stop_text(text):
                        self.voice_stopped = True
                        if self.active != "agent":
                            await deliver(text)
                        return
                    if final and normalized(text):
                        if self.active == "agent":
                            reply_task = asyncio.create_task(deliver(text))
                        else:
                            await deliver(text)
            if decoder and self.active != "agent":
                text, _ = await asyncio.to_thread(decoder.feed, b"", finish=True)
                if normalized(text):
                    await deliver(text)
        finally:
            if virtual:
                virtual.close()
            if reply_task:
                reply_task.cancel()
                with suppress(asyncio.CancelledError):
                    await reply_task
