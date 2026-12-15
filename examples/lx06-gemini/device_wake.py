"""Device-side wake configuration over the paired TLS connection."""

import asyncio
from hashlib import sha256
from pathlib import Path
import re
import time
from time import monotonic

from pypinyin import Style, lazy_pinyin
from pypinyin.contrib.tone_convert import to_finals_tone, to_initials

from install_asr import ROOT
from local_speech import normalized


MODES = frozenset(("live", "text", "both", "audio", "agent"))
STATES = frozenset(("idle", "loading", "local", "low", "failed", "pc"))
REQUIRED_ASSETS = frozenset(("lx06-kws", "ld-linux-armhf.so.3", "tokens.txt",
                             "encoder.onnx", "decoder.onnx", "joiner.onnx"))
FRESH_SECONDS = 40
RESOURCE_CACHE_SECONDS = 60
RECOVERY_SECONDS = 60
MIN_RAM_KIB = 180224
RECOVER_AVAIL_KIB = 90112
MAX_ASSET = 64 * 1024 * 1024
HEX = r"[0-9a-f]{64}"
NAME = r"[A-Za-z0-9][A-Za-z0-9_.+-]{0,99}"
STATUS = re.compile(r"/kws/status\?ram=(\d{1,10})&avail=(\d{1,10})&data=(\d{1,10})&state=([a-z]+)", re.ASCII)
ASSET = re.compile(r"/kws/asset/(" + NAME + r")", re.ASCII)
WORDS = re.compile(r"/kws/words/(" + HEX + r")", re.ASCII)
HIT = re.compile(r"/kws/hit/(" + HEX + r")/([a-z]+)", re.ASCII)


def keyword_payload(rules, vocabulary):
    """Build a complete device keyword list or fail with the offending rule."""
    routes = {}
    for rule in rules:
        word = normalized(rule.word)
        if len(word) < 3 or not all("\u4e00" <= char <= "\u9fff" for char in word):
            raise ValueError(f"音箱模型不支持唤醒词「{rule.word}」")
        tokens = []
        for sound in lazy_pinyin(word, style=Style.TONE):
            tokens.extend(token for token in (to_initials(sound, strict=False),
                                               to_finals_tone(sound, strict=False)) if token)
        if not tokens or not vocabulary.issuperset(tokens):
            raise ValueError(f"音箱词表缺少「{rule.word}」的发音")
        key = tuple(tokens)
        previous = routes.get(key)
        if previous and previous != rule.mode:
            raise ValueError(f"音箱上的同音词「{rule.word}」对应多个模式")
        routes[key] = rule.mode
    if not routes:
        raise ValueError("请添加音箱端支持的普通话唤醒词")
    lines = [" ".join(tokens) + " @" + mode for tokens, mode in routes.items()]
    if ("x", "iǎo", "ài", "t", "īng") in routes and ("x", "iǎo", "ài", "t", "íng") not in routes:
        lines.append("x iǎo ài t íng :1.2 @STOP")
    return ("\n".join(lines) + "\n").encode("utf-8"), frozenset(routes.values())


