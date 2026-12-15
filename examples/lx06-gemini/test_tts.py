"""Check the natural-speech preference and fallback without sending text."""

from unittest import TestCase
from unittest.mock import patch

import voice_actions


class SpeechSynthesisTest(TestCase):
    def test_prefers_neural_voice(self):
        with patch("voice_actions._neural_tts_pcm", return_value=b"pcm") as neural, \
                patch("voice_actions.synthesize") as local:
            self.assertEqual(voice_actions.synthesize_speech("你好"), b"pcm")
            neural.assert_called_once_with("你好", voice=voice_actions.DEFAULT_NEURAL_VOICE)
            local.assert_not_called()

    def test_fallback_reports_type_without_leaking_text(self):
        with patch("voice_actions._neural_tts_pcm", side_effect=TimeoutError("private text")), \
                patch("voice_actions.synthesize", return_value=b"pcm") as local, \
                self.assertLogs("voice_actions", level="ERROR") as logs:
            self.assertEqual(voice_actions.synthesize_speech("测试"), b"pcm")
            local.assert_called_once_with("测试")
            self.assertIn("TimeoutError", logs.output[0])
            self.assertIn("Windows SAPI", logs.output[0])
            self.assertNotIn("private text", logs.output[0])
            self.assertNotIn("测试", logs.output[0])
