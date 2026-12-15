"""Windows desktop actions for speaker transcripts and spoken replies."""

import asyncio
import ctypes
from ctypes import wintypes
import logging
import os
from pathlib import Path
import re
import shutil
import struct
import subprocess
import unicodedata


MAX_TEXT_LENGTH = 2000
SAMPLE_RATE = 24000
DEFAULT_NEURAL_VOICE = "zh-CN-XiaoxiaoNeural"
KEYEVENTF_UNICODE = 0x0004
KEYEVENTF_KEYUP = 0x0002
INPUT_KEYBOARD = 1
MODIFIER_KEYS = (0x10, 0x11, 0x12, 0x5B, 0x5C)
TOKEN_INTEGRITY_LEVEL = 25
HIGH_INTEGRITY_RID = 0x3000
TOKEN_QUERY = 0x0008
PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
CF_UNICODETEXT = 13
GMEM_MOVEABLE = 0x0002
HWND_MESSAGE = -3


class _KeyboardInput(ctypes.Structure):
    _fields_ = [
        ("virtual_key", wintypes.WORD),
        ("scan_code", wintypes.WORD),
        ("flags", wintypes.DWORD),
        ("time", wintypes.DWORD),
        ("extra_info", ctypes.c_size_t),
    ]


class _MouseInput(ctypes.Structure):
    _fields_ = [
        ("x", wintypes.LONG),
        ("y", wintypes.LONG),
        ("data", wintypes.DWORD),
        ("flags", wintypes.DWORD),
        ("time", wintypes.DWORD),
        ("extra_info", ctypes.c_size_t),
    ]


class _InputEvent(ctypes.Union):
    _fields_ = [("keyboard", _KeyboardInput), ("mouse", _MouseInput)]


class _Input(ctypes.Structure):
    _fields_ = [("kind", wintypes.DWORD), ("event", _InputEvent)]


class _GuiThreadInfo(ctypes.Structure):
    _fields_ = [
        ("size", wintypes.DWORD),
        ("flags", wintypes.DWORD),
        ("active", wintypes.HWND),
        ("focus", wintypes.HWND),
        ("capture", wintypes.HWND),
        ("menu_owner", wintypes.HWND),
        ("move_size", wintypes.HWND),
        ("caret", wintypes.HWND),
        ("caret_rect", wintypes.RECT),
    ]


class _TokenMandatoryLabel(ctypes.Structure):
    _fields_ = [("sid", ctypes.c_void_p), ("attributes", wintypes.DWORD)]


def _bind(dll, name, result, *arguments):
    function = getattr(dll, name)
    function.argtypes = arguments
    function.restype = result
    return function


