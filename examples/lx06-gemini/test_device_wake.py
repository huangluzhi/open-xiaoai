"""Loopback-free tests of device wake assignments and asset authorization."""

from hashlib import sha256
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from device_wake import DeviceWake, FRESH_SECONDS, keyword_payload


class Writer:
    def __init__(self):
        self.data = bytearray()

    def write(self, value):
        self.data.extend(value)

    async def drain(self):
        pass


class DeviceWakeTest(unittest.IsolatedAsyncioTestCase):
    TEST_STATUS = b"/kws/status?ram=262144&avail=90000&data=30000&state="

    def setUp(self):
        self.folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        files = {
            "lx06-kws": b"fixture binary",
            "ld-linux-armhf.so.3": b"fixture loader",
            "libstdc++.so.6": b"fixture runtime",
            "tokens.txt": "x 0\niǎo 1\nài 2\nl 3\niáo 4\nj 5\nì 6\nt 7\nīng 8\níng 9\n".encode(),
            "encoder.onnx": b"fixture encoder",
            "decoder.onnx": b"fixture decoder",
            "joiner.onnx": b"fixture joiner",
        }
        for name, data in files.items():
            (self.folder / name).write_bytes(data)
        (self.folder / "kws-manifest").write_text(
            "".join(f"{sha256(data).hexdigest()}  {name}\n" for name, data in files.items()), encoding="ascii")
        self.settings = SimpleNamespace(standby=True, engine="auto", rules=[
            SimpleNamespace(word="小爱聊", mode="live"), SimpleNamespace(word="小爱听", mode="audio"),
        ])
        self.studio = SimpleNamespace(settings=self.settings, pending=None, active="", asr_ready=True)
        self.wake = DeviceWake(self.studio, self.folder)

    async def get(self, path):
        writer = Writer()
        await self.wake.handle(path, writer)
        head, body = writer.data.split(b"\r\n\r\n", 1)
        self.assertIn(b"Content-Length: " + str(len(body)).encode(), head)
        return int(head.split()[1]), bytes(body)

    async def test_asset_limited_to_verified_manifest(self):
        self.assertEqual(await self.get(b"/kws/asset/lx06-kws"), (409, b""))
        await self.get(self.TEST_STATUS + b"idle")
        self.assertEqual(await self.get(b"/kws/asset/lx06-kws"), (200, b"fixture binary"))
        self.assertEqual(await self.get(b"/kws/asset/libstdc++.so.6"), (200, b"fixture runtime"))
        (self.folder / "other.txt").write_text("private fixture", encoding="ascii")
        self.assertEqual(await self.get(b"/kws/asset/other.txt"), (404, b""))
        self.assertEqual(await self.get(b"/kws/asset/../other.txt"), (404, b""))
        (self.folder / "lx06-kws").write_bytes(b"corruption")
        self.assertEqual(await self.get(b"/kws/asset/lx06-kws"), (409, b""))
        self.assertEqual(await self.get(self.TEST_STATUS + b"idle"), (200, b"pc"))

    async def test_complete_words_and_one_time_hit(self):
        status, body = await self.get(self.TEST_STATUS + b"local")
        self.assertEqual(status, 200)
        self.assertTrue(body.startswith(b"local-"))
        digest = body.removeprefix(b"local-")
        status, words = await self.get(b"/kws/words/" + digest)
        self.assertEqual(status, 200)
        self.assertEqual(sha256(words).hexdigest().encode(), digest)
        self.assertIn(b"@live\n", words)
        self.assertIn(b"@audio\n", words)
        self.assertIn(b"@STOP\n", words)
        self.assertEqual(await self.get(b"/kws/words/" + b"0" * 64), (409, b""))
        self.assertEqual(await self.get(b"/kws/hit/" + digest + b"/text"), (409, b""))
        self.assertIsNone(self.studio.pending)
        self.studio.active = "live"
        self.assertEqual(await self.get(b"/kws/hit/" + digest + b"/audio"), (409, b""))
        self.studio.active = ""
        self.assertEqual(await self.get(b"/kws/hit/" + digest + b"/audio"), (200, b"ok"))
        self.assertEqual(self.studio.pending[0], "audio")
        self.assertEqual(await self.get(b"/kws/hit/" + digest + b"/audio"), (409, b""))
        self.studio.pending = None
        with patch("device_wake.monotonic", return_value=self.wake._seen + FRESH_SECONDS + 1):
            self.assertFalse(self.wake.status()["online"])
            self.assertEqual(await self.get(b"/kws/hit/" + digest + b"/audio"), (409, b""))

    async def test_low_resources_and_standby_switch(self):
        self.assertEqual(await self.get(self.TEST_STATUS + b"low"), (200, b"pc"))
        status = self.wake.status()
        self.assertEqual((status["state"], status["assigned"], status["ram"]), ("low", "pc", 262144))
        self.assertTrue(status["problem"])
        self.settings.engine = "device"
        self.assertEqual(await self.get(self.TEST_STATUS + b"failed"), (200, b"off"))
        self.settings.standby = False
        self.assertEqual(await self.get(self.TEST_STATUS + b"idle"), (200, b"off"))
        self.assertEqual(self.wake.status()["problem"], "")

    async def test_small_memory_is_rejected_before_assets(self):
        request = self.TEST_STATUS.replace(b"ram=262144", b"ram=131072") + b"idle"
        with patch.object(self.wake, "_manifest", side_effect=AssertionError("must not load assets")):
            self.assertEqual(await self.get(request), (200, b"pc"))
            self.assertEqual(self.wake.status()["state"], "low")
            self.settings.engine = "device"
            self.assertEqual(await self.get(request), (200, b"off"))

    async def test_low_memory_cooldown_requires_recovered_headroom(self):
        poor = self.TEST_STATUS + b"low"
        recovered = self.TEST_STATUS.replace(b"avail=90000", b"avail=90112") + b"idle"
        with patch("device_wake.monotonic", return_value=100):
            self.assertEqual(await self.get(poor), (200, b"pc"))
        with patch("device_wake.monotonic", return_value=159):
            self.assertEqual(await self.get(recovered), (200, b"pc"))
        with patch("device_wake.monotonic", return_value=160):
            self.assertEqual(await self.get(poor), (200, b"pc"))
            _, assignment = await self.get(recovered)
            self.assertTrue(assignment.startswith(b"local-"))

    async def test_failure_stays_blocked_until_settings_or_boot(self):
        self.assertEqual(await self.get(self.TEST_STATUS + b"failed"), (200, b"pc"))
        self.assertEqual(await self.get(self.TEST_STATUS + b"idle"), (200, b"pc"))
        self.studio.settings = SimpleNamespace(standby=True, engine="device", rules=self.settings.rules)
        self.assertTrue((await self.get(self.TEST_STATUS + b"failed"))[1].startswith(b"local-"))
        self.assertEqual(await self.get(self.TEST_STATUS + b"failed"), (200, b"off"))
        self.wake.reset_failure()
        self.assertTrue((await self.get(self.TEST_STATUS + b"idle"))[1].startswith(b"local-"))

    async def test_completed_download_refreshes_assignment(self):
        with patch("device_wake.monotonic", return_value=100):
            _, body = await self.get(self.TEST_STATUS + b"idle")
        digest = body.removeprefix(b"local-")
        with patch("device_wake.monotonic", return_value=135):
            self.assertEqual(await self.get(b"/kws/asset/lx06-kws"), (200, b"fixture binary"))
            self.assertEqual(self.wake._seen, 135)
        with patch("device_wake.monotonic", return_value=161):
            status, _ = await self.get(b"/kws/words/" + digest)
            self.assertEqual(status, 200)

    async def test_asset_manifest_cached_until_expiry(self):
        with patch.object(self.wake, "_manifest", wraps=self.wake._manifest) as manifest:
            with patch("device_wake.monotonic", return_value=100):
                await self.get(self.TEST_STATUS + b"idle")
            with patch("device_wake.monotonic", return_value=140):
                await self.get(self.TEST_STATUS + b"local")
                await self.get(b"/kws/asset/lx06-kws")
            self.assertEqual(manifest.call_count, 1)
            with patch("device_wake.monotonic", return_value=160):
                await self.get(self.TEST_STATUS + b"local")
            self.assertEqual(manifest.call_count, 2)

    async def test_active_configuration_replaced_after_local_assignment(self):
        _, body = await self.get(self.TEST_STATUS + b"local")
        digest = body.removeprefix(b"local-")
        self.studio.settings = SimpleNamespace(standby=True, engine="pc", rules=self.settings.rules)
        self.assertEqual(await self.get(b"/kws/hit/" + digest + b"/audio"), (409, b""))
        self.assertEqual(await self.get(self.TEST_STATUS + b"idle"), (200, b"pc"))

    def test_unrecognized_and_ambiguous_phrases(self):
        rules = self.settings.rules
        tokens = {"x", "iǎo", "ài", "l", "iáo", "t", "īng"}
        with self.assertRaisesRegex(ValueError, "不支持"):
            keyword_payload(rules + [SimpleNamespace(word="Hello", mode="audio")], tokens)
        with self.assertRaisesRegex(ValueError, "多个模式"):
            keyword_payload(rules + [SimpleNamespace(word="小艾聊", mode="audio")], tokens)


if __name__ == "__main__":
    unittest.main()
