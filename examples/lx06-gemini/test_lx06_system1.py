"""Offline Windows USB transfer tests using synthetic system images."""

import ctypes
import json
from pathlib import Path
import struct
import sys
import tempfile
import unittest
from unittest.mock import patch

if sys.platform == "win32":
    import lx06_system1 as slot
    import verify_lx06_slot as factory_slot


def synthetic_image(byte, size):
    """Provide only the SquashFS header fields and data read by the verifier."""
    content = bytearray(bytes([byte]) * size)
    content[:4] = b"hsqs"
    struct.pack_into("<HH", content, 28, 4, 0)
    struct.pack_into("<Q", content, 40, size)
    return bytes(content)


class Media:
    def __init__(self, alternate):
        self.factory, self.app, self.span = slot.local_images()
        self.system0 = alternate
        self.current = self.factory
        self.writes = 0
        self.readbacks = 0
        self.status = b""
        self.expected_sum = None
        self.data = bytearray()
        self.fail_record = None

    def read(self, device, endpoint, name, length):
        assert endpoint == 1
        if name == "system0":
            assert length == len(self.system0)
            return self.system0
        assert name == "system1" and length == len(self.factory)
        self.readbacks += 1
        return self.current

    def control(self, device, buffer, *, endpoint=0, incoming=True, short_ok=False):
        if endpoint:
            assert endpoint == 1 and incoming
            result, self.status = self.status, b""
            return result
        request = buffer.raw
        code = request[1]
        payload = request[8:]
        if code == 0x30:
            assert not incoming
            assert request[:8] == bytes.fromhex("40 30 00 00 01 00 40 00")
            assert payload.rstrip(b"\0") == f"download store system1 normal {self.span:#x}".encode()
            self.writes += 1
            self.data.clear()
        elif code == 0x31:
            assert incoming
            return request[:8] + b"success".ljust(64, b"\0")
        elif code == 0x32:
            assert request[:8] == bytes.fromhex("40 32 01 00 ff ff 20 00")
            retry, size, sequence, checksum, options = struct.unpack_from("<5I", payload)
            assert (retry, size, sequence, options) == (0, 65536, len(self.data) // 4096, 0x010000ef)
            self.expected_sum = checksum
        elif code == 0x34:
            assert not incoming and payload.rstrip(b"\0") == b"download get_status"
            assert len(self.data) == self.span
            self.current = bytes(self.data) + self.current[self.span:]
            self.status = b"success"
        else:
            raise AssertionError("Unexpected request")

    def driver(self, device, operation, packet, size):
        kind, endpoint, direction, flags, status, length, address, _ = slot.usb.USB_REQUEST.unpack(packet)
        assert operation == slot.usb.SEND_USB_REQUEST
        assert (kind, endpoint, direction, flags, status, length) == (2, 2, 2, 0, 0, 65536)
        content = ctypes.string_at(address, length)
        assert sum(struct.unpack("<16384I", content)) % (1 << 32) == self.expected_sum
        self.status = b"media error" if self.fail_record == len(self.data) // length else b"OK!!"
        self.data.extend(content)
        return packet


@unittest.skipUnless(sys.platform == "win32", "Windows VirtualBox USB protocol simulation")
class System1Test(unittest.TestCase):
    def mock(self, target, name, value):
        replacement = patch.object(target, name, value)
        replacement.start()
        self.addCleanup(replacement.stop)

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        build = root / "build"
        build.mkdir()
        (root / "backups").mkdir()

        # Four genuine 64 KiB records fit within two erase blocks, with a
        # separate erased block beyond them to check preservation of the tail.
        extent = 3 * slot.ERASE_BLOCK
        image_size = 3 * slot.RECORD_SIZE + slot.backup.PAGE
        factory = synthetic_image(1, image_size)
        app = synthetic_image(2, image_size)
        standby = synthetic_image(8, image_size)
        alternate = synthetic_image(3, slot.backup.PAGE)
        factory_path = root / "factory.img"
        app_path = build / "app.squashfs"
        standby_path = build / "standby.squashfs"
        factory_data = factory.ljust(extent, b"\xff")
        factory_path.write_bytes(factory_data)
        app_path.write_bytes(app)
        standby_path.write_bytes(standby)

        self.prior = [
            synthetic_image(marker, image_size).ljust(extent, b"\xff")
            for marker in range(4, 8)
        ]
        (build / "previous.squashfs").write_bytes(self.prior[-1][:image_size])

        for target, name, value in (
            (factory_slot, "EXTENT", extent),
            (factory_slot, "FACTORY_HASH", slot.digest(factory)),
            (slot, "ROOT", root),
            (slot, "EXTENT", extent),
            (slot, "FACTORY_FILE", factory_path),
            (slot, "FACTORY_DIGEST", slot.digest(factory_data)),
            (slot, "APP_FILE", app_path),
            (slot, "APP_DIGEST", slot.digest(app)),
            (slot, "STANDBY_FILE", standby_path),
            (slot, "STANDBY_DIGEST", slot.digest(standby)),
            (slot, "OTHER_LENGTH", len(alternate)),
            (slot, "OTHER_DIGEST", slot.digest(alternate)),
            (slot, "PREVIOUS_SLOTS", {slot.digest(previous) for previous in self.prior}),
            (slot, "PREVIOUS_DIGEST", slot.digest(self.prior[-1])),
        ):
            self.mock(target, name, value)

        self.peer = Media(alternate)
        for mock in (patch.object(slot.backup, "read_image", self.peer.read),
                     patch.object(slot.time, "sleep"),
                     patch.object(slot.backup, "transfer", self.peer.control),
                     patch.object(slot.usb, "driver_request", self.peer.driver),
                     patch.object(slot.usb, "device_handle", side_effect=AssertionError("Unexpected USB access")),
                     patch.object(slot.usb, "report")):
            mock.start()
            self.addCleanup(mock.stop)

    def pin_device_fixture(self, extra=b""):
        size = self.peer.span + slot.backup.PAGE
        image = bytearray(b"d" * size)
        image[:4] = b"hsqs"
        struct.pack_into("<HH", image, 28, 4, 0)
        struct.pack_into("<Q", image, 40, size)
        image = bytes(image) + extra
        pin = slot.digest(image)
        file = slot.ROOT / "build" / f"LX06-1.94.41-voice-{pin[:12]}.squashfs"
        file.write_bytes(image)
        local = slot.ROOT / ".local"
        local.mkdir(exist_ok=True)
        (local / "verified-images.json").write_text(json.dumps({"device_image_sha256": pin}))
        return image.ljust(slot.EXTENT, b"\xff")

    def test_device_upgrade_and_rollback_cover_larger_image(self):
        device = self.pin_device_fixture()
        old_span = self.peer.span
        standby = slot.standby_image(old_span)
        self.peer.current = standby
        self.peer.span = old_span + slot.ERASE_BLOCK
        with patch.object(slot.sys, "argv", ["lx06_system1.py", "upgrade-device", "--preflight"]), \
                patch.object(slot.usb, "device_handle") as connect, patch("builtins.print") as output:
            slot.main()
            connect.assert_not_called()
            plan = json.loads(output.call_args.args[0])
            self.assertEqual(plan["write_bytes"], self.peer.span)
            self.assertEqual(plan["source_slot_sha256"], slot.digest(standby))
            self.assertEqual(plan["target_slot_sha256"], slot.digest(device))
        slot.verify_and_apply(None, "upgrade-device")
        self.assertEqual(self.peer.current, device)
        self.assertEqual(self.peer.readbacks, 4)
        slot.verify_and_apply(None, "rollback-device")
        self.assertEqual(self.peer.current, standby)
        self.assertEqual(self.peer.readbacks, 8)
        self.assertEqual(self.peer.writes, 2)

    def test_device_transition_refuses_unknown_source_and_changed_tail(self):
        self.pin_device_fixture()
        for observed in (self.peer.app, slot.standby_image(self.peer.span)[:-1] + b"x"):
            self.peer.current = observed
            with self.assertRaisesRegex(ValueError, "pinned source"):
                slot.verify_and_apply(None, "upgrade-device")
        self.assertEqual(self.peer.writes, 0)

    def test_device_preflight_requires_explicit_pin_and_clean_padding(self):
        with patch.object(slot.sys, "argv", ["lx06_system1.py", "upgrade-device", "--preflight"]), \
                patch.object(slot.usb, "device_handle") as connect:
            with self.assertRaisesRegex(ValueError, "No verified device image pinned"):
                slot.main()
            self.pin_device_fixture(extra=b"x")
            with self.assertRaisesRegex(ValueError, "Unexpected data following"):
                slot.main()
            connect.assert_not_called()

    def test_install_double_check_and_restore(self):
        slot.verify_and_apply(None, "install")
        self.assertEqual(self.peer.current, self.peer.app)
        self.assertEqual(self.peer.readbacks, 3)
        slot.verify_and_apply(None, "install")
        self.assertEqual(self.peer.writes, 1)
        slot.verify_and_apply(None, "restore")
        self.assertEqual(self.peer.current, self.peer.factory)
        self.assertEqual(self.peer.writes, 2)
        self.assertEqual(self.peer.readbacks, 9)

    def test_changed_system1_refused_before_transfer(self):
        self.peer.current = b"x" + self.peer.current[1:]
        with self.assertRaises(ValueError):
            slot.verify_and_apply(None, "install")
        self.assertEqual(self.peer.writes, 0)

    def test_upgrade_previous_images_only_to_verified_repair(self):
        for previous in self.prior:
            self.peer.current = previous
            with self.assertRaises(ValueError):
                slot.install_system1(None, self.peer.current[:self.peer.span])
            slot.verify_and_apply(None, "install")
            self.assertEqual(self.peer.current, self.peer.app)
        self.assertEqual(self.peer.writes, 4)
        self.assertEqual(self.peer.readbacks, 12)

    def test_changed_system0_refused_before_transfer(self):
        self.peer.system0 = b"x" + self.peer.system0[1:]
        with self.assertRaises(ValueError):
            slot.verify_and_apply(None, "install")
        self.assertEqual(self.peer.writes, 0)

    def test_stop_on_failed_ack(self):
        self.peer.fail_record = 2
        with self.assertRaises(OSError):
            slot.verify_and_apply(None, "install")
        self.assertEqual(len(self.peer.data), 3 * 65536)
        self.assertEqual(self.peer.current, self.peer.factory)

    def test_check_only_identified_interruption(self):
        # Scale the threshold only here. Transfer tests retain the true
        # 64 KiB protocol records.
        record_size = slot.backup.PAGE // 32
        boundary = 512 * record_size
        partial = self.peer.app[:boundary] + self.prior[-1][boundary:]
        with patch.object(slot, "RECORD_SIZE", record_size):
            self.assertTrue(slot.known_interrupted_update(partial, self.peer.app))
            self.assertFalse(slot.known_interrupted_update(b"x" + partial[1:], self.peer.app))
            self.assertFalse(slot.known_interrupted_update(partial[:-1] + b"x", self.peer.app))
            with patch.object(slot, "PREVIOUS_DIGEST", slot.digest(self.prior[0])):
                self.assertFalse(slot.known_interrupted_update(partial, self.peer.app))

    def test_unknown_image_rejected(self):
        with self.assertRaises(ValueError):
            slot.install_system1(None, b"not a valid image")
        self.assertEqual(self.peer.writes, 0)

    def test_standby_upgrade_and_rollback_require_double_reads(self):
        self.peer.current = self.peer.app
        slot.verify_and_apply(None, "upgrade-standby")
        self.assertEqual(self.peer.current, slot.standby_image(self.peer.span))
        self.assertEqual((self.peer.writes, self.peer.readbacks), (1, 4))

        slot.verify_and_apply(None, "upgrade-standby")
        self.assertEqual((self.peer.writes, self.peer.readbacks), (1, 7))

        slot.verify_and_apply(None, "rollback-standby")
        self.assertEqual(self.peer.current, self.peer.app)
        self.assertEqual((self.peer.writes, self.peer.readbacks), (2, 11))

    def test_standby_operations_refuse_unverified_source(self):
        standby = slot.standby_image(self.peer.span)
        boundary = slot.RECORD_SIZE
        self.peer.current = standby[:boundary] + self.peer.app[boundary:]
        for mode in ("upgrade-standby", "rollback-standby"):
            with self.subTest(mode=mode), self.assertRaisesRegex(ValueError, "pinned source"):
                slot.verify_and_apply(None, mode)
        self.assertEqual(self.peer.writes, 0)

    def test_standby_upgrade_refuses_inconsistent_source_reads(self):
        self.peer.current = self.peer.app

        def inconsistent_read(device, endpoint, name, length):
            observed = self.peer.read(device, endpoint, name, length)
            if name == "system1" and self.peer.readbacks == 2:
                return b"x" + observed[1:]
            return observed

        with patch.object(slot.backup, "read_image", inconsistent_read):
            with self.assertRaisesRegex(ValueError, "Repeated source reads differ"):
                slot.verify_and_apply(None, "upgrade-standby")
        self.assertEqual(self.peer.writes, 0)

    def test_standby_pin_is_checked_before_usb(self):
        argv = ["lx06_system1.py", "upgrade-standby"]
        with patch.object(sys, "argv", argv), patch.object(slot.usb, "device_handle") as usb:
            for pin, reason in (("", "No verified standby image"), (slot.APP_DIGEST, "separate pins"),
                                ("0" * 64, "Pinned standby image verification failed")):
                with self.subTest(pin=pin), patch.object(slot, "STANDBY_DIGEST", pin):
                    with self.assertRaisesRegex(ValueError, reason):
                        slot.main()
            usb.assert_not_called()


if __name__ == "__main__":
    unittest.main()