class _Windows:
    def __init__(self):
        if os.name != "nt":
            raise RuntimeError("此操作需要在交互式 Windows 桌面会话中运行。")
        user = ctypes.WinDLL("user32", use_last_error=True)
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        security = ctypes.WinDLL("advapi32", use_last_error=True)
        self.foreground = _bind(user, "GetForegroundWindow", wintypes.HWND)
        self.window_process = _bind(
            user, "GetWindowThreadProcessId", wintypes.DWORD,
            wintypes.HWND, ctypes.POINTER(wintypes.DWORD),
        )
        self.thread_info = _bind(
            user, "GetGUIThreadInfo", wintypes.BOOL,
            wintypes.DWORD, ctypes.POINTER(_GuiThreadInfo),
        )
        self.key_state = _bind(user, "GetAsyncKeyState", ctypes.c_short, ctypes.c_int)
        self.send = _bind(
            user, "SendInput", wintypes.UINT,
            wintypes.UINT, ctypes.POINTER(_Input), ctypes.c_int,
        )
        self.open_process = _bind(
            kernel, "OpenProcess", wintypes.HANDLE, wintypes.DWORD, wintypes.BOOL, wintypes.DWORD,
        )
        self.close_handle = _bind(kernel, "CloseHandle", wintypes.BOOL, wintypes.HANDLE)
        self.open_token = _bind(
            security, "OpenProcessToken", wintypes.BOOL, wintypes.HANDLE, wintypes.DWORD,
            ctypes.POINTER(wintypes.HANDLE),
        )
        self.get_token_info = _bind(
            security, "GetTokenInformation", wintypes.BOOL, wintypes.HANDLE,
            ctypes.c_int, ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(wintypes.DWORD),
        )
        self.sid_count = _bind(
            security, "GetSidSubAuthorityCount", ctypes.POINTER(wintypes.BYTE), ctypes.c_void_p,
        )
        self.sid_value = _bind(
            security, "GetSidSubAuthority", ctypes.POINTER(wintypes.DWORD),
            ctypes.c_void_p, wintypes.DWORD,
        )
        self.create_window = _bind(
            user, "CreateWindowExW", wintypes.HWND, wintypes.DWORD, wintypes.LPCWSTR,
            wintypes.LPCWSTR, wintypes.DWORD, ctypes.c_int, ctypes.c_int, ctypes.c_int,
            ctypes.c_int, wintypes.HWND, wintypes.HMENU, wintypes.HINSTANCE, ctypes.c_void_p,
        )
        self.destroy_window = _bind(user, "DestroyWindow", wintypes.BOOL, wintypes.HWND)
        self.open_clipboard = _bind(user, "OpenClipboard", wintypes.BOOL, wintypes.HWND)
        self.empty_clipboard = _bind(user, "EmptyClipboard", wintypes.BOOL)
        self.set_clipboard_data = _bind(
            user, "SetClipboardData", wintypes.HANDLE, wintypes.UINT, wintypes.HANDLE,
        )
        self.close_clipboard = _bind(user, "CloseClipboard", wintypes.BOOL)
        self.allocate = _bind(
            kernel, "GlobalAlloc", wintypes.HGLOBAL, wintypes.UINT, ctypes.c_size_t,
        )
        self.lock = _bind(kernel, "GlobalLock", ctypes.c_void_p, wintypes.HGLOBAL)
        self.unlock = _bind(kernel, "GlobalUnlock", wintypes.BOOL, wintypes.HGLOBAL)
        self.free = _bind(kernel, "GlobalFree", wintypes.HGLOBAL, wintypes.HGLOBAL)

    def focused_window(self):
        foreground = self.foreground()
        thread_id = self.window_process(foreground, None) if foreground else 0
        info = _GuiThreadInfo(size=ctypes.sizeof(_GuiThreadInfo))
        if not thread_id or not self.thread_info(thread_id, ctypes.byref(info)):
            raise RuntimeError("请先将光标放到希望输入文字的应用中。")
        focus = info.focus or foreground
        if not focus:
            raise RuntimeError("请先将光标放到希望输入文字的应用中。")
        process_id = wintypes.DWORD()
        if not self.window_process(focus, ctypes.byref(process_id)) or not process_id.value:
            raise RuntimeError("无法确认当前聚焦窗口所属进程。")
        return foreground, focus, process_id.value

    def integrity_level(self, process_id):
        process = self.open_process(PROCESS_QUERY_LIMITED_INFORMATION, False, process_id)
        if not process:
            raise ctypes.WinError(ctypes.get_last_error())
        try:
            token = wintypes.HANDLE()
            if not self.open_token(process, TOKEN_QUERY, ctypes.byref(token)):
                raise ctypes.WinError(ctypes.get_last_error())
            try:
                size = wintypes.DWORD()
                self.get_token_info(token, TOKEN_INTEGRITY_LEVEL, None, 0, ctypes.byref(size))
                if not size.value:
                    raise ctypes.WinError(ctypes.get_last_error())
                buffer = ctypes.create_string_buffer(size.value)
                if not self.get_token_info(
                    token, TOKEN_INTEGRITY_LEVEL, buffer, len(buffer), ctypes.byref(size),
                ):
                    raise ctypes.WinError(ctypes.get_last_error())
                sid = _TokenMandatoryLabel.from_buffer(buffer).sid
                sub_authorities = self.sid_count(sid).contents.value
                return self.sid_value(sid, sub_authorities - 1).contents.value
            finally:
                self.close_handle(token)
        finally:
            self.close_handle(process)