class DeviceWake:
    """Local inference configuration for the paired loudspeaker."""

    def __init__(self, studio, folder=ROOT.parent / "build" / "kws-arm" / "runtime"):
        self.studio = studio
        self.folder = Path(folder)
        self.state = "idle"
        self.assigned = "off"
        self.problem = ""
        self.ram = self.avail = self.data = None
        self.last_seen = None
        self._seen = None
        self._assignment = None
        self._asset_cache = None
        self.reset_failure()

    def status(self):
        online = self._seen is not None and monotonic() - self._seen <= FRESH_SECONDS
        return dict(state=self.state, assigned=self.assigned, ram=self.ram, avail=self.avail,
                    data=self.data, last_seen=self.last_seen, online=online, problem=self.problem)

    def _manifest(self):
        manifest = self.folder / "kws-manifest"
        files = {}
        for line in manifest.read_text(encoding="ascii").splitlines():
            digest, name = line.split()
            if not re.fullmatch(HEX, digest) or not re.fullmatch(NAME, name) or name in files or name == manifest.name:
                raise ValueError("无效的音箱资源清单")
            source = self.folder / name
            if source.is_symlink() or not source.is_file():
                raise ValueError("音箱资源缺失")
            files[name] = digest
        if not REQUIRED_ASSETS <= files.keys():
            raise ValueError("音箱资源不全")
        return files

    def _read_asset(self, name, expected):
        source = self.folder / name
        if source.is_symlink():
            raise ValueError("无效的音箱资源")
        with source.open("rb") as stream:
            data = stream.read(MAX_ASSET + 1)
        if len(data) > MAX_ASSET or sha256(data).hexdigest() != expected:
            raise ValueError("音箱资源校验失败")
        return data

    def _verified_resources(self):
        now = monotonic()
        manifest = self.folder / "kws-manifest"
        signature = manifest.stat().st_mtime_ns
        if self._asset_cache is not None:
            expires, previous, files, vocabulary = self._asset_cache
            if now < expires and signature == previous:
                return files, vocabulary
        files = self._manifest()
        vocabulary = frozenset()
        for name, digest in files.items():
            data = self._read_asset(name, digest)
            if name == "tokens.txt":
                vocabulary = frozenset(line.split()[0] for line in data.decode("utf-8").splitlines()
                                       if line.strip())
        self._asset_cache = now + RESOURCE_CACHE_SECONDS, signature, files, vocabulary
        return files, vocabulary

    def reset_failure(self):
        """Allow a fresh attempt after an actual boot report or configuration replacement."""
        self._blocked_settings = self.studio.settings
        self._failure = None
        self._retry_after = 0

    def _refresh(self):
        self._seen = monotonic()
        self.last_seen = time.strftime("%H:%M:%S")

    def _update(self, match):
        ram, avail, data, state = match.groups()
        self.ram, self.avail, self.data = int(ram), int(avail), int(data)
        self.state = state
        self._refresh()

    def _fallback(self, settings):
        return "pc" if settings.engine in ("auto", "pc") and self.studio.asr_ready else "off"

    async def _assign(self):
        settings = self.studio.settings
        settings_changed = settings is not self._blocked_settings
        if settings_changed:
            self.reset_failure()
        self.problem = ""
        if not settings.standby or getattr(getattr(self.studio, "profile", None), "armed", False):
            self.assigned = "off"
        elif settings.engine == "pc":
            self.assigned = self._fallback(settings)
        elif self._resources_blocked(settings_changed):
            self.assigned = self._fallback(settings)
        else:
            try:
                files, vocabulary = await asyncio.to_thread(self._verified_resources)
                payload, modes = keyword_payload(settings.rules, vocabulary)
            except FileNotFoundError:
                self.problem = "未准备音箱本地唤醒资源"
            except OSError:
                self.problem = "无法读取音箱本地唤醒资源"
            except ValueError as error:
                self.problem = str(error)
            else:
                if settings is self.studio.settings:
                    digest = sha256(payload).hexdigest()
                    self._assignment = settings, digest, payload, modes, files
                    self.assigned = "local"
                    return ("local-" + digest).encode("ascii")
            self.assigned = self._fallback(self.studio.settings) if self.studio.settings.standby else "off"
        self._assignment = None
        return self.assigned.encode("ascii")

    def _resources_blocked(self, settings_changed):
        if self.ram < MIN_RAM_KIB:
            self.state = "low"
            self.problem = "音箱总内存不足"
            return True
        if self.state == "failed" and not settings_changed:
            self._failure = "failed"
        if self._failure == "failed":
            self.state = "failed"
            self.problem = "音箱报告本地唤醒启动失败"
            return True
        now = monotonic()
        if self._failure != "low" and self.state == "low":
            self._failure = "low"
            self._retry_after = now + RECOVERY_SECONDS
        if self._failure == "low":
            if self.avail < RECOVER_AVAIL_KIB or now < self._retry_after:
                self.state = "low"
                self.problem = "音箱报告可用内存或存储空间不足"
                return True
            self._failure = None
        return False

    def _local_assignment(self):
        if not self.status()["online"] or not self._assignment or self.assigned != "local":
            return None
        if self._assignment[0] is not self.studio.settings or not self.studio.settings.standby:
            return None
        return self._assignment

    async def handle(self, path, writer):
        """Dispatch a GET after the bridge validates mTLS and the peer address."""
        try:
            target = path.decode("ascii")
        except UnicodeDecodeError:
            target = ""
        match = STATUS.fullmatch(target)
        if match is not None and match.group(4) in STATES:
            self._update(match)
            await self._reply(writer, 200, await self._assign())
            return
        match = ASSET.fullmatch(target)
        if match is not None:
            assignment = self._local_assignment()
            if assignment is None:
                await self._reply(writer, 409)
                return
            name = match.group(1)
            digest = assignment[4].get(name)
            if digest is None:
                await self._reply(writer, 404)
                return
            try:
                asset = await asyncio.to_thread(self._read_asset, name, digest)
            except (OSError, ValueError):
                self._asset_cache = None
                await self._reply(writer, 409)
                return
            if assignment[0] is not self.studio.settings or self.assigned != "local":
                await self._reply(writer, 409)
                return
            await self._reply(writer, 200, asset, b"application/octet-stream")
            if assignment[0] is self.studio.settings and self.assigned == "local":
                self._refresh()
            return
        match = WORDS.fullmatch(target)
        if match is not None:
            assignment = self._local_assignment()
            if assignment and match.group(1) == assignment[1]:
                await self._reply(writer, 200, assignment[2])
            else:
                await self._reply(writer, 409)
            return
        match = HIT.fullmatch(target)
        if match is not None and match.group(2) in MODES:
            digest, mode = match.groups()
            assignment = self._local_assignment()
            pending = self.studio.pending
            if (assignment and digest == assignment[1] and mode in assignment[3]
                    and not self.studio.active and not (pending and pending[1] > monotonic())):
                self.studio.pending = (mode, monotonic() + 10)
                await self._reply(writer, 200, b"ok")
            else:
                await self._reply(writer, 409)
            return
        await self._reply(writer, 404)

    @staticmethod
    async def _reply(writer, status, body=b"", mime=b"text/plain; charset=utf-8"):
        reason = {200: b"OK", 404: b"Not Found", 409: b"Conflict"}[status]
        writer.write(b"HTTP/1.1 %d %s\r\nContent-Type: %s\r\nContent-Length: %d\r\n"
                     b"Cache-Control: no-store\r\nConnection: close\r\n\r\n"
                     % (status, reason, mime, len(body)))
        view = memoryview(body)
        for start in range(0, len(body), 65536):
            writer.write(view[start:start + 65536])
            await writer.drain()
        await writer.drain()
