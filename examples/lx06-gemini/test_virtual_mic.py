import ctypes
import os
import struct
import time
import unittest
from unittest.mock import Mock, patch

import virtual_mic


class VirtualMicTest(unittest.TestCase):
    def make_mic(self):
        device = virtual_mic.VirtualMic.__new__(virtual_mic.VirtualMic)
        device._exclusive = None
        device._handle = 1
        device._api = Mock()
        device._api.waveOutReset.return_value = 0
        device._api.waveOutUnprepareHeader.return_value = 0
        device._api.waveOutClose.return_value = 0
        storage = ctypes.create_string_buffer(virtual_mic.FRAME_BYTES)
        header = virtual_mic._WaveHeader(ctypes.addressof(storage), virtual_mic.FRAME_BYTES)
        device._buffers = [(storage, header)]
        self.addCleanup(device.close)
        return device

    def test_busy_frame_drops_without_overwriting_driver_buffer(self):
        device = self.make_mic()
        storage, header = device._buffers[0]
        header.flags = virtual_mic.WHDR_INQUEUE
        signal = b"\x01\x00" * 320
        self.assertFalse(device.write(signal))
        self.assertEqual(storage.raw, bytes(640))
        device._api.waveOutWrite.assert_not_called()
        header.flags = 0
        device._api.waveOutWrite.return_value = 0
        self.assertTrue(device.write(signal))
        self.assertEqual(storage.raw, signal)

    def test_invalid_frames_and_repeated_close(self):
        device = self.make_mic()
        with self.assertRaises(ValueError):
            device.write(b"\x01")
        device.close()
        device.close()
        device._api.waveOutClose.assert_called_once_with(1)
        with self.assertRaises(OSError):
            device.write(bytes(640))

    def test_rejects_ambiguous_names(self):
        device_api = Mock()
        device_api.waveOutGetNumDevs.return_value = 4
        with patch.object(virtual_mic, "_endpoint_id", side_effect=["first", "second", "third", "fourth"]):
            with patch.object(virtual_mic, "_render_name", side_effect=["Same", "Same", None, "Cable"]):
                self.assertEqual(virtual_mic._targets(device_api), {"Cable": (3, "fourth")})

    def test_steam_pcm_conversion_preserves_frame_duration_and_boundary(self):
        signal = struct.pack("<320h", *([256] * 319), -300)
        converted, previous = virtual_mic._resample(signal, 44100, 32, 512)
        self.assertEqual(len(converted), 882 * 4)
        self.assertEqual(struct.unpack_from("<i", converted)[0], 512 << 16)
        self.assertEqual(previous, -300)
        converted, _ = virtual_mic._resample(bytes(640), 44100, 32, previous)
        self.assertEqual(struct.unpack_from("<i", converted)[0], -300 << 16)

    @unittest.skipUnless(
        os.name == "nt" and os.environ.get("LX06_TEST_VIRTUAL_MIC") == "1",
        "real Windows virtual device check must be explicitly enabled",
    )
    def test_windows_selected_device_accepts_silence(self):
        names = virtual_mic.devices()
        self.assertTrue(names, "Windows has no supported virtual microphone device.")
        device = virtual_mic.VirtualMic(names[0])
        self.addCleanup(device.close)
        self.assertTrue(device.write(bytes(640)))
        time.sleep(0.25)
        self.assertTrue(device.write(bytes(640)))
        with self.assertRaises(ValueError):
            virtual_mic.VirtualMic("Realtek Digital Output")


if __name__ == "__main__":
    unittest.main()