def _validate_text(text):
    if not isinstance(text, str) or not text.strip() or len(text) > MAX_TEXT_LENGTH:
        raise ValueError(f"请输入 1 到 {MAX_TEXT_LENGTH} 个字符。")
    if any(
        unicodedata.category(character) in {"Cc", "Cs"} and character not in "\r\n\t"
        for character in text
    ):
        raise ValueError("文字包含不支持的控制字符。")


def _typing_events(text):
    # A transcript may contain paragraph breaks. Insert spaces so target apps
    # never receive a Return, Tab, or other control keystroke.
    text = re.sub(r"[\r\n\t\u2028\u2029]+", " ", text)
    code_units = list(struct.iter_unpack("<H", text.encode("utf-16-le")))
    events = (_Input * (len(code_units) * 2))()
    for index, (code_unit,) in enumerate(code_units):
        for offset, flags in enumerate((KEYEVENTF_UNICODE, KEYEVENTF_UNICODE | KEYEVENTF_KEYUP)):
            event = events[index * 2 + offset]
            event.kind = INPUT_KEYBOARD
            event.event.keyboard = _KeyboardInput(scan_code=code_unit, flags=flags)
    return events


def type_text(text):
    """Send Unicode text to the current focus without touching the clipboard."""
    _validate_text(text)
    events = _typing_events(text)
    windows = _Windows()
    target = windows.focused_window()
    try:
        target_integrity = windows.integrity_level(target[2])
        own_integrity = windows.integrity_level(os.getpid())
    except OSError as error:
        raise RuntimeError("无法确认聚焦窗口的权限，已取消输入。") from error
    if target_integrity > own_integrity or target_integrity > HIGH_INTEGRITY_RID:
        raise RuntimeError("不向更高权限窗口输入文字。")
    if any(windows.key_state(key) & 0x8000 for key in MODIFIER_KEYS):
        raise RuntimeError("请松开键盘修饰键后再试。")
    if target != windows.focused_window():
        raise RuntimeError("焦点已切换，已取消输入。")
    if windows.send(len(events), events, ctypes.sizeof(_Input)) != len(events):
        raise RuntimeError("Windows 未接受全部文字，请检查聚焦的应用。")


def copy_text(text):
    """Replace the Windows clipboard with Unicode text when explicitly selected."""
    _validate_text(text)
    payload = (text + "\0").encode("utf-16-le")
    windows = _Windows()
    handle = windows.allocate(GMEM_MOVEABLE, len(payload))
    if not handle:
        raise ctypes.WinError(ctypes.get_last_error())
    window = None
    try:
        destination = windows.lock(handle)
        if not destination:
            raise ctypes.WinError(ctypes.get_last_error())
        try:
            ctypes.memmove(destination, payload, len(payload))
        finally:
            windows.unlock(handle)
        # EmptyClipboard needs an owner window before it can receive data.
        window = windows.create_window(0, "STATIC", None, 0, 0, 0, 0, 0, HWND_MESSAGE, None, None, None)
        if not window or not windows.open_clipboard(window):
            raise ctypes.WinError(ctypes.get_last_error())
        try:
            if not windows.empty_clipboard() or not windows.set_clipboard_data(CF_UNICODETEXT, handle):
                raise ctypes.WinError(ctypes.get_last_error())
            handle = None  # Windows owns the memory after SetClipboardData.
        finally:
            windows.close_clipboard()
    finally:
        if window:
            windows.destroy_window(window)
        if handle:
            windows.free(handle)


