"""Linux/WSL loopback test of the speaker voice-session shell script."""

import asyncio
from contextlib import suppress
from hashlib import sha256
import json
import os
from pathlib import Path
import shlex
import signal
import ssl
import struct
import subprocess
import tempfile
import unittest


SOURCE = Path(__file__).resolve().parent / "speaker"
HOST = "127.0.0.1"
CAPTURE = struct.pack("<320i", *([0x100, -0x100] * 160))
REPLY = struct.pack("<480h", *([10, -10] * 240))
MOCK_AUDIO = """#!/usr/bin/python3
import os
from pathlib import Path
import sys
import time

role = Path(sys.argv[0]).name
if role == "aplay":
    role = "playback" if sys.argv[-1] == "-" else Path(sys.argv[-1]).stem
with open(os.environ["EVENTS"], "a") as log:
    print(role, os.getpid(), file=log)
if role == "curl":
    os.execv("/usr/bin/curl", ["curl", *sys.argv[1:]])
elif role == "assistant":
    assert sys.argv[1:] == ["restart"]
    # The factory voice service can replace its log during a restart.
    log = Path(os.environ["INSTRUCTIONS"])
    log.unlink()
    log.touch()
elif role == "arecord":
    assert "-D" in sys.argv and sys.argv[sys.argv.index("-D") + 1] == "noop"
    assert "S32_LE" in sys.argv and "16000" in sys.argv
    duration = int(sys.argv[sys.argv.index("-d") + 1]) if "-d" in sys.argv else 90
    until = time.monotonic() + duration
    while time.monotonic() < until:
        os.write(1, Path(os.environ["CAPTURE"]).read_bytes())
        time.sleep(0.020)
elif role == "playback":
    assert "S16_LE" in sys.argv and "24000" in sys.argv
    reply = sys.stdin.buffer.read(960)
    Path(os.environ["REPLY"]).write_bytes(reply)
    while sys.stdin.buffer.read(4096):
        pass
"""


def certificates(folder):
    def openssl(*args):
        subprocess.run(
            ["/usr/bin/openssl", *args], cwd=folder, check=True,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        )

    openssl("req", "-new", "-x509", "-newkey", "rsa:2048", "-nodes",
            "-days", "1", "-subj", "/CN=Loopback Test CA", "-keyout", "ca.key", "-out", "ca.pem")
    for name, purpose in (("computer", "serverAuth"), ("speaker", "clientAuth")):
        openssl("req", "-new", "-newkey", "rsa:2048", "-nodes", "-subj", f"/CN={name}",
                "-keyout", f"{name}.key", "-out", f"{name}.csr")
        (folder / f"{name}.ext").write_text(
            f"basicConstraints=CA:FALSE\nextendedKeyUsage={purpose}\nsubjectAltName=IP:{HOST}\n",
            encoding="ascii",
        )
        openssl("x509", "-req", "-in", f"{name}.csr", "-CA", "ca.pem", "-CAkey", "ca.key",
                "-CAcreateserial", "-days", "1", "-out", f"{name}.pem", "-extfile", f"{name}.ext")


