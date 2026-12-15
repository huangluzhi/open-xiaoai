import io
import json
import unittest
from urllib.error import HTTPError
from unittest.mock import patch

import widget_translate


class WidgetTranslateTest(unittest.TestCase):
    def test_selection_is_the_only_user_message_and_language_follows_text(self):
        result = {"candidates": [{"content": {"parts": [
            {"text": "hidden reasoning", "thought": True}, {"text": "Translation"}
        ]}}]}
        for selected, language in (("The sample apple is red.", "Simplified Chinese"), ("打开任务列表", "English")):
            with (
                self.subTest(selected=selected),
                patch.object(widget_translate, "_read_key", return_value="test-key"),
                patch.object(widget_translate, "build_opener") as opener,
            ):
                opener.return_value.open.return_value = io.BytesIO(json.dumps(result).encode())
                self.assertEqual(widget_translate.translate(selected), "Translation")
                request = opener.return_value.open.call_args.args[0]
                payload = json.loads(request.data)
                self.assertEqual(payload["contents"], [{"role": "user", "parts": [{"text": selected}]}])
                self.assertIn(language, payload["systemInstruction"]["parts"][0]["text"])
                self.assertEqual(request.headers["X-goog-api-key"], "test-key")
                self.assertNotIn("test-key", request.full_url)

    def test_empty_or_overlong_text_never_reads_key_or_calls_provider(self):
        with patch.object(widget_translate, "_read_key") as key:
            for text in ("  ", "a" * (widget_translate.LIMIT + 1)):
                with self.assertRaises(ValueError):
                    widget_translate.translate(text)
            key.assert_not_called()

    def test_http_error_omits_private_provider_body(self):
        with (
            patch.object(widget_translate, "_read_key", return_value="test-key"),
            patch.object(widget_translate, "build_opener") as opener,
        ):
            opener.return_value.open.side_effect = HTTPError(
                widget_translate.ENDPOINT, 403, "private provider detail", {}, None
            )
            with self.assertRaisesRegex(RuntimeError, "请检查密钥和模型权限"):
                widget_translate.translate("example")

    def test_truncated_translation_is_not_returned_as_complete(self):
        result = {"candidates": [{"finishReason": "MAX_TOKENS", "content": {"parts": [{"text": "partial"}]}}]}
        with (
            patch.object(widget_translate, "_read_key", return_value="test-key"),
            patch.object(widget_translate, "build_opener") as opener,
        ):
            opener.return_value.open.return_value = io.BytesIO(json.dumps(result).encode())
            with self.assertRaisesRegex(RuntimeError, "没有返回完整的译文"):
                widget_translate.translate("example")
