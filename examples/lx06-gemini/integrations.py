"""Configured chat and webhook outputs for a recognized speaker utterance."""

import ctypes
from ctypes import wintypes
import http.client
import ipaddress
import json
import os
from pathlib import Path
import tempfile
from typing import Literal
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener

from pydantic import BaseModel, ConfigDict, Field, field_validator


REQUEST_TIMEOUT = 15
MAX_REPLY_BYTES = 1024 * 1024
CRYPTPROTECT_UI_FORBIDDEN = 0x01


def _local_host(host):
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def _url_error(value):
    if any(character.isspace() or ord(character) < 32 or ord(character) == 127 for character in value):
        return "接口地址不能含空白或控制字符。"
    try:
        parsed = urlsplit(value)
        parsed.port  # Validate the optional port's syntax and range.
    except ValueError:
        return "接口地址格式错误。"
    if not parsed.hostname or parsed.username is not None or parsed.password is not None or "#" in value:
        return "请输入不含账号、密码或片段标识的完整接口地址。"
    if parsed.scheme != "https" and (parsed.scheme != "http" or not _local_host(parsed.hostname)):
        return "接口地址必须使用 HTTPS，本机回环地址可使用 HTTP。"
    return None


class Integration(BaseModel):
    model_config = ConfigDict(hide_input_in_errors=True, validate_assignment=True)

    kind: Literal["chat", "webhook"] = "chat"
    url: str = Field(default="", max_length=2048)
    model: str = Field(default="", max_length=200)
    prompt: str = Field(default="你是小爱音箱上的语音助手。用简洁自然的中文回答，适合直接播报。", max_length=4000)
    has_key: bool = False

    @field_validator("url")
    @classmethod
    def validate_url(cls, value):
        value = value.strip()
        if value:
            message = _url_error(value)
            if message:
                raise ValueError(message)
        return value

    @field_validator("model")
    @classmethod
    def trim_model(cls, value):
        return value.strip()


class _DataBlob(ctypes.Structure):
    _fields_ = [("size", wintypes.DWORD), ("data", ctypes.c_void_p)]


def _dpapi(value, encrypt):
    if os.name != "nt":
        raise RuntimeError("保存和使用集成密钥需要 Windows DPAPI。")
    crypt = ctypes.WinDLL("crypt32", use_last_error=True)
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    if encrypt:
        transform = crypt.CryptProtectData
        description_type = wintypes.LPCWSTR
        description = "LX06 Voice Integration"
    else:
        transform = crypt.CryptUnprotectData
        description_type = ctypes.POINTER(wintypes.LPWSTR)
        description = None
    transform.argtypes = (
        ctypes.POINTER(_DataBlob), description_type, ctypes.POINTER(_DataBlob),
        ctypes.c_void_p, ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(_DataBlob),
    )
    transform.restype = wintypes.BOOL
    kernel.LocalFree.argtypes = (ctypes.c_void_p,)
    kernel.LocalFree.restype = ctypes.c_void_p
    source_bytes = ctypes.create_string_buffer(value)
    source = _DataBlob(len(value), ctypes.addressof(source_bytes))
    output = _DataBlob()
    if not transform(
        ctypes.byref(source), description, None, None, None,
        CRYPTPROTECT_UI_FORBIDDEN, ctypes.byref(output),
    ):
        raise RuntimeError("Windows 无法保护或解密集成密钥，请检查当前账户下的密钥配置。")
    try:
        return ctypes.string_at(output.data, output.size)
    finally:
        kernel.LocalFree(output.data)


def save_secret(value: str, path: Path):
    """Store a current-user DPAPI blob atomically, or remove it for an empty key."""
    value = value.strip()
    if not value:
        path.unlink(missing_ok=True)
        return
    if len(value) > 4096 or not value.isascii() or any(not 33 <= ord(char) <= 126 for char in value):
        raise ValueError("集成密钥必须使用不含空白的可打印 ASCII 字符。")
    protected = _dpapi(value.encode("ascii"), encrypt=True)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as handle:
            temporary = Path(handle.name)
            handle.write(protected)
        temporary.replace(path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def _read_key(config, path):
    try:
        protected = path.read_bytes()
    except FileNotFoundError:
        if config.has_key:
            raise RuntimeError("找不到已配置的集成密钥。") from None
        return ""
    except OSError:
        raise RuntimeError("无法读取集成密钥。") from None
    try:
        return _dpapi(protected, encrypt=False).decode("ascii")
    except UnicodeDecodeError:
        raise RuntimeError("集成密钥格式错误，请重新保存。") from None


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, request, response, code, message, headers, url):
        return None


def _post(config, payload, key):
    headers = {"Content-Type": "application/json", "Accept": "application/json"}
    if key:
        headers["Authorization"] = "Bearer " + key
    if urlsplit(config.url).scheme == "http":
        # A loopback HTTP key must stay on the local machine.
        opener = build_opener(ProxyHandler({}), _NoRedirect())
    else:
        opener = build_opener(_NoRedirect())
    try:
        request = Request(
            config.url, data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            headers=headers, method="POST",
        )
        with opener.open(request, timeout=REQUEST_TIMEOUT) as response:
            body = response.read(MAX_REPLY_BYTES + 1)
    except HTTPError as error:
        error.close()
        if 300 <= error.code < 400:
            raise RuntimeError("接口返回了重定向，请直接填写最终地址。") from None
        raise RuntimeError(f"接口请求失败（HTTP {error.code}）。") from None
    except (URLError, OSError, ValueError, http.client.HTTPException):
        raise RuntimeError("无法连接接口，或接口响应超时。") from None
    if len(body) > MAX_REPLY_BYTES:
        raise RuntimeError("接口响应超过 1 MiB。")
    if config.kind == "webhook" and not body.strip():
        return {}
    try:
        result = json.loads(body)
    except (ValueError, RecursionError):
        raise RuntimeError("接口未返回有效的 JSON。") from None
    if not isinstance(result, dict):
        raise RuntimeError("接口 JSON 响应必须是对象。")
    return result


def request_reply(config: Integration, path: Path, history: list[dict], text: str) -> str:
    """Send one recognized utterance. A successful webhook may reply silently."""
    if not config.url:
        raise RuntimeError("请先配置接口地址。")
    problem = _url_error(config.url)
    if problem:
        raise RuntimeError(problem)
    if not text.strip():
        raise RuntimeError("请先提供要发送的文字。")
    if config.kind == "chat":
        if not config.model:
            raise RuntimeError("请先填写聊天模型。")
        messages = [{"role": "system", "content": config.prompt}] if config.prompt else []
        messages.extend(history)
        messages.append({"role": "user", "content": text})
        payload = {"model": config.model, "messages": messages}
    else:
        payload = {"text": text}
    result = _post(config, payload, _read_key(config, path))
    if config.kind == "webhook":
        reply = result.get("reply", "")
    else:
        try:
            reply = result["choices"][0]["message"]["content"]
        except (IndexError, KeyError, TypeError):
            raise RuntimeError("聊天接口没有返回 choices[0].message.content。") from None
    if not isinstance(reply, str):
        raise RuntimeError("接口回复应为文字字符串。")
    return reply.strip()
