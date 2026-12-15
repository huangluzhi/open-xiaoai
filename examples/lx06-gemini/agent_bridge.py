"""Layered local PC AI assistant bridge for 小爱声台.

Layer 1: FastBrain + VoiceRouter — low-latency fast model (~1s) handles quick Q&A,
         evaluates task scale, clarifies ambiguous requests over multiple turns,
         delegates clear complex/PC tasks with <5s spoken ack, and announces completion.
Layer 2: AgentExecutor — 4-tier complex execution cascade:
         Tier 1: google-antigravity SDK (local agent)
         Tier 2: DeepSeek Harness headless CLI (dsh.cmd --profile headless - via stdin)
         Tier 3: Hermes Agent CLI (hermes.exe)
         Tier 4: Direct DeepSeek OpenAI-compatible API (key from %HERMES_HOME%\\.env)
Layer 3: TaskStore (.local/agent-tasks.json), speech sanitizer, Bearer auth, loopback HTTP.
"""
import asyncio
from contextlib import suppress
from http import HTTPStatus
import json
import os
from pathlib import Path
import re
import secrets
import subprocess
import tempfile
import threading
import time
from urllib.request import ProxyHandler, Request, build_opener

import h11

from install_asr import ROOT

BRIDGE_PORT = 4401
FAST_TIMEOUT = 2.0
MAX_SPEECH_CHARS = 260
LOG_PATH = ROOT / "agent-bridge.log"
TASKS_PATH = ROOT / "agent-tasks.json"

LOCAL_APP_DATA = Path(os.environ.get("LOCALAPPDATA", Path.home() / "AppData/Local"))
DSH_CMD = LOCAL_APP_DATA / "Programs/DeepSeek Harness/resources/runtime/cli/bin/dsh.cmd"
HERMES_HOME = Path(os.environ.get("HERMES_HOME", LOCAL_APP_DATA / "hermes"))
HERMES_EXE = HERMES_HOME / "bin/hermes.exe"
HERMES_ENV = HERMES_HOME / ".env"
DEEPSEEK_API_URL = "https://api.deepseek.com/chat/completions"

VOICE_SYSTEM_PROMPT = (
    "你是运行在用户 Windows 电脑上的本地语音助手，通过小爱音箱与用户对话。"
    "当用户询问电脑状态（例如检查 Windows 更新、磁盘空间、CPU 内存、进程、软件等）时，"
    "请直接调用本地工具执行检查后再回答。"
    "回答必须用简洁、自然的纯中文口语，控制在 150 字以内，不要使用 Markdown、代码块、星号或网址。"
)

FAST_BRAIN_PROMPT = """你是“小爱帮”的前台快速语音分诊助手（通过小爱音箱语音交互）。
你需要根据用户的当前输入、近期对话和当前待澄清任务，输出严格 JSON 对象，决定下一步动作：

输出 JSON 字段：
- "action": "reply" | "clarify" | "delegate" | "cancel"
- "scale": "small" | "medium" | "large"
- "reply": 给用户直接语音播报的内容（纯中文口语，<=120字，不要Markdown/星号/网址）
- "ack": 仅当 action="delegate" 时填写的简短接单语（<=45字，例如“好的，正在为你检查系统更新，完成后我会主动播报结果。”）
- "title": 简短任务标题（<=16字）
- "brief": 仅当 action="delegate" 时填写的完整、无歧义的任务交办说明书（整合所有已澄清细节，供后台复杂模型执行）

决策规则：
1. 小规模简单问题（常识问答、计算、闲聊、概念解释、无需操作本机电脑）：选 "reply"，scale="small"，在 reply 中直接给出简洁答案。
2. 需要操作或检查本机电脑、读写文件、运行命令、或复杂多步骤分析：
   - 如果目标与范围已经明确（例如“查一下 Windows 有没有系统更新”、“看看 C 盘还剩多少可用空间”、“查一下本机 IP”）：选 "delegate"，scale="medium" 或 "large"，填写清晰的 title、brief 和 ack。
   - 如果缺少关键参数或有歧义（例如“帮我整理一下文件”、“帮我写个脚本”、“帮我发个消息”、“帮我查点东西”）：选 "clarify"，在 reply 中用 1 句简短的话追问最关键的缺失信息；如果正在澄清中且用户补充了新信息但仍不够明确，继续 "clarify"；一旦信息明确，立刻转为 "delegate"。
3. 如果在澄清过程中用户表示取消（如“算了”、“不用了”、“取消”）：选 "cancel"，在 reply 中简短确认取消。"""

