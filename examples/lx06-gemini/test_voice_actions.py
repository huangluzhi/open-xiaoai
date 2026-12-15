import ctypes
import os
import struct
import unittest
from unittest.mock import Mock, patch

import voice_actions as actions


class VoiceActionsTests(unittest.TestCase):
    def make_windows(self):
        windows = Mock()
        windows.focused_window.return_value = (20, 21, 22)
        windows.integrity_level.return_value = 0x2000
        windows.key_state.return_value = 0
        windows.send.side_effect = lambda count, events, size: count
        self.addCleanup(patch.stopall)
        patch.object(actions, "_Windows", return_value=windows).start()
        return windows

    def test_unicode_input_uses_surrogates_and_no_return_or_clipboard(self):
        windows = self.make_windows()
        actions.type_text("小爱\r\n你好\t🎤")
        count, events, size = windows.send.call_args.args
        expected_units = [item[0] for item in struct.iter_unpack("<H", "小爱 你好 🎤".encode("utf-16-le"))]
        self.assertEqual(count, len(expected_units) * 2)
        self.assertEqual(size, ctypes.sizeof(actions._Input))
        for index, code_unit in enumerate(expected_units):
            pressed, released = events[index * 2:index * 2 + 2]
            self.assertEqual(pressed.kind, actions.INPUT_KEYBOARD)
            self.assertEqual(released.kind, actions.INPUT_KEYBOARD)
            self.assertEqual(pressed.event.keyboard.scan_code, code_unit)
            self.assertEqual(released.event.keyboard.scan_code, code_unit)
            self.assertEqual(pressed.event.keyboard.virtual_key, 0)
            self.assertEqual(released.event.keyboard.virtual_key, 0)
            self.assertEqual(pressed.event.keyboard.flags, actions.KEYEVENTF_UNICODE)
            self.assertEqual(released.event.keyboard.flags, actions.KEYEVENTF_UNICODE | actions.KEYEVENTF_KEYUP)
        windows.open_clipboard.assert_not_called()

    def test_refuses_more_privileged_or_system_windows(self):
        windows = self.make_windows()
        for levels in ((0x3000, 0x2000), (0x2100, 0x2000), (0x4000, 0x4000)):
            with self.subTest(levels=levels):
                windows.integrity_level.side_effect = levels
                with self.assertRaisesRegex(RuntimeError, "更高权限"):
                    actions.type_text("小爱")
        windows.send.assert_not_called()

    def test_allows_matching_high_integrity_window(self):
        windows = self.make_windows()
        windows.integrity_level.side_effect = (0x3000, 0x3000)
        actions.type_text("小爱")
        self.assertEqual(windows.send.call_count, 1)

    def test_refuses_unknown_integrity(self):
        windows = self.make_windows()
        windows.integrity_level.side_effect = OSError("process closed")
        with self.assertRaisesRegex(RuntimeError, "无法确认"):
            actions.type_text("小爱")
        windows.send.assert_not_called()

    def test_refuses_changed_focus(self):
        windows = self.make_windows()
        windows.focused_window.side_effect = [(20, 21, 22), (31, 32, 33)]
        with self.assertRaisesRegex(RuntimeError, "焦点"):
            actions.type_text("小爱")
        windows.send.assert_not_called()

    def test_refuses_active_modifier(self):
        windows = self.make_windows()
        windows.key_state.return_value = -32768
        with self.assertRaisesRegex(RuntimeError, "修饰键"):
            actions.type_text("小爱")
        windows.send.assert_not_called()

    def test_reports_partially_delivered_input(self):
        windows = self.make_windows()
        windows.send.side_effect = None
        windows.send.return_value = 2
        with self.assertRaisesRegex(RuntimeError, "未接受全部"):
            actions.type_text("小爱")
        self.assertEqual(windows.send.call_count, 1)

    def test_copy_transfers_movable_memory_and_preserves_newlines(self):
        windows = self.make_windows()
        value = "语音\r\n输入"
        expected = (value + "\0").encode("utf-16-le")
        destination = ctypes.create_string_buffer(len(expected))
        windows.allocate.return_value = 19
        windows.lock.return_value = ctypes.addressof(destination)
        windows.create_window.return_value = 23
        windows.set_clipboard_data.return_value = 19
        actions.copy_text(value)
        self.assertEqual(destination.raw, expected)
        windows.allocate.assert_called_once_with(actions.GMEM_MOVEABLE, len(expected))
        windows.open_clipboard.assert_called_once_with(23)
        windows.set_clipboard_data.assert_called_once_with(actions.CF_UNICODETEXT, 19)
        windows.close_clipboard.assert_called_once()
        windows.destroy_window.assert_called_once_with(23)
        windows.free.assert_not_called()
        windows.send.assert_not_called()

    def test_rejects_invalid_text_before_opening_windows_or_powershell(self):
        windows = self.make_windows()
        with patch.object(actions.subprocess, "run") as run:
            for action in (actions.type_text, actions.copy_text, actions.synthesize):
                for value in ("", "  ", "含\x00字符", "a" * (actions.MAX_TEXT_LENGTH + 1), -1):
                    with self.subTest(action=action.__name__, value=value[:10] if isinstance(value, str) else value):
                        with self.assertRaises(ValueError):
                            action(value)
            run.assert_not_called()
        self.assertEqual(windows.mock_calls, [])

    @unittest.skipUnless(os.name == "nt", "Windows PowerShell required")
    def test_sapi_passes_text_over_stdin_and_accepts_raw_pcm(self):
        value = "你好 $() & <xml>"
        with patch.object(actions.subprocess, "run") as run:
            run.return_value.returncode = 0
            run.return_value.stdout = b"\x00\x01\x00\x02"
            self.assertEqual(actions.synthesize(value), run.return_value.stdout)
            command = run.call_args.args[0]
            self.assertNotIn(value, " ".join(command))
            self.assertEqual(run.call_args.kwargs["input"], value.encode("utf-8"))
            self.assertIn(str(actions.SAMPLE_RATE), command[-1])


    def test_focused_window_falls_back_to_foreground_when_focus_is_zero(self):
        windows = object.__new__(actions._Windows)
        windows.foreground = Mock(return_value=101)

        def get_proc(hwnd, pid_ptr):
            if pid_ptr is not None:
                ctypes.cast(pid_ptr, ctypes.POINTER(actions.wintypes.DWORD)).contents.value = 42
            return 77

        windows.window_process = Mock(side_effect=get_proc)

        def fill_info(tid, ptr):
            info = ctypes.cast(ptr, ctypes.POINTER(actions._GuiThreadInfo)).contents
            info.focus = 0
            return 1

        windows.thread_info = Mock(side_effect=fill_info)
        with patch.object(actions._Windows, "__init__", lambda self: None):
            fg, focus, pid = actions._Windows.focused_window(windows)
        self.assertEqual((fg, focus, pid), (101, 101, 42))

    def test_synthesize_speech_prefers_neural_and_falls_back_to_sapi(self):
        with patch.object(actions, "_neural_tts_pcm", return_value=b"\x01\x00" * 100) as neural, \
                patch.object(actions, "synthesize") as sapi:
            self.assertEqual(actions.synthesize_speech("你好"), b"\x01\x00" * 100)
            neural.assert_called_once()
            sapi.assert_not_called()
        with patch.object(actions, "_neural_tts_pcm", side_effect=RuntimeError("offline")), \
                patch.object(actions, "synthesize", return_value=b"\x02\x00" * 100) as sapi:
            self.assertEqual(actions.synthesize_speech("你好"), b"\x02\x00" * 100)
            sapi.assert_called_once_with("你好")


if __name__ == "__main__":
    unittest.main()
