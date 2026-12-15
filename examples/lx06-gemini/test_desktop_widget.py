"""Windows orb positioning regressions. No hooks, user input or real API calls."""
import sys
import unittest
from unittest.mock import Mock, patch

if sys.platform == "win32":
    import desktop_widget as widget


@unittest.skipUnless(sys.platform == "win32", "Win32 floating voice widget")
class FollowCaretTest(unittest.TestCase):
    def setUp(self):
        self.orb = widget.GlassVoiceOrb.__new__(widget.GlassVoiceOrb)
        self.orb.hwnd = 51
        self.orb._state = {}
        self.orb._visible = True
        self.orb._dragging = self.orb._hovered = False
        self.orb.follow_caret = True
        self.orb._running = True
        self.orb._caret_info = None
        self.orb._caret_fg = None
        self.orb._pending_probe = None
        self.orb._selection = False
        self.orb._flash_until = 0
        self.orb._offline = False
        self.orb._state.update(bridge=True, asr=True, waking=True)
        self.orb._render_if_needed = Mock()
        self.orb._logged_caret_src = ""
        self.orb._last_diag_fg = None
        self.orb._snap = Mock()
        self.user = self.enterContext(patch.object(widget, "user32"))
        self.user.GetForegroundWindow.return_value = 72
        self.user.PostMessageW.side_effect = self.post
        self.com = self.enterContext(patch.object(widget, "ole32"))
        self.com.CoInitializeEx.return_value = 0
        self.com.CoCreateInstance.return_value = -1
        self.log = self.enterContext(patch.object(widget, "_log"))
        self.enterContext(patch.object(widget, "_virtual_bounds", return_value=(0, 0, 1920, 1080)))

    def post(self, hwnd, msg, wparam, lparam):
        if msg == widget.WM_APP_CARET:
            self.orb._on_message(hwnd, msg, wparam, lparam)
        return True

    def run_probes(self, steps):
        remaining = len(steps)
        def tick(_):
            nonlocal remaining
            remaining -= 1
            if not remaining:
                self.orb._running = False
        self.orb._running = True
        self.orb._probe_caret = Mock(side_effect=steps)
        with patch.object(widget.time, "sleep", side_effect=tick):
            self.orb._caret_loop()

    def test_caret_corrects_click_in_padding_even_when_insertion_point_unchanged(self):
        caret = (126, 150, 19, "gti")
        def steps():
            yield caret
            self.orb._caret_info = (302, 152, 20)
            yield caret
            yield caret
        self.orb._probe_caret = Mock(side_effect=steps())
        with patch.object(widget.time, "sleep") as sleep:
            sleep.side_effect = lambda _: setattr(self.orb, "_running", sleep.call_count < 3)
            self.orb._caret_loop()
        self.assertEqual(self.orb._caret_info, caret[:3])
        self.assertEqual(self.orb._snap.call_count, 2)

    def test_tracks_during_dictation_and_assistant_sessions(self):
        for mode in ("text", "both", "agent", "live", "audio"):
            with self.subTest(mode=mode):
                self.orb._state["active"] = mode
                self.orb._caret_info = None
                self.run_probes([(92, 77, 20, "uia_sel")])
                self.assertEqual(self.orb._caret_info, (92, 77, 20))

    def test_small_moves_and_line_height_changes_are_not_lost(self):
        self.run_probes([(111, 260, 16, "gti"), (113, 260, 16, "gti"), (113, 260, 22, "gti")])
        self.assertEqual(self.orb._caret_info, (113, 260, 22))
        self.assertEqual(self.orb._snap.call_count, 3)

    def test_focus_switch_during_slow_probe_discards_old_result(self):
        def probe(*_):
            self.user.GetForegroundWindow.return_value = 95
            return 42, 45, 20, "uia_sel"
        self.orb._probe_caret = Mock(side_effect=probe)
        with patch.object(widget.time, "sleep", side_effect=lambda _: setattr(self.orb, "_running", False)):
            self.orb._caret_loop()
        self.assertIsNone(self.orb._caret_info)
        self.orb._snap.assert_not_called()

    def test_pause_drag_and_resume_from_hidden(self):
        self.orb._visible = False
        self.orb._set_visible = Mock()
        with patch.object(self.orb, "_dragging", True):
            self.run_probes([(111, 55, 16, "gti")])
            self.orb._probe_caret.assert_not_called()
        self.run_probes([(111, 55, 16, "gti")])
        self.orb._set_visible.assert_called_with(True)

    def test_blank_or_lost_input_hides_orb(self):
        self.orb._caret_info = (500, 200, 20)
        self.orb._caret_fg = 72
        self.run_probes([None] * 4)
        self.assertIsNone(self.orb._caret_info)
        self.assertFalse(self.orb._visible)

    def test_selection_changes_action_without_moving(self):
        self.run_probes([(110, 60, 20, "gti"), (110, 60, 20, "selection")])
        self.assertEqual(self.orb._visual_state()[0], "translation")
        self.run_probes([(110, 60, 20, "gti")])
        self.assertEqual(self.orb._visual_state()[0], "idle")

    def test_agent_never_owns_dictation_button(self):
        self.orb._state["active"] = "agent"
        self.assertEqual(self.orb._visual_state()[0], "idle")
        with patch.object(self.orb, "_flash") as flash:
            self.orb.trigger_toggle("text")
            self.assertIn("小爱帮", flash.call_args.args[0])

    def test_uia_runs_in_mta(self):
        self.run_probes([None])
        self.com.CoInitializeEx.assert_called_once_with(None, 0)


if __name__ == "__main__":
    unittest.main()