_ANSI_RE = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")
_CODE_BLOCK_RE = re.compile(r"```[\s\S]*?```")
_INLINE_CODE_RE = re.compile(r"`([^`]*)`")
_LINK_RE = re.compile(r"\[([^\]]+)\]\([^)]+\)")
_URL_RE = re.compile(r"https?://\S+")
_MD_RE = re.compile(r"^[#>*\-+]+\s*", re.MULTILINE)
_STATUS_QUERY_RE = re.compile(r"(?:刚才|上次|上一个|任务|结果|进度|查得怎么样|好了吗)")


def _log(message):
    try:
        ROOT.mkdir(parents=True, exist_ok=True)
        stamp = time.strftime("%Y-%m-%d %H:%M:%S")
        with LOG_PATH.open("a", encoding="utf-8") as fh:
            fh.write(f"[{stamp}] {message}\n")
    except Exception:
        pass


def format_for_speech(text, max_chars=MAX_SPEECH_CHARS):
    """Strip Markdown/code/URLs and trim cleanly for Windows SAPI playback."""
    if not isinstance(text, str):
        return ""
    cleaned = _ANSI_RE.sub("", text)
    cleaned = _CODE_BLOCK_RE.sub(" ", cleaned)
    cleaned = _LINK_RE.sub(r"\1", cleaned)
    cleaned = _INLINE_CODE_RE.sub(r"\1", cleaned)
    cleaned = _URL_RE.sub("", cleaned)
    cleaned = _MD_RE.sub("", cleaned)
    cleaned = cleaned.replace("**", "").replace("__", "").replace("*", "")
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    if len(cleaned) <= max_chars:
        return cleaned
    cut = cleaned[:max_chars]
    for sep in ("。", "！", "？", "；", "，"):
        idx = cut.rfind(sep)
        if idx >= max_chars // 2:
            return cut[:idx + 1]
    return cut.rstrip(" ，、") + "。"


def read_hermes_env_key(name, env_path=HERMES_ENV):
    """Read a secret from %HERMES_HOME%\\.env in-memory without logging or persisting."""
    if not env_path.is_file():
        return ""
    try:
        for line in env_path.read_text(encoding="utf-8", errors="ignore").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            if k.strip() == name:
                return v.strip().strip('"').strip("'")
    except OSError:
        return ""
    return ""


def _creation_flags():
    return getattr(subprocess, "CREATE_NO_WINDOW", 0)


def _now_str():
    return time.strftime("%Y-%m-%d %H:%M:%S")