@unittest.skipUnless(
    os.name == "posix" and Path("/proc/self").exists()
    and Path("/usr/bin/curl").is_file() and Path("/usr/bin/openssl").is_file(),
    "requires Linux or WSL with curl and OpenSSL",
)
class SpeakerLoopbackTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        temp = tempfile.TemporaryDirectory(prefix="speaker-test-")
        self.addCleanup(temp.cleanup)
        self.folder = Path(temp.name)
        subprocess.run([
            "gcc", "-O2", "-std=c11", "-Werror", "-Wall", "-Wextra",
            str(Path(__file__).resolve().parent / "speaker/events.c"),
            "-o", str(self.folder / "lx06-events"),
        ], check=True)
        self.events = self.folder / "events"
        self.reply = self.folder / "reply.pcm"
        self.instructions = self.folder / "instructions.log"
        self.capture = self.folder / "capture.pcm"
        self.capture.write_bytes(CAPTURE)
        self.requests = []
        self.wake_enabled = False
        self.wake_mode = None
        self.device_plan = "off"
        self.device_words = b"test keyword bundle"
        self.device_digest = sha256(self.device_words).hexdigest()
        self.device_ack = b"ok"
        self.device_bad_asset = False
        # The listener can issue a status GET before asyncSetUp returns.
        self.device_ram = 125000 if self._testMethodName.startswith("test_device_low_resources") else 256000
        self.device_assets = {
            "ld-linux-armhf.so.3": b'#!/bin/sh\nshift 2\nexec "$@"\n',
            "lx06-kws": (
                b"#!/usr/bin/python3\n"
                b"import os, sys, time\nfrom pathlib import Path\n"
                b"with open(os.environ['EVENTS'], 'a') as log: print('detector', os.getpid(), file=log)\n"
                b"assert Path(sys.argv[1]).read_bytes() == b'test keyword bundle'\n"
                b"behavior = Path(os.environ['HOME']) / 'beat-behavior'\n"
                b"count = 0\n"
                b"while sys.stdin.buffer.read(1280):\n"
                b"    count += 1\n"
                b"    mode = behavior.read_text().strip() if behavior.exists() else 'ok'\n"
                b"    if mode != 'none' and (count == 1 or (mode == 'ok' and count % 25 == 0)):\n"
                b"        Path('.beat').write_text(str(count) + '\\n')\n"
                b"    hit = Path(os.environ['HOME']) / 'hit'\n"
                b"    if hit.exists(): print(hit.read_text().strip(), flush=True); sys.exit()\n"
            ),
        }
        self.wake_upload = bytearray()
        self.upload = bytearray()
        self.connections = set()
        self.server_errors = []
        await asyncio.to_thread(certificates, self.folder)
        tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        tls.minimum_version = tls.maximum_version = ssl.TLSVersion.TLSv1_2
        tls.load_cert_chain(self.folder / "computer.pem", self.folder / "computer.key")
        tls.load_verify_locations(cafile=str(self.folder / "ca.pem"))
        tls.verify_mode = ssl.CERT_REQUIRED
        self.listener = await asyncio.start_server(self.http, HOST, 0, ssl=tls)
        self.addAsyncCleanup(self.close_listener)
        port = self.listener.sockets[0].getsockname()[1]

        # Replace only deployment paths and the LAN endpoint in this temporary copy.
        script = (SOURCE / "voice-session.sh").read_text(encoding="utf-8").splitlines()
        overrides = {
            "assets": str(self.folder),
            "instructions": str(self.instructions),
            "server": f"https://{HOST}:{port}",
            "assistant": str(self.folder / "bin" / "assistant"),
        }
        if self._testMethodName.startswith("test_standby"):
            overrides["wake_interval"] = "3"
        if self._testMethodName.startswith("test_device"):
            overrides["wake_interval"] = "2"
            library = (SOURCE / "local-wake.sh").read_text(encoding="utf-8")
            resource_mock = (
                'kws_resources() {\n'
                '    kws_ram=$(cat "$assets/mock-ram")\n'
                '    kws_available=160000\n'
                '    kws_data=128000\n'
                '    kws_tmp=96000\n'
                '}\n\n'
            )
            start = library.index("kws_resources() {")
            end = library.index("kws_status() {", start)
            library = library[:start] + resource_mock + library[end:]
            library = library.replace("kws_refresh=15", "kws_refresh=2")
            library = library.replace("kws_start_timeout=18", "kws_start_timeout=3")
            library = library.replace("kws_beat_timeout=10", "kws_beat_timeout=3")
            (self.folder / "local-wake.sh").write_text(library)
            (self.folder / "mock-ram").write_text(str(self.device_ram))
            manifest = "".join(f"{sha256(body).hexdigest()}  {name}\n"
                               for name, body in self.device_assets.items())
            (self.folder / "kws-manifest").write_text(manifest)
        for index, line in enumerate(script):
            name = line.partition("=")[0]
            if name in overrides:
                script[index] = f"{name}={shlex.quote(overrides.pop(name))}"
            elif "/tmp/lx06-call.XXXXXX" in line:
                script[index] = line.replace("/tmp/lx06-call.XXXXXX", str(self.folder / "call.XXXXXX"))
            elif "/tmp/lx06-control.XXXXXX" in line:
                script[index] = line.replace("/tmp/lx06-control.XXXXXX", str(self.folder / "control.XXXXXX"))
            elif line.strip() == "sleep 45":
                script[index] = "    sleep 0.1"
        self.assertEqual(overrides, {})
        script_copy = self.folder / "voice-session.sh"
        script_copy.write_text("\n".join(script) + "\n", encoding="utf-8")
        config = (SOURCE / "local.curl").read_text(encoding="utf-8")
        (self.folder / "local.curl").write_text(
            config.replace("/usr/share/lx06-live", str(self.folder)), encoding="utf-8",
        )

        mock_directory = self.folder / "bin"
        mock_directory.mkdir()
        for binary in ("aplay", "arecord", "curl", "assistant"):
            path = mock_directory / binary
            path.write_text(MOCK_AUDIO, encoding="utf-8")
            path.chmod(0o700)
        env = {
            "PATH": f"{mock_directory}:/usr/bin:/bin",
            "EVENTS": str(self.events),
            "INSTRUCTIONS": str(self.instructions),
            "CAPTURE": str(self.capture),
            "REPLY": str(self.reply),
            "HOME": str(self.folder),
            "LC_ALL": "C.UTF-8",
        }
        self.write_event("RecognizeResult", True, "开始双子对话")
        shell = ["/usr/bin/busybox", "ash"] if Path("/usr/bin/busybox").is_file() else ["/bin/sh"]
        with (self.folder / "stderr.log").open("wb") as errors:
            self.script = await asyncio.create_subprocess_exec(
                *shell, str(script_copy), env=env, stderr=errors,
                stdout=subprocess.DEVNULL, start_new_session=True,
            )
        self.addAsyncCleanup(self.stop_script)

    async def stop_script(self):
        with suppress(ProcessLookupError):
            os.killpg(self.script.pid, signal.SIGTERM)
        try:
            await asyncio.wait_for(self.script.wait(), 3)
        except asyncio.TimeoutError:
            with suppress(ProcessLookupError):
                os.killpg(self.script.pid, signal.SIGKILL)
            await self.script.wait()

    async def close_listener(self):
        self.listener.close()
        for writer in list(self.connections):
            writer.close()
        await self.listener.wait_closed()

    async def http(self, reader, writer):
        self.connections.add(writer)
        try:
            ssl_object = writer.get_extra_info("ssl_object")
            self.assertEqual(ssl_object.version(), "TLSv1.2")
            self.assertIn((("commonName", "speaker"),), ssl_object.getpeercert()["subject"])
            header = await reader.readuntil(b"\r\n\r\n")
            method, route, version = header.split(b"\r\n", 1)[0].split()
            self.assertEqual(version, b"HTTP/1.1")
            self.requests.append((method, route))
            if method == b"GET" and route == b"/boot/ready":
                writer.write(b"HTTP/1.1 204 No Content\r\nConnection: close\r\n\r\n")
                await writer.drain()
            elif method == b"GET" and route.startswith(b"/kws/"):
                response = b""
                if route.startswith(b"/kws/status?"):
                    response = self.device_plan.encode()
                    if response == b"local":
                        response += b"-" + self.device_digest.encode()
                elif route.startswith(b"/kws/asset/"):
                    response = self.device_assets[route.rsplit(b"/", 1)[1].decode()]
                    if self.device_bad_asset:
                        response = b"corrupt asset"
                elif route == f"/kws/words/{self.device_digest}".encode():
                    response = self.device_words
                elif route == f"/kws/hit/{self.device_digest}/text".encode():
                    response = self.device_ack
                else:
                    self.fail(f"Unexpected local keyword request {route!r}")
                writer.write(b"HTTP/1.1 200 OK\r\nConnection: close\r\nContent-Length: "
                             + str(len(response)).encode() + b"\r\n\r\n" + response)
                await writer.drain()
            elif method == b"GET" and route == b"/audio/out":
                writer.write(b"HTTP/1.1 200 OK\r\nConnection: close\r\n\r\n" + REPLY)
                await writer.drain()
                await reader.read()
            elif method == b"PUT" and route in {b"/audio/in", b"/audio/in?mode=text"}:
                self.assertIn(b"transfer-encoding: chunked", header.lower())
                while size := int((await reader.readuntil(b"\r\n")).strip(), 16):
                    payload = await reader.readexactly(size)
                    if len(self.upload) < len(CAPTURE):
                        self.upload.extend(payload[:len(CAPTURE) - len(self.upload)])
                    self.assertEqual(await reader.readexactly(2), b"\r\n")
                writer.write(b"HTTP/1.1 204 No Content\r\nConnection: close\r\n\r\n")
                await writer.drain()
            elif method == b"GET" and route == b"/wake/enabled":
                if self.wake_enabled:
                    writer.write(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\nConnection: close\r\n\r\non")
                else:
                    writer.write(b"HTTP/1.1 204 No Content\r\nConnection: close\r\n\r\n")
                await writer.drain()
            elif method == b"PUT" and route == b"/wake/in":
                self.assertIn(b"transfer-encoding: chunked", header.lower())
                self.assertNotIn(b"expect:", header.lower())
                while size := int((await reader.readuntil(b"\r\n")).strip(), 16):
                    payload = await reader.readexactly(size)
                    self.assertEqual(await reader.readexactly(2), b"\r\n")
                    if len(self.wake_upload) < len(CAPTURE):
                        self.wake_upload.extend(payload[:len(CAPTURE) - len(self.wake_upload)])
                    if self.wake_mode is not None:
                        mode = self.wake_mode.encode("ascii")
                        writer.write(b"HTTP/1.1 200 OK\r\nConnection: close\r\nContent-Length: "
                                     + str(len(mode)).encode("ascii") + b"\r\n\r\n" + mode)
                        await writer.drain()
                        # Reply while capture is still running. The speaker
                        # must close the capture promptly and start its call.
                        await reader.read()
                        break
                else:
                    writer.write(b"HTTP/1.1 204 No Content\r\nConnection: close\r\n\r\n")
                    await writer.drain()
            else:
                self.fail(f"Unexpected request {method!r} {route!r}")
        except (asyncio.IncompleteReadError, ConnectionError):
            pass
        except Exception as error:
            self.server_errors.append(error)
        finally:
            self.connections.discard(writer)
            writer.close()
            with suppress(ConnectionError):
                await writer.wait_closed()

    def write_event(self, name, final, text):
        with self.instructions.open("a", encoding="utf-8") as log:
            print(json.dumps({"event": name, "is_final": final, "text": text}, ensure_ascii=False),
                  file=log)

    def log(self):
        if self.events.exists():
            return [line.split() for line in self.events.read_text().splitlines()]
        return []

    async def wait_until(self, predicate):
        async def poll():
            while not predicate():
                if self.server_errors:
                    raise self.server_errors[0]
                if self.script.returncode is not None:
                    self.fail((self.folder / "stderr.log").read_text(errors="replace"))
                await asyncio.sleep(0.025)

        try:
            await asyncio.wait_for(poll(), 7)
        except asyncio.TimeoutError:
            errors = (self.folder / "stderr.log").read_text(errors="replace")
            self.fail(f"Timed out; requests={self.requests}; events={self.log()}; stderr={errors}")

    async def test_explicit_start_stop_and_mtls_audio(self):
        await asyncio.sleep(1.25)
        self.write_event("RecognizeResult", False, "开始双子对话")
        self.write_event("OtherEvent", True, "开始双子对话")
        self.write_event("RecognizeResult", True, "天气怎么样")
        self.write_event("RecognizeResult", True, "我想开始双子对话")
        await asyncio.sleep(1.25)
        self.assertEqual(self.requests, [(b"GET", b"/boot/ready")])
        self.assertEqual([role for role, _ in self.log()], ["curl"])
        self.requests.clear()

        self.write_event("RecognizeResult", True, "开始双子对话。")
        await self.wait_until(lambda: self.reply.exists() and len(self.upload) == len(CAPTURE))
        self.assertEqual(self.requests, [(b"GET", b"/audio/out"), (b"PUT", b"/audio/in")])
        self.assertEqual(self.reply.read_bytes(), REPLY)
        self.assertEqual(self.upload, CAPTURE)
        roles = [role for role, _ in self.log()]
        self.assertIn("open", roles)
        self.assertLess(roles.index("assistant"), roles.index("open"))
        self.assertLess(roles.index("open"), roles.index("arecord"))

        self.write_event("RecognizeResult", True, "开始双子对话")
        self.write_event("RecognizeResult", False, "结束双子对话")
        await asyncio.sleep(1.25)
        self.assertEqual(len(self.requests), 2)
        self.assertNotIn("close", [role for role, _ in self.log()])

        self.write_event("RecognizeResult", True, "结束双子对话！")
        await self.wait_until(lambda: "close" in [role for role, _ in self.log()])
        await self.wait_until(lambda: not self.connections)
        self.assertFalse(list(self.folder.glob("call.*")))
        for role, pid in self.log():
            if role in {"playback", "arecord", "curl"}:
                self.assertFalse(Path(f"/proc/{pid}").exists(), f"{role} process {pid} still exists")
        self.assertEqual(self.script.returncode, None)
        self.assertEqual(self.server_errors, [])

    async def test_commands_preempt_only_the_two_native_replies(self):
        await self.wait_until(lambda: self.requests == [(b"GET", b"/boot/ready")])
        self.write_event("RecognizeResult", True, "现在几点")
        self.write_event("RecognizeResult", True, "一加一等于几")
        self.write_event("RecognizeResult", True, "请解释结束双子对话这句话")
        await asyncio.sleep(0.3)
        self.assertEqual([role for role, _ in self.log()], ["curl"])

        def count(role):
            return sum(1 for name, _ in self.log() if name == role)

        for turn in (1, 2):
            started = asyncio.get_running_loop().time()
            self.write_event("RecognizeResult", True, "开始双子对话")
            await self.wait_until(lambda: count("assistant") == 2 * turn - 1)
            self.assertLess(asyncio.get_running_loop().time() - started, 0.4)
            await self.wait_until(lambda: count("arecord") == turn)
            self.write_event("RecognizeResult", False, "结束双子对话")
            await asyncio.sleep(0.15)
            self.assertEqual(count("close"), turn - 1)
            stopped = asyncio.get_running_loop().time()
            self.write_event("RecognizeResult", True, "结束双子对话")
            await self.wait_until(lambda: count("assistant") == 2 * turn and count("close") == turn)
            self.assertLess(asyncio.get_running_loop().time() - stopped, 0.7)
            await self.wait_until(lambda: not self.connections)
            await asyncio.sleep(1.15)
        self.assertEqual(count("open"), 2)
        self.assertEqual(count("close"), 2)
        self.assertEqual(count("assistant"), 4)
        self.assertEqual(self.server_errors, [])

    async def test_truncate_then_replace_with_fragmented_command(self):
        await self.wait_until(lambda: self.requests == [(b"GET", b"/boot/ready")])
        self.instructions.write_bytes(b"")
        await asyncio.sleep(1.2)
        self.write_event("RecognizeResult", True, "开始双子对话")
        await self.wait_until(lambda: self.reply.exists())
        self.instructions.rename(self.folder / "old.log")
        self.instructions.write_text('{"event":"Recognize', encoding="utf-8")
        await asyncio.sleep(1.3)
        self.assertNotIn("close", [role for role, _ in self.log()])
        with self.instructions.open("a", encoding="utf-8") as log:
            log.write('Result","is_final":true,"text":"结束双子对话"}\n')
        await self.wait_until(lambda: "close" in [role for role, _ in self.log()])
        self.assertEqual([role for role, _ in self.log()].count("assistant"), 2)
        self.assertEqual(self.server_errors, [])

    async def test_standby_disabled_then_early_hit(self):
        await self.wait_until(lambda: (b"GET", b"/wake/enabled") in self.requests)
        self.assertEqual([role for role, _ in self.log() if role == "arecord"], [])
        self.assertNotIn((b"PUT", b"/wake/in"), self.requests)
        self.wake_enabled = True
        self.wake_mode = "text"
        await self.wait_until(lambda: self.wake_upload == CAPTURE)
        wake_started = asyncio.get_running_loop().time()
        await self.wait_until(lambda: (b"PUT", b"/audio/in?mode=text") in self.requests)
        self.assertLess(asyncio.get_running_loop().time() - wake_started, 1.5)
        self.assertEqual(self.requests[-3:], [
            (b"PUT", b"/wake/in"), (b"GET", b"/audio/out"), (b"PUT", b"/audio/in?mode=text"),
        ])
        capture_pids = [pid for role, pid in self.log() if role == "arecord"]
        self.assertEqual(len(capture_pids), 2)
        self.assertFalse(Path(f"/proc/{capture_pids[0]}").exists())
        self.assertNotIn("assistant", [role for role, _ in self.log()])
        self.wake_enabled = False
        self.write_event("RecognizeResult", True, "结束双子对话")
        await self.wait_until(lambda: "close" in [role for role, _ in self.log()])
        await self.wait_until(lambda: self.requests.count((b"GET", b"/wake/enabled")) == 3)
        self.assertEqual(self.requests.count((b"PUT", b"/wake/in")), 1)
        self.assertEqual(self.server_errors, [])

    async def test_standby_native_call_preempts_capture(self):
        self.wake_enabled = True
        await self.wait_until(lambda: self.wake_upload == CAPTURE)
        self.write_event("RecognizeResult", True, "开始双子对话")
        await self.wait_until(lambda: len(self.upload) == len(CAPTURE))
        self.assertIn((b"PUT", b"/audio/in"), self.requests)
        capture_pids = [pid for role, pid in self.log() if role == "arecord"]
        self.assertEqual(len(capture_pids), 2)
        self.assertFalse(Path(f"/proc/{capture_pids[0]}").exists())
        self.assertEqual(self.server_errors, [])

    async def test_device_local_hit_releases_capture_and_starts_one_call(self):
        await self.wait_until(lambda: any(b"state=idle" in route for _, route in self.requests))
        self.assertNotIn("arecord", [role for role, _ in self.log()])
        self.device_plan = "local"
        await self.wait_until(lambda: any(role == "detector" for role, _ in self.log()))
        local_pids = [pid for role, pid in self.log() if role in {"detector", "arecord"}]
        (self.folder / "hit").write_text("text")
        await self.wait_until(lambda: (b"PUT", b"/audio/in?mode=text") in self.requests)
        self.assertIn((b"GET", f"/kws/hit/{self.device_digest}/text".encode()), self.requests)
        self.assertEqual(self.requests.count((b"GET", b"/audio/out")), 1)
        self.assertNotIn((b"PUT", b"/wake/in"), self.requests)
        self.assertNotIn((b"GET", b"/wake/enabled"), self.requests)
        self.assertEqual(len(local_pids), 2)
        for pid in local_pids:
            self.assertFalse(Path(f"/proc/{pid}").exists())
        self.device_plan = "off"
        self.write_event("RecognizeResult", True, "结束双子对话")
        await self.wait_until(lambda: any(role == "close" for role, _ in self.log()))

    async def test_device_revoked_and_denied_local_hit_upload_nothing(self):
        self.device_ack = b"no"
        self.device_plan = "local"
        await self.wait_until(lambda: any(role == "detector" for role, _ in self.log()))
        (self.folder / "hit").write_text("text")
        await self.wait_until(lambda: any(b"/kws/hit/" in route for _, route in self.requests))
        (self.folder / "hit").unlink()
        await self.wait_until(lambda: [role for role, _ in self.log()].count("detector") == 2)
        self.device_plan = "off"
        await self.wait_until(lambda: any(b"state=local" in route for _, route in self.requests))
        local_pids = [pid for role, pid in self.log() if role in {"detector", "arecord"}]
        await self.wait_until(lambda: all(not Path(f"/proc/{pid}").exists() for pid in local_pids))
        self.assertNotIn((b"GET", b"/audio/out"), self.requests)
        self.assertNotIn((b"PUT", b"/wake/in"), self.requests)

    async def test_device_low_resources_only_upload_after_explicit_pc_response(self):
        self.device_plan = "local"
        await self.wait_until(lambda: any(b"state=low" in route for _, route in self.requests))
        self.assertNotIn("arecord", [role for role, _ in self.log()])
        self.device_plan = "pc"
        await self.wait_until(lambda: self.wake_upload == CAPTURE)
        self.assertNotIn("detector", [role for role, _ in self.log()])

    async def test_device_refuses_tampered_assets_before_capture(self):
        self.device_bad_asset = True
        self.device_plan = "local"
        await self.wait_until(lambda: any(b"state=failed" in route for _, route in self.requests))
        self.assertNotIn("detector", [role for role, _ in self.log()])
        self.assertNotIn("arecord", [role for role, _ in self.log()])
        self.assertNotIn((b"PUT", b"/wake/in"), self.requests)

    async def test_device_factory_call_preempts_local_microphone(self):
        self.device_plan = "local"
        await self.wait_until(lambda: any(role == "detector" for role, _ in self.log()))
        local_pids = [pid for role, pid in self.log() if role in {"detector", "arecord"}]
        self.write_event("RecognizeResult", True, "开始双子对话")
        await self.wait_until(lambda: self.upload == CAPTURE)
        self.assertIn((b"PUT", b"/audio/in"), self.requests)
        for pid in local_pids:
            self.assertFalse(Path(f"/proc/{pid}").exists())
        self.assertNotIn((b"PUT", b"/wake/in"), self.requests)

    async def test_device_without_first_heartbeat_never_reports_local(self):
        (self.folder / "beat-behavior").write_text("none")
        self.device_plan = "local"
        await self.wait_until(lambda: any(role == "detector" for role, _ in self.log()))
        await self.wait_until(lambda: not any((folder / "kws").exists()
                                              for folder in self.folder.glob("control.*")))
        self.device_plan = "off"
        await self.wait_until(lambda: any(b"state=failed" in route for _, route in self.requests))
        self.assertFalse(any(b"state=local" in route for _, route in self.requests))

    async def test_device_stalled_heartbeat_releases_cache_and_reports_failed(self):
        (self.folder / "beat-behavior").write_text("stall")
        self.device_plan = "local"
        await self.wait_until(lambda: any(b"state=local" in route for _, route in self.requests))
        await self.wait_until(lambda: not any((folder / "kws").exists()
                                              for folder in self.folder.glob("control.*")))
        self.device_plan = "off"
        await self.wait_until(lambda: any(b"state=failed" in route for _, route in self.requests))
        self.assertNotIn((b"PUT", b"/wake/in"), self.requests)


if __name__ == "__main__":
    unittest.main()
