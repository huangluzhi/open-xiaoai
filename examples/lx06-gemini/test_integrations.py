from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import threading
import unittest

from pydantic import ValidationError

from integrations import Integration, request_reply, save_secret


class Recorder(BaseHTTPRequestHandler):
    def do_POST(self):
        length = int(self.headers["Content-Length"])
        body = json.loads(self.rfile.read(length))
        self.server.requests.append((self.path, self.headers.get("Authorization"), body))
        status, headers, response = self.server.answers[self.path]
        self.send_response(status)
        for name, value in headers.items():
            self.send_header(name, value)
        self.send_header("Content-Length", str(len(response)))
        self.end_headers()
        self.wfile.write(response)

    def log_message(self, *args):
        pass


class IntegrationTests(unittest.TestCase):
    def setUp(self):
        self.directory = TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.secret = Path(self.directory.name) / "integration.dpapi"
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Recorder)
        self.addCleanup(self.server.server_close)
        self.server.requests = []
        self.server.answers = {}
        worker = threading.Thread(target=self.server.serve_forever, args=(0.01,))
        worker.start()
        self.addCleanup(worker.join)
        self.addCleanup(self.server.shutdown)
        self.base_url = f"http://127.0.0.1:{self.server.server_port}"

    def test_chat_posts_openai_messages_in_order_without_mutating_history(self):
        route = "/v1/chat/completions"
        response = {"choices": [{"message": {"content": " 好的。 "}}]}
        self.server.answers[route] = (200, {}, json.dumps(response).encode())
        config = Integration(url=self.base_url + route, model=" local-model ", prompt="你是语音助手。")
        history = [{"role": "user", "content": "你好"}, {"role": "assistant", "content": "您好"}]
        original = [message.copy() for message in history]
        self.assertEqual(request_reply(config, self.secret, history, "告诉我现在的时间"), "好的。")
        self.assertEqual(history, original)
        self.assertEqual(self.server.requests, [(route, None, {
            "model": "local-model",
            "messages": [
                {"role": "system", "content": "你是语音助手。"},
                *original,
                {"role": "user", "content": "告诉我现在的时间"},
            ],
        })])

    def test_webhook_sends_only_text_and_allows_empty_response(self):
        route = "/hook"
        config = Integration(kind="webhook", url=self.base_url + route)
        history = [{"role": "user", "content": "不会转发"}]
        self.server.answers[route] = (204, {}, b"")
        self.assertEqual(request_reply(config, self.secret, history, "开灯"), "")
        self.server.answers[route] = (200, {}, '{"reply":"已打开"}'.encode())
        self.assertEqual(request_reply(config, self.secret, history, "开灯"), "已打开")
        self.assertEqual(self.server.requests, [(route, None, {"text": "开灯"})] * 2)

    def test_rejects_redirect_without_forwarding_text(self):
        config = Integration(kind="webhook", url=self.base_url + "/redirect")
        for status in (301, 302, 303, 307, 308):
            with self.subTest(status=status):
                self.server.answers["/redirect"] = (
                    status, {"Location": "/other?secret=redirect-value"}, b"upstream-secret",
                )
                with self.assertRaisesRegex(RuntimeError, "重定向") as caught:
                    request_reply(config, self.secret, [], "private-transcript")
                self.assertNotIn("redirect-value", str(caught.exception))
                self.assertNotIn("upstream-secret", str(caught.exception))
        self.assertEqual([route for route, _, _ in self.server.requests], ["/redirect"] * 5)

    def test_errors_report_only_status_without_logging_provider_body(self):
        self.server.answers["/hook"] = (403, {}, b"sensitive provider message")
        config = Integration(kind="webhook", url=self.base_url + "/hook")
        with self.assertRaisesRegex(RuntimeError, "HTTP 403") as caught:
            request_reply(config, self.secret, [], "口令")
        self.assertNotIn("sensitive provider message", str(caught.exception))
        self.assertTrue(caught.exception.__suppress_context__)

    def test_rejects_non_object_and_wrong_reply_type(self):
        config = Integration(kind="webhook", url=self.base_url + "/hook")
        for response in (b"{", b"[]", b'{"reply":42}'):
            with self.subTest(response=response):
                self.server.answers["/hook"] = (200, {}, response)
                with self.assertRaises(RuntimeError):
                    request_reply(config, self.secret, [], "口令")

    def test_validates_remote_urls_and_credential_locations(self):
        for url in (
            "http://192.168.1.3/v1/chat/completions", "http://api.example.com",
            "http://localhost.example.com/hook", "https://user:token@api.example.com",
            "https://api.example.com/hook#fragment", "https://api.example.com:abc/hook",
            "https://api.example.com/hook\ninside", "ftp://localhost/hook",
        ):
            with self.subTest(url=url):
                with self.assertRaises(ValidationError):
                    Integration(url=url)
        for url in (
            "https://api.example.com/v1/chat/completions",
            "http://[::1]:8000/hook", "http://localhost/hook", "http://127.0.0.1/hook",
        ):
            self.assertEqual(Integration(url=url).url, url)

    def test_missing_model_and_missing_saved_key_fail_before_network(self):
        config = Integration(url=self.base_url, has_key=True)
        with self.assertRaisesRegex(RuntimeError, "聊天模型"):
            request_reply(config, self.secret, [], "嗨")
        config.model = "test"
        with self.assertRaisesRegex(RuntimeError, "找不到已配置"):
            request_reply(config, self.secret, [], "嗨")
        self.assertEqual(self.server.requests, [])

    @unittest.skipUnless(os.name == "nt", "Windows DPAPI required")
    def test_dpapi_protects_replaces_uses_and_removes_local_secret(self):
        route = "/hook"
        self.server.answers[route] = (200, {}, b"{}")
        config = Integration(kind="webhook", url=self.base_url + route, has_key=True)
        save_secret("first-fake-token-value", self.secret)
        self.assertNotIn(b"first-fake-token-value", self.secret.read_bytes())
        save_secret("second-fake-token-value", self.secret)
        self.assertNotIn(b"second-fake-token-value", self.secret.read_bytes())
        self.assertEqual(request_reply(config, self.secret, [], "开灯"), "")
        self.assertEqual(self.server.requests[0][1], "Bearer second-fake-token-value")
        save_secret("", self.secret)
        self.assertFalse(self.secret.exists())


if __name__ == "__main__":
    unittest.main()