class TaskStore:
    """Thread-safe persistent ledger for clarified & delegated PC tasks."""

    def __init__(self, path=TASKS_PATH, max_entries=100):
        self.path = Path(path)
        self.max_entries = max_entries
        self._lock = threading.Lock()
        self._tasks = self._load()

    def _load(self):
        if not self.path.is_file():
            return []
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            return data if isinstance(data, list) else []
        except (OSError, ValueError):
            return []

    def _save_locked(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        payload = json.dumps(self._tasks[:self.max_entries], ensure_ascii=False, indent=2)
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=self.path.parent, delete=False
        ) as fh:
            tmp = Path(fh.name)
            fh.write(payload)
        try:
            tmp.replace(self.path)
        finally:
            tmp.unlink(missing_ok=True)

    def create(self, title, scale="medium", status="clarifying", brief=""):
        with self._lock:
            task_id = secrets.token_hex(4)
            entry = {
                "id": task_id,
                "title": (title or "电脑助手任务")[:32],
                "scale": scale if scale in ("small", "medium", "large") else "medium",
                "status": status,
                "created_at": _now_str(),
                "delegated_at": "",
                "finished_at": "",
                "elapsed_ms": 0,
                "dialogue": [],
                "brief": brief,
                "tier": "",
                "result_speech": "",
                "result_full": "",
                "announced": False,
                "events": [],
            }
            self._tasks.insert(0, entry)
            del self._tasks[self.max_entries:]
            self._save_locked()
            return dict(entry)

    def add_dialogue(self, task_id, role, text):
        with self._lock:
            for item in self._tasks:
                if item["id"] == task_id:
                    item["dialogue"].append({"time": time.strftime("%H:%M:%S"), "role": role, "text": text})
                    self._save_locked()
                    return

    def add_event(self, task_id, message):
        with self._lock:
            for item in self._tasks:
                if item["id"] == task_id:
                    item["events"].append(f"[{time.strftime('%H:%M:%S')}] {message}")
                    self._save_locked()
                    return

    def update(self, task_id, **fields):
        with self._lock:
            for item in self._tasks:
                if item["id"] == task_id:
                    item.update(fields)
                    self._save_locked()
                    return dict(item)
        return None

    def get(self, task_id):
        with self._lock:
            for item in self._tasks:
                if item["id"] == task_id:
                    return dict(item)
        return None

    def list_tasks(self):
        with self._lock:
            return [dict(item) for item in self._tasks]

    def clear_finished(self):
        with self._lock:
            self._tasks = [item for item in self._tasks if item["status"] in ("clarifying", "running")]
            self._save_locked()
            return [dict(item) for item in self._tasks]


class FastBrain:
    """Layer 1 front-desk: fast model (~1s) for Q&A, clarification, and delegation."""

    def __init__(self, env_path=HERMES_ENV, timeout=8.0):
        self.env_path = Path(env_path)
        self.timeout = timeout

    async def decide(self, prompt, history, pending_task=None):
        api_key = os.environ.get("DEEPSEEK_API_KEY") or read_hermes_env_key("DEEPSEEK_API_KEY", self.env_path)
        if not api_key:
            return {
                "action": "delegate",
                "scale": "medium",
                "reply": "",
                "ack": _ack_message(prompt),
                "title": prompt[:16],
                "brief": prompt,
            }

        context_lines = []
        if pending_task:
            context_lines.append(f"当前待澄清任务：{pending_task['title']}")
            for turn in pending_task.get("dialogue", [])[-6:]:
                who = "用户" if turn["role"] == "user" else "助手"
                context_lines.append(f"{who}：{turn['text']}")
        user_content = ("\n".join(context_lines) + "\n用户最新说：" + prompt) if context_lines else prompt

        messages = [{"role": "system", "content": FAST_BRAIN_PROMPT}]
        for item in history[-6:]:
            messages.append(item)
        messages.append({"role": "user", "content": user_content})

        def invoke():
            payload = {
                "model": "deepseek-chat",
                "messages": messages,
                "response_format": {"type": "json_object"},
                "max_tokens": 350,
                "temperature": 0.2,
            }
            req = Request(
                DEEPSEEK_API_URL,
                data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
                headers={
                    "Content-Type": "application/json",
                    "Accept": "application/json",
                    "Authorization": "Bearer " + api_key,
                },
                method="POST",
            )
            opener = build_opener(ProxyHandler({}))
            with opener.open(req, timeout=self.timeout) as resp:
                data = json.loads(resp.read().decode("utf-8"))
            raw = data["choices"][0]["message"]["content"]
            return json.loads(raw)

        try:
            started = time.monotonic()
            result = await asyncio.to_thread(invoke)
            ms = round((time.monotonic() - started) * 1000)
            action = result.get("action", "delegate")
            if action not in ("reply", "clarify", "delegate", "cancel"):
                action = "delegate"
            _log(f"fast_brain action={action} scale={result.get('scale', 'medium')} elapsed_ms={ms}")
            return {
                "action": action,
                "scale": result.get("scale", "medium"),
                "reply": str(result.get("reply", "")).strip(),
                "ack": str(result.get("ack", "")).strip() or _ack_message(prompt),
                "title": str(result.get("title", "")).strip() or prompt[:16],
                "brief": str(result.get("brief", "")).strip() or prompt,
            }
        except Exception as error:
            _log(f"fast_brain fallback err={type(error).__name__}")
            return {
                "action": "delegate",
                "scale": "medium",
                "reply": "",
                "ack": _ack_message(prompt),
                "title": prompt[:16],
                "brief": prompt,
            }


