"""Tests for layered PC AI bridge: FastBrain triage/clarification, TaskStore, DSH stdin, and auth."""
import asyncio
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import AsyncMock, patch

from agent_bridge import (
    AgentExecutor, FastBrain, TaskStore, VoiceRouter,
    format_for_speech, read_hermes_env_key, start_bridge,
)


class SpeechSanitizerTests(unittest.TestCase):
    def test_strips_markdown_code_and_urls(self):
        raw = "### 检查结果\n- **状态**：正常 `ok`\n```powershell\nGet-Date\n```\n详情见 [文档](https://example.com) https://a.b/c"
        clean = format_for_speech(raw)
        self.assertNotIn("```", clean)
        self.assertNotIn("https://", clean)
        self.assertNotIn("**", clean)
        self.assertIn("检查结果", clean)
        self.assertIn("状态：正常 ok", clean)

    def test_reads_hermes_env_key(self):
        folder = Path(self.enterContext(TemporaryDirectory()))
        env_file = folder / ".env"
        env_file.write_text("# comment\nDEEPSEEK_API_KEY='sk-test-123'\nOTHER=1\n", encoding="utf-8")
        self.assertEqual(read_hermes_env_key("DEEPSEEK_API_KEY", env_file), "sk-test-123")
        self.assertEqual(read_hermes_env_key("MISSING", env_file), "")


class ExecutorCascadeTests(unittest.IsolatedAsyncioTestCase):
    async def test_falls_back_through_all_tiers_in_order(self):
        ex = AgentExecutor()
        with patch.object(ex, "_run_antigravity", side_effect=RuntimeError("ag down")) as t1, \
                patch.object(ex, "_run_dsh", side_effect=RuntimeError("dsh down")) as t2, \
                patch.object(ex, "_run_hermes", side_effect=RuntimeError("hermes down")) as t3, \
                patch.object(ex, "_run_deepseek_api", return_value="**没有**待安装更新。") as t4:
            tier, speech, full = await ex.execute("检查系统更新")
        t1.assert_awaited_once()
        t2.assert_awaited_once()
        t3.assert_awaited_once()
        t4.assert_awaited_once()
        self.assertEqual(tier, "deepseek-api")
        self.assertEqual(speech, "没有待安装更新。")
        self.assertEqual(full, "**没有**待安装更新。")

    async def test_dsh_passes_stdin_and_injects_key(self):
        folder = Path(self.enterContext(TemporaryDirectory()))
        dsh = folder / "dsh.cmd"
        dsh.write_text("@echo off\n", encoding="utf-8")
        env_file = folder / ".env"
        env_file.write_text("DEEPSEEK_API_KEY=sk-dsh-secret\n", encoding="utf-8")
        ex = AgentExecutor(dsh_cmd=dsh, env_path=env_file)
        with patch("agent_bridge.subprocess.run") as run_mock, \
                patch.dict("agent_bridge.os.environ", {}, clear=True):
            run_mock.return_value.returncode = 0
            run_mock.return_value.stdout = "磁盘剩余 80 GB。"
            out = await ex._run_dsh("查C盘空间")
        self.assertEqual(out, "磁盘剩余 80 GB。")
        args, kwargs = run_mock.call_args
        self.assertEqual(args[0][-3:], ["--profile", "headless", "-"])
        self.assertIn("查C盘空间", kwargs["input"])
        self.assertEqual(kwargs["env"]["DEEPSEEK_API_KEY"], "sk-dsh-secret")


class VoiceRouterAndServerTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.folder = Path(self.enterContext(TemporaryDirectory()))
        self.store = TaskStore(path=self.folder / "tasks.json")

    async def test_fast_brain_direct_reply_does_not_delegate(self):
        ex = AgentExecutor()
        brain = FastBrain()
        router = VoiceRouter(executor=ex, brain=brain, store=self.store, fast_timeout=1.0, announcer=lambda _: None)
        with patch.object(brain, "decide", AsyncMock(return_value={
            "action": "reply", "scale": "small", "reply": "12 乘以 13 等于 156。", "ack": "", "title": "", "brief": "",
        })), patch.object(ex, "execute") as exec_mock:
            reply = await router.handle_text("12乘以13等于多少")
        self.assertEqual(reply, "12 乘以 13 等于 156。")
        exec_mock.assert_not_called()
        self.assertEqual(self.store.list_tasks(), [])

    async def test_clarify_then_delegate_records_ledger_and_announces(self):
        ex = AgentExecutor()
        brain = FastBrain()
        announced = []
        done_evt = asyncio.Event()
        loop = asyncio.get_running_loop()

        def fake_announce(text):
            announced.append(text)
            loop.call_soon_threadsafe(done_evt.set)

        async def slow_exec(_brief):
            await asyncio.sleep(0.25)
            return ("deepseek-harness", "C 盘还剩 120 GB。", "详细报告：C 盘总容量 500 GB，可用 120 GB。")

        router = VoiceRouter(executor=ex, brain=brain, store=self.store, fast_timeout=0.05, announcer=fake_announce)
        decisions = [
            {"action": "clarify", "scale": "medium", "reply": "请问你想查看哪个盘的空间？", "ack": "", "title": "查磁盘", "brief": ""},
            {"action": "delegate", "scale": "medium", "reply": "", "ack": "好的，正在查看 C 盘空间，完成后播报。", "title": "查 C 盘空间", "brief": "查看 Windows C 盘当前可用空间"},
        ]
        with patch.object(brain, "decide", AsyncMock(side_effect=decisions)), \
                patch.object(ex, "execute", side_effect=slow_exec):
            q1 = await router.handle_text("帮我查一下磁盘空间")
            self.assertEqual(q1, "请问你想查看哪个盘的空间？")
            self.assertEqual(self.store.list_tasks()[0]["status"], "clarifying")

            ack = await router.handle_text("查 C 盘")
            self.assertEqual(ack, "好的，正在查看 C 盘空间，完成后播报。")
            await asyncio.wait_for(done_evt.wait(), 2.0)

        self.assertEqual(announced, ["C 盘还剩 120 GB。"])
        reloaded = TaskStore(path=self.folder / "tasks.json").list_tasks()
        self.assertEqual(len(reloaded), 1)
        t = reloaded[0]
        self.assertEqual(t["status"], "done")
        self.assertEqual(t["tier"], "deepseek-harness")
        self.assertEqual(t["brief"], "查看 Windows C 盘当前可用空间")
        self.assertIn("可用 120 GB", t["result_full"])
        self.assertEqual(len(t["dialogue"]), 3)

    async def test_cancel_during_clarification_marks_cancelled(self):
        ex = AgentExecutor()
        brain = FastBrain()
        router = VoiceRouter(executor=ex, brain=brain, store=self.store, fast_timeout=1.0, announcer=lambda _: None)
        decisions = [
            {"action": "clarify", "scale": "medium", "reply": "要整理哪个文件夹？", "ack": "", "title": "整理文件", "brief": ""},
            {"action": "cancel", "scale": "small", "reply": "好的，已取消。", "ack": "", "title": "", "brief": ""},
        ]
        with patch.object(brain, "decide", AsyncMock(side_effect=decisions)):
            await router.handle_text("帮我整理文件")
            reply = await router.handle_text("算了不用了")
        self.assertEqual(reply, "好的，已取消。")
        self.assertEqual(self.store.list_tasks()[0]["status"], "cancelled")
        self.assertIsNone(router.clarifying_task_id)

    async def test_webhook_bearer_auth_and_tasks_routes(self):
        ex = AgentExecutor()
        brain = FastBrain()
        router = VoiceRouter(executor=ex, brain=brain, store=self.store, fast_timeout=1.0, announcer=lambda _: None)
        server = await start_bridge(port=0, token="secret-tok", router=router)
        self.addCleanup(server.close)
        port = server.sockets[0].getsockname()[1]

        async def send(method, path, headers="", body=b""):
            reader, writer = await asyncio.open_connection("127.0.0.1", port)
            self.addCleanup(writer.close)
            extra = f"Content-Length: {len(body)}\r\n" if body else ""
            writer.write(f"{method} {path} HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\n{headers}{extra}\r\n".encode() + body)
            head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 2)
            raw = await asyncio.wait_for(reader.read(), 2)
            return head, json.loads(raw.decode("utf-8"))

        head, _ = await send("POST", "/webhook", body=b'{"text":"hi"}')
        self.assertIn(b"403", head)
        with patch.object(brain, "decide", AsyncMock(return_value={
            "action": "delegate", "scale": "medium", "reply": "", "ack": "好的", "title": "检查状态", "brief": "检查状态",
        })), patch.object(ex, "execute", AsyncMock(return_value=("antigravity", "一切正常。", "一切正常。"))):
            head, data = await send(
                "POST", "/webhook",
                headers="Authorization: Bearer secret-tok\r\n",
                body=json.dumps({"text": "检查状态"}).encode("utf-8"),
            )
        self.assertIn(b"200", head)
        self.assertEqual(data["reply"], "一切正常。")
        head, tdata = await send("GET", "/tasks", headers="Authorization: Bearer secret-tok\r\n")
        self.assertIn(b"200", head)
        self.assertEqual(len(tdata["tasks"]), 1)


if __name__ == "__main__":
    unittest.main()