_SAPI_SCRIPT = r"""
$ErrorActionPreference = 'Stop'
Add-Type -AssemblyName System.Speech
$reader = [IO.StreamReader]::new([Console]::OpenStandardInput(), [Text.Encoding]::UTF8)
$speech = [System.Speech.Synthesis.SpeechSynthesizer]::new()
$output = [IO.MemoryStream]::new()
try {
    $text = $reader.ReadToEnd()
    if ($text -match '[\p{IsCJKUnifiedIdeographs}\p{IsCJKUnifiedIdeographsExtensionA}]') {
        $voice = $speech.GetInstalledVoices() |
            Where-Object { $_.Enabled -and $_.VoiceInfo.Culture.TwoLetterISOLanguageName -eq 'zh' } |
            Select-Object -First 1
        if (-not $voice) { throw 'Install a Chinese Windows SAPI voice.' }
        $speech.SelectVoice($voice.VoiceInfo.Name)
    }
    $format = [System.Speech.AudioFormat.SpeechAudioFormatInfo]::new(
        24000, [System.Speech.AudioFormat.AudioBitsPerSample]::Sixteen,
        [System.Speech.AudioFormat.AudioChannel]::Mono
    )
    $speech.SetOutputToAudioStream($output, $format)
    $speech.Speak($text)
    $speech.SetOutputToNull()
    $raw = [Console]::OpenStandardOutput()
    $output.Position = 0
    $output.CopyTo($raw)
    $raw.Flush()
} finally {
    $output.Dispose()
    $speech.Dispose()
    $reader.Dispose()
}
"""


def synthesize(text):
    """Return raw signed 16-bit little-endian mono PCM at 24 kHz."""
    _validate_text(text)
    if os.name != "nt":
        raise RuntimeError("本地语音合成需要 Windows SAPI。")
    powershell = Path(os.environ["SystemRoot"]) / "System32" / "WindowsPowerShell" / "v1.0" / "powershell.exe"
    command = [str(powershell), "-NoProfile", "-NonInteractive", "-Command", _SAPI_SCRIPT]
    try:
        process = subprocess.run(
            command, input=text.encode("utf-8"), capture_output=True, timeout=45,
            creationflags=subprocess.CREATE_NO_WINDOW, check=False,
        )
    except subprocess.TimeoutExpired as error:
        raise RuntimeError("Windows 本地语音合成超时。") from error
    if process.returncode:
        raise RuntimeError("Windows 本地语音合成失败，请检查是否已安装所需语言的 SAPI 语音。")
    audio = process.stdout
    if not audio or len(audio) % 2 or audio.startswith(b"RIFF"):
        raise RuntimeError("Windows 本地语音合成未返回有效的 PCM 音频。")
    return audio


def _find_ffmpeg():
    found = shutil.which("ffmpeg")
    if found:
        return found
    winget_link = Path(os.environ.get("LOCALAPPDATA", "")) / "Microsoft" / "WinGet" / "Links" / "ffmpeg.exe"
    return str(winget_link) if winget_link.is_file() else ""


def _neural_tts_pcm(text, voice=DEFAULT_NEURAL_VOICE, timeout=8.0):
    import edge_tts

    ffmpeg = _find_ffmpeg()
    if not ffmpeg:
        raise RuntimeError("未找到 ffmpeg。")

    async def collect():
        chunks = bytearray()
        async with asyncio.timeout(timeout):
            comm = edge_tts.Communicate(text, voice)
            async for item in comm.stream():
                if item.get("type") == "audio":
                    chunks.extend(item["data"])
        return bytes(chunks)

    mp3_bytes = asyncio.run(collect())
    if not mp3_bytes:
        raise RuntimeError("神经语音合成未返回音频。")
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    process = subprocess.run(
        [
            ffmpeg, "-hide_banner", "-loglevel", "error",
            "-i", "pipe:0", "-f", "s16le", "-acodec", "pcm_s16le",
            "-ar", str(SAMPLE_RATE), "-ac", "1", "pipe:1",
        ],
        input=mp3_bytes, capture_output=True, timeout=10,
        creationflags=flags, check=False,
    )
    if process.returncode or not process.stdout or len(process.stdout) % 2:
        raise RuntimeError("神经语音解码失败。")
    return process.stdout


def synthesize_speech(text, voice=DEFAULT_NEURAL_VOICE):
    """Synthesize natural neural speech (24 kHz mono PCM), falling back to Windows SAPI."""
    _validate_text(text)
    try:
        return _neural_tts_pcm(text, voice=voice)
    except Exception as error:
        # The service suppresses ordinary SDK warnings. Report the fallback
        # without including reply text or upstream exception details.
        logging.getLogger(__name__).error(
            "Neural speech unavailable (%s); using Windows SAPI.", type(error).__name__
        )
        return synthesize(text)