class AgentExecutor:
    """Layer 2: 4-tier local AI cascade with emergency API fallback."""

    def __init__(self, dsh_cmd=DSH_CMD, hermes_exe=HERMES_EXE, env_path=HERMES_ENV):
        self.dsh_cmd = Path(dsh_cmd)
        self.hermes_exe = Path(hermes_exe)
        self.env_path = Path(env_path)

    async def _run_antigravity(self, prompt, timeout=50.0):
        from google.antigravity import Agent, CapabilitiesConfig, LocalAgentConfig

        config = LocalAgentConfig(
            system_instructions=VOICE_SYSTEM_PROMPT,
            capabilities=CapabilitiesConfig(),
        )
        chunks = []
        async with asyncio.timeout(timeout):
            async with Agent(config) as agent:
                response = await agent.chat(prompt)
                async for token in response:
                    chunks.append(str(token))
        reply = "".join(chunks).strip()
        if not reply:
            raise RuntimeError("Antigravity 返回空内容")
        return reply

    async def _run_dsh(self, prompt, timeout=60.0):
        if not self.dsh_cmd.is_file():
            raise FileNotFoundError("DeepSeek Harness CLI 未找到")
        full_prompt = f"{VOICE_SYSTEM_PROMPT}\n\n任务交办内容：{prompt}"
        env = dict(os.environ)
        if not env.get("DEEPSEEK_API_KEY"):
            key = read_hermes_env_key("DEEPSEEK_API_KEY", self.env_path)
            if key:
                env["DEEPSEEK_API_KEY"] = key

        def invoke():
            proc = subprocess.run(
                ["cmd.exe", "/c", str(self.dsh_cmd), "--profile", "headless", "-"],
                input=full_prompt,
                capture_output=True, text=True, encoding="utf-8", errors="replace",
                env=env, timeout=timeout, creationflags=_creation_flags(), check=False,
            )
            if proc.returncode != 0:
                raise RuntimeError(f"DSH exit {proc.returncode}")
            return _ANSI_RE.sub("", proc.stdout).strip()

        reply = await asyncio.to_thread(invoke)
        if not reply:
            raise RuntimeError("DSH 返回空内容")
        return reply

    async def _run_hermes(self, prompt, timeout=55.0):
        if not self.hermes_exe.is_file():
            raise FileNotFoundError("Hermes CLI 未找到")
        full_prompt = f"{VOICE_SYSTEM_PROMPT}\n\n任务交办内容：{prompt}"

        def invoke():
            proc = subprocess.run(
                [
                    str(self.hermes_exe), "chat",
                    "--query-file", "-",
                    "--oneshot", "-Q",
                    "--format", "text",
                    "--max-turns", "6",
                    "--run-budget", "48",
                ],
                input=full_prompt, capture_output=True, text=True,
                encoding="utf-8", errors="replace",
                timeout=timeout, creationflags=_creation_flags(), check=False,
            )
            if proc.returncode != 0:
                raise RuntimeError(f"Hermes exit {proc.returncode}")
            return _ANSI_RE.sub("", proc.stdout).strip()

        reply = await asyncio.to_thread(invoke)
        if not reply:
            raise RuntimeError("Hermes 返回空内容")
        return reply

    async def _run_deepseek_api(self, prompt, timeout=20.0):
        api_key = os.environ.get("DEEPSEEK_API_KEY") or read_hermes_env_key("DEEPSEEK_API_KEY", self.env_path)
        if not api_key:
            raise RuntimeError("未找到 DEEPSEEK_API_KEY")

        def invoke():
            payload = {
                "model": "deepseek-chat",
                "messages": [
                    {"role": "system", "content": VOICE_SYSTEM_PROMPT},
                    {"role": "user", "content": prompt},
                ],
                "max_tokens": 350,
            }
            req = Request(
                DEEPSEEK_API_URL,
                data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
                headers={
                    "Content-Type": "application/json",
                    "Accept": "application/json",
                    "Authorization": "Bearer " + api_key,
                },
                method="POST",
            )
            opener = build_opener(ProxyHandler({}))
            with opener.open(req, timeout=timeout) as resp:
                data = json.loads(resp.read().decode("utf-8"))
            return data["choices"][0]["message"]["content"].strip()

        reply = await asyncio.to_thread(invoke)
        if not reply:
            raise RuntimeError("DeepSeek API 返回空内容")
        return reply

    async def execute(self, prompt):
        tiers = (
            ("antigravity", self._run_antigravity),
            ("deepseek-harness", self._run_dsh),
            ("hermes", self._run_hermes),
            ("deepseek-api", self._run_deepseek_api),
        )
        errors = []
        for name, runner in tiers:
            started = time.monotonic()
            try:
                raw = await runner(prompt)
                clean = format_for_speech(raw)
                if not clean:
                    raise RuntimeError("空回复")
                ms = round((time.monotonic() - started) * 1000)
                _log(f"tier={name} ok elapsed_ms={ms}")
                return name, clean, raw.strip()
            except Exception as error:
                ms = round((time.monotonic() - started) * 1000)
                _log(f"tier={name} failed elapsed_ms={ms} err={type(error).__name__}")
                errors.append(f"{name}:{type(error).__name__}")
        raise RuntimeError("全部助手均不可用（" + ", ".join(errors) + "）")


def _ack_message(prompt):
    if "更新" in prompt:
        return "好的，正在为你检查电脑系统更新，完成后我会主动播报结果。"
    if any(k in prompt for k in ("磁盘", "空间", "内存", "cpu", "CPU", "性能")):
        return "好的，正在查看电脑运行状态，完成后我会主动播报结果。"
    return "好的，已经交办给电脑助手处理，完成后我会主动播报结果。"


def post_announce(announce_url, text):
    """Push a completed long-task summary to Studio's /api/announce endpoint."""
    payload = json.dumps({"text": text}, ensure_ascii=False).encode("utf-8")
    req = Request(
        announce_url,
        data=payload,
        headers={"Content-Type": "application/json", "X-LX06": "1"},
        method="POST",
    )
    opener = build_opener(ProxyHandler({}))
    with opener.open(req, timeout=5) as resp:
        return json.loads(resp.read().decode("utf-8"))


class VoiceRouter:
    """Layer 1: Fast-model triage/clarification + async complex delegation."""

    def __init__(self, executor=None, announce_url="http://127.0.0.1:4400/api/announce",
                 fast_timeout=FAST_TIMEOUT, announcer=None, brain=None, store=None):
        self.executor = executor or AgentExecutor()
        self.brain = brain or FastBrain()
        self.store = store or TaskStore()
        self.announce_url = announce_url
        self.fast_timeout = fast_timeout
        self.announcer = announcer or (lambda text: post_announce(self.announce_url, text))
        self.history = []
        self._last_turn_at = 0.0
        self.clarifying_task_id = None
        self.last_task = None
        self._bg_tasks = set()

    async def _run_task(self, task_id, brief, started_mono):
        try:
            tier, speech, full = await self.executor.execute(brief)
            elapsed_ms = round((time.monotonic() - started_mono) * 1000)
            self.store.add_event(task_id, f"执行完成 ({tier}, {elapsed_ms}ms)")
            self.last_task = self.store.update(
                task_id,
                status="done",
                tier=tier,
                result_speech=speech,
                result_full=full,
                finished_at=_now_str(),
                elapsed_ms=elapsed_ms,
            )
            return speech
        except Exception as error:
            elapsed_ms = round((time.monotonic() - started_mono) * 1000)
            msg = "电脑助手暂时无法完成这个请求，请稍后再试。"
            self.store.add_event(task_id, f"执行失败 ({type(error).__name__})")
            self.last_task = self.store.update(
                task_id,
                status="failed",
                result_speech=msg,
                result_full=str(error),
                finished_at=_now_str(),
                elapsed_ms=elapsed_ms,
            )
            return msg

    async def _announce_on_finish(self, task, task_id):
        try:
            reply = await task
            item = self.store.get(task_id)
            if item and not item.get("announced"):
                self.store.update(task_id, announced=True)
                await asyncio.to_thread(self.announcer, reply)
                self.store.add_event(task_id, "已触发音箱主动播报")
                _log(f"announced task={task_id} len={len(reply)}")
        except Exception as error:
            _log(f"announce_failed task={task_id} err={type(error).__name__}")

    def _status_reply(self):
        latest = self.last_task or (self.store.list_tasks()[0] if self.store.list_tasks() else None)
        if not latest:
            return "目前还没有正在进行或刚完成的电脑助手任务。"
        if latest["status"] == "running":
            return f"任务“{latest['title']}”还在后台处理中，完成后我会主动播报。"
        return latest.get("result_speech") or "上一个任务已完成。"

    async def handle_text(self, text):
        prompt = (text or "").strip()
        if not prompt:
            return "请说出你想让电脑助手处理的内容。"

        now = time.monotonic()
        if now - self._last_turn_at > 180:
            self.history.clear()
            self.clarifying_task_id = None
        self._last_turn_at = now

        pending_task = self.store.get(self.clarifying_task_id) if self.clarifying_task_id else None
        if not pending_task and len(prompt) <= 18 and _STATUS_QUERY_RE.search(prompt):
            return self._status_reply()

        decision = await self.brain.decide(prompt, self.history, pending_task=pending_task)
        action = decision["action"]

        if action == "reply":
            reply = format_for_speech(decision["reply"]) or "好的。"
            self.history.extend([{"role": "user", "content": prompt}, {"role": "assistant", "content": reply}])
            del self.history[:-10]
            return reply

        if action == "cancel":
            if pending_task:
                self.store.add_dialogue(pending_task["id"], "user", prompt)
                self.store.add_event(pending_task["id"], "用户取消任务")
                self.store.update(pending_task["id"], status="cancelled", finished_at=_now_str())
                self.clarifying_task_id = None
            reply = format_for_speech(decision["reply"]) or "好的，已取消这个任务。"
            self.history.extend([{"role": "user", "content": prompt}, {"role": "assistant", "content": reply}])
            del self.history[:-10]
            return reply

        if action == "clarify":
            question = format_for_speech(decision["reply"]) or "请再具体说明一下你的要求。"
            if not pending_task:
                pending_task = self.store.create(
                    title=decision["title"],
                    scale=decision["scale"],
                    status="clarifying",
                )
                self.clarifying_task_id = pending_task["id"]
                self.store.add_event(pending_task["id"], "快速模型发起需求澄清")
            self.store.add_dialogue(pending_task["id"], "user", prompt)
            self.store.add_dialogue(pending_task["id"], "assistant", question)
            self.history.extend([{"role": "user", "content": prompt}, {"role": "assistant", "content": question}])
            del self.history[:-10]
            return question

        # action == "delegate"
        brief = decision["brief"] or prompt
        ack = format_for_speech(decision["ack"]) or _ack_message(brief)
        if pending_task:
            task_id = pending_task["id"]
            self.clarifying_task_id = None
            self.store.add_dialogue(task_id, "user", prompt)
            self.store.update(
                task_id,
                title=decision["title"],
                scale=decision["scale"],
                status="running",
                brief=brief,
                delegated_at=_now_str(),
            )
            self.store.add_event(task_id, "澄清完成，已交办复杂模型执行")
        else:
            created = self.store.create(
                title=decision["title"],
                scale=decision["scale"],
                status="running",
                brief=brief,
            )
            task_id = created["id"]
            self.store.add_dialogue(task_id, "user", prompt)
            self.store.update(task_id, delegated_at=_now_str())
            self.store.add_event(task_id, "目标明确，已直接交办复杂模型执行")

        self.last_task = self.store.get(task_id)
        self.history.extend([{"role": "user", "content": prompt}, {"role": "assistant", "content": ack}])
        del self.history[:-10]

        started_mono = time.monotonic()
        task = asyncio.create_task(self._run_task(task_id, brief, started_mono))
        done, _ = await asyncio.wait({task}, timeout=self.fast_timeout)
        if task in done:
            self.store.update(task_id, announced=True)
            return task.result()

        bg = asyncio.create_task(self._announce_on_finish(task, task_id))
        self._bg_tasks.add(bg)
        bg.add_done_callback(self._bg_tasks.discard)
        return ack


def _respond(writer, status, payload):
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    headers = (
        f"HTTP/1.1 {status} {HTTPStatus(status).phrase}\r\n"
        f"Content-Type: application/json; charset=utf-8\r\n"
        f"Content-Length: {len(body)}\r\n"
        f"Cache-Control: no-store\r\nConnection: close\r\n\r\n"
    ).encode("ascii")
    writer.write(headers + body)


class BridgeServer:
    """Layer 3: Loopback-only HTTP webhook server for Studio agent integration."""

    def __init__(self, router, token=""):
        self.router = router
        self.token = token

    async def handle(self, reader, writer):
        try:
            http = h11.Connection(h11.SERVER, max_incomplete_event_size=8192)
            data = bytearray()
            request = None
            async with asyncio.timeout(8):
                while True:
                    event = http.next_event()
                    if event is h11.NEED_DATA:
                        chunk = await reader.read(16384)
                        if not chunk:
                            return
                        http.receive_data(chunk)
                    elif isinstance(event, h11.Request):
                        request = event
                    elif isinstance(event, h11.Data):
                        data.extend(event.data)
                        if len(data) > 65536:
                            _respond(writer, 413, {"error": "Payload too large"})
                            return
                    elif isinstance(event, h11.EndOfMessage):
                        break
                    else:
                        return
            headers = {k.lower(): v for k, v in request.headers}
            if self.token:
                expected = b"Bearer " + self.token.encode("ascii")
                if not secrets.compare_digest(headers.get(b"authorization", b""), expected):
                    _respond(writer, 403, {"error": "Forbidden"})
                    return
            if request.method == b"GET" and request.target == b"/health":
                latest = self.router.last_task
                _respond(writer, 200, {
                    "ok": True,
                    "tiers": ["antigravity", "deepseek-harness", "hermes", "deepseek-api"],
                    "last_task": (
                        {"id": latest["id"], "status": latest["status"], "tier": latest["tier"]}
                        if latest else None
                    ),
                })
                return
            if request.method == b"GET" and request.target == b"/tasks":
                _respond(writer, 200, {"tasks": self.router.store.list_tasks()})
                return
            if request.method == b"POST" and request.target == b"/tasks/clear":
                _respond(writer, 200, {"tasks": self.router.store.clear_finished()})
                return
            if request.method == b"POST" and request.target == b"/webhook":
                payload = json.loads(data.decode("utf-8")) if data else {}
                text = payload.get("text", "") if isinstance(payload, dict) else ""
                reply = await self.router.handle_text(text)
                _respond(writer, 200, {"reply": reply})
                return
            _respond(writer, 404, {"error": "Not found"})
        except (ConnectionError, TimeoutError, h11.RemoteProtocolError):
            return
        except Exception as error:
            _respond(writer, 500, {"error": type(error).__name__})
        finally:
            with suppress(ConnectionError, TimeoutError):
                await asyncio.wait_for(writer.drain(), 2)
            writer.close()


async def start_bridge(port=BRIDGE_PORT, token="", announce_url="http://127.0.0.1:4400/api/announce", router=None):
    server_handler = BridgeServer(router or VoiceRouter(announce_url=announce_url), token=token)
    return await asyncio.start_server(server_handler.handle, "127.0.0.1", port)
