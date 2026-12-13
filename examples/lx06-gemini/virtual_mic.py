"""Send LX06 PCM to an existing Windows virtual audio render endpoint."""

import ctypes
from ctypes import wintypes
import os
import re
import struct
from uuid import UUID


FRAME_BYTES = 640  # 20 ms, 16 kHz, one 16-bit channel
BUFFER_COUNT = 8
WHDR_INQUEUE = 0x10

_DRIVER = "{a8b865dd-2e3d-4094-ad97-e593a70c75d6},8"
_INTERFACE_NAME = "{b3f8fa53-0004-438e-9003-51a46e139bfc},6"
_ENDPOINT_LABEL = "{a45c254e-df1c-4efd-8020-67d146a850e0},2"
_RENDER_KEY = r"SOFTWARE\Microsoft\Windows\CurrentVersion\MMDevices\Audio\Render"
_MIX_FORMAT = "{f19f064d-082c-4e27-bc73-6882a1bb8e4c},0"
_STEAM_DRIVER = r"root\steamstreamingmicrophone"
_ALLOWED_DRIVERS = {
    _STEAM_DRIVER,
    "vbaudiovacwdm",
}


class _WaveFormat(ctypes.Structure):
    _pack_ = 1
    _fields_ = [
        ("format_tag", wintypes.WORD),
        ("channels", wintypes.WORD),
        ("samples_per_second", wintypes.DWORD),
        ("bytes_per_second", wintypes.DWORD),
        ("block_align", wintypes.WORD),
        ("bits_per_sample", wintypes.WORD),
        ("extension_size", wintypes.WORD),
    ]


class _WaveHeader(ctypes.Structure):
    _fields_ = [
        ("data", ctypes.c_void_p),
        ("buffer_length", wintypes.DWORD),
        ("bytes_recorded", wintypes.DWORD),
        ("user", ctypes.c_size_t),
        ("flags", wintypes.DWORD),
        ("loops", wintypes.DWORD),
        ("next", ctypes.c_void_p),
        ("reserved", ctypes.c_size_t),
    ]


def _winmm():
    api = ctypes.WinDLL("winmm")
    handle = wintypes.HANDLE
    api.waveOutGetNumDevs.argtypes = []
    api.waveOutGetNumDevs.restype = wintypes.UINT
    signatures = {
        "waveOutMessage": [handle, wintypes.UINT, ctypes.c_size_t, ctypes.c_size_t],
        "waveOutGetID": [handle, ctypes.POINTER(wintypes.UINT)],
        "waveOutOpen": [
            ctypes.POINTER(handle), wintypes.UINT, ctypes.POINTER(_WaveFormat),
            ctypes.c_size_t, ctypes.c_size_t, wintypes.DWORD,
        ],
        "waveOutPrepareHeader": [handle, ctypes.POINTER(_WaveHeader), wintypes.UINT],
        "waveOutWrite": [handle, ctypes.POINTER(_WaveHeader), wintypes.UINT],
        "waveOutUnprepareHeader": [handle, ctypes.POINTER(_WaveHeader), wintypes.UINT],
        "waveOutReset": [handle],
        "waveOutClose": [handle],
    }
    for name, args in signatures.items():
        function = getattr(api, name)
        function.argtypes = args
        function.restype = wintypes.UINT
    return api


def _endpoint_id(api, device):
    # DRV_QUERYFUNCTIONINSTANCEIDSIZE and DRV_QUERYFUNCTIONINSTANCEID.
    size = wintypes.DWORD()
    if api.waveOutMessage(device, 0x812, ctypes.addressof(size), 0):
        return None
    if not 4 <= size.value <= 2048 or size.value % 2:
        return None
    name = ctypes.create_unicode_buffer(size.value // 2)
    if api.waveOutMessage(device, 0x811, ctypes.addressof(name), size.value):
        return None
    return name.value


def _render_name(endpoint):
    import winreg

    match = re.fullmatch(r"\{0\.0\.0\.00000000\}\.(\{[0-9a-fA-F-]{36}\})", endpoint or "")
    if match is None:
        return None
    path = _RENDER_KEY + "\\" + match[1] + r"\Properties"
    try:
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, path) as key:
            driver, _ = winreg.QueryValueEx(key, _DRIVER)
            if not isinstance(driver, str) or driver.casefold() not in _ALLOWED_DRIVERS:
                return None
            interface, _ = winreg.QueryValueEx(key, _INTERFACE_NAME)
            label, _ = winreg.QueryValueEx(key, _ENDPOINT_LABEL)
    except OSError:
        return None
    return f"{label} ({interface})"


def _targets(api):
    targets = {}
    for number in range(api.waveOutGetNumDevs()):
        endpoint = _endpoint_id(api, number)
        name = _render_name(endpoint)
        if name:
            targets.setdefault(name, []).append((number, endpoint))
    # A name that matches two virtual devices cannot unambiguously select one.
    return {name: values[0] for name, values in targets.items() if len(values) == 1}


def devices() -> list[str]:
    """Report names of supported render devices without opening an audio stream."""
    return sorted(_targets(_winmm())) if os.name == "nt" else []


def _check(operation, result):
    if result:
        raise OSError(f"{operation} failed (WinMM code {result})")


def _steam_capture_format():
    import winreg

    formats = []
    path = _RENDER_KEY.removesuffix("Render") + "Capture"
    with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, path) as capture:
        for index in range(winreg.QueryInfoKey(capture)[0]):
            endpoint = winreg.EnumKey(capture, index)
            try:
                with winreg.OpenKey(capture, endpoint) as device, winreg.OpenKey(device, "Properties") as props:
                    if winreg.QueryValueEx(device, "DeviceState")[0] != 1:
                        continue
                    driver = winreg.QueryValueEx(props, _DRIVER)[0]
                    if driver.casefold() == _STEAM_DRIVER:
                        formats.append(winreg.QueryValueEx(props, _MIX_FORMAT)[0][8:])
            except (FileNotFoundError, AttributeError):
                continue
    if len(formats) != 1:
        raise OSError("Expected one active Steam Streaming Microphone input.")
    return formats[0]


def _guid(value):
    return (ctypes.c_ubyte * 16).from_buffer_copy(UUID(value).bytes_le)


def _com_method(interface, index, result_type, *arguments):
    pointer = ctypes.c_void_p
    table = ctypes.cast(interface, ctypes.POINTER(ctypes.POINTER(pointer))).contents
    return ctypes.WINFUNCTYPE(result_type, pointer, *arguments)(table[index])


def _wasapi_check(operation, result):
    if result < 0:
        raise OSError(f"{operation} failed (WASAPI code {result & 0xffffffff:08x})")


def _resample(frame, rate, bits, previous):
    """Interpolate at the Steam input's sample rate with continuity between frames."""
    samples = (previous, *struct.unpack("<320h", frame))
    count = rate // 50
    output = []
    for index in range(count):
        source, fraction = divmod(index * 320, count)
        value = samples[source] * (count - fraction) + samples[source + 1] * fraction
        output.append(round(value / count) << (bits - 16))
    packed = struct.pack(f"<{count}{'i' if bits == 32 else 'h'}", *output)
    return packed, samples[-1]


class _SteamExclusive:
    """Match the capture mix to avoid the Steam pair's shared-mode pitch shift."""

    def __init__(self, endpoint):
        capture_format = _steam_capture_format()
        if len(capture_format) < 18:
            raise OSError("The Steam capture format is incomplete.")
        tag, channels, self.rate, _, self.align, self.bits, size = struct.unpack_from(
            "<HHIIHHH", capture_format,
        )
        pcm = bytes(_guid("00000001-0000-0010-8000-00aa00389b71"))
        is_pcm = tag == 1 or (tag == 0xfffe and capture_format[24:40] == pcm)
        if (not is_pcm or channels != 1 or self.bits not in (16, 32)
                or self.align != self.bits // 8 or self.rate % 50
                or len(capture_format) < 18 + size):
            raise OSError("Steam capture mix must be mono PCM16 or PCM32.")
        self.previous = 0
        self.started = False
        self.owns_apartment = False
        pointer = ctypes.c_void_p
        status = ctypes.c_long
        uint = wintypes.UINT
        self.audio = pointer()
        self.render = pointer()
        enumerator = pointer()
        device = pointer()
        self.com = ctypes.WinDLL("ole32")
        self.com.CoInitializeEx.argtypes = [pointer, uint]
        self.com.CoInitializeEx.restype = status
        self.com.CoUninitialize.argtypes = []
        self.com.CoUninitialize.restype = None
        self.com.CoCreateInstance.argtypes = [pointer, pointer, uint, pointer, ctypes.POINTER(pointer)]
        self.com.CoCreateInstance.restype = status
        try:
            result = self.com.CoInitializeEx(None, 0)
            if (result & 0xffffffff) != 0x80010106:  # A pre-existing STA can also use Core Audio.
                _wasapi_check("CoInitializeEx", result)
                self.owns_apartment = True
            enumeration_class = _guid("bcde0395-e52f-467c-8e3d-c4579291692e")
            enumeration_interface = _guid("a95664d2-9614-4f35-a746-de8db63617e6")
            audio_interface = _guid("1cb9ad4c-dbfa-4c32-b178-c2f568a703b2")
            render_interface = _guid("f294acfc-3146-4483-a7bf-addca7c260e2")
            _wasapi_check("Create the Core Audio device enumerator", self.com.CoCreateInstance(
                ctypes.byref(enumeration_class), None, 1, ctypes.byref(enumeration_interface),
                ctypes.byref(enumerator),
            ))
            get_device = _com_method(enumerator, 5, status, wintypes.LPCWSTR, ctypes.POINTER(pointer))
            _wasapi_check("Open the selected Steam endpoint", get_device(
                enumerator, endpoint, ctypes.byref(device),
            ))
            activate = _com_method(device, 3, status, pointer, uint, pointer, ctypes.POINTER(pointer))
            _wasapi_check("Activate the Steam audio client", activate(
                device, ctypes.byref(audio_interface), 1, None, ctypes.byref(self.audio),
            ))
            audio_format = ctypes.create_string_buffer(capture_format)
            supports_format = _com_method(self.audio, 7, status, ctypes.c_int, pointer, pointer)
            _wasapi_check("Check the Steam capture format on exclusive render", supports_format(
                self.audio, 1, audio_format, None,
            ))
            initialize = _com_method(
                self.audio, 3, status, ctypes.c_int, wintypes.DWORD, ctypes.c_int64, ctypes.c_int64,
                pointer, pointer,
            )
            _wasapi_check("Start exclusive Steam rendering", initialize(
                self.audio, 1, 0, 1_000_000, 0, audio_format, None,
            ))
            frame_capacity = uint()
            buffer_size = _com_method(self.audio, 4, status, ctypes.POINTER(uint))
            _wasapi_check("Read the Steam audio buffer size", buffer_size(
                self.audio, ctypes.byref(frame_capacity),
            ))
            self.capacity = frame_capacity.value
            self.frame_samples = self.rate // 50
            if self.capacity < self.frame_samples * 2:
                raise OSError("The Steam render buffer cannot hold two 20 ms frames.")
            get_service = _com_method(self.audio, 14, status, pointer, ctypes.POINTER(pointer))
            _wasapi_check("Acquire the Steam render buffer", get_service(
                self.audio, ctypes.byref(render_interface), ctypes.byref(self.render),
            ))
            self.get_padding = _com_method(self.audio, 6, status, ctypes.POINTER(uint))
            self.start = _com_method(self.audio, 10, status)
            self.stop = _com_method(self.audio, 11, status)
            self.get_buffer = _com_method(self.render, 3, status, uint, ctypes.POINTER(pointer))
            self.release_buffer = _com_method(self.render, 4, status, uint, wintypes.DWORD)
        except BaseException:
            self._release()
            raise
        finally:
            for interface in (device, enumerator):
                if interface:
                    _com_method(interface, 2, wintypes.ULONG)(interface)
            if not self.render and self.owns_apartment:
                self.com.CoUninitialize()
                self.owns_apartment = False

    def write(self, frame):
        if not self.render:
            raise OSError("Virtual microphone is closed.")
        frames = self.frame_samples if self.started else self.frame_samples * 2
        padding = wintypes.UINT()
        _wasapi_check("Read Steam render buffer usage", self.get_padding(
            self.audio, ctypes.byref(padding),
        ))
        if frames > self.capacity - padding.value:
            return False
        data, self.previous = _resample(frame, self.rate, self.bits, self.previous)
        if not self.started:
            data = bytes(len(data)) + data
        destination = ctypes.c_void_p()
        _wasapi_check("Reserve Steam render samples", self.get_buffer(
            self.render, frames, ctypes.byref(destination),
        ))
        ctypes.memmove(destination, data, len(data))
        _wasapi_check("Submit Steam render samples", self.release_buffer(self.render, frames, 0))
        if not self.started:
            _wasapi_check("Play Steam render samples", self.start(self.audio))
            self.started = True
        return True

    def _release(self):
        for interface in (self.render, self.audio):
            if interface:
                _com_method(interface, 2, wintypes.ULONG)(interface)
        self.render = self.audio = ctypes.c_void_p()

    def close(self):
        try:
            if self.started:
                _wasapi_check("Stop the Steam render stream", self.stop(self.audio))
        finally:
            self.started = False
            self._release()
            if self.owns_apartment:
                self.com.CoUninitialize()
                self.owns_apartment = False


class VirtualMic:
    """Render into an explicitly selected virtual microphone connection."""

    def __init__(self, name: str):
        if os.name != "nt":
            raise OSError("Virtual microphone routing requires Windows.")
        self._api = _winmm()
        selection = _targets(self._api).get(name)
        if selection is None:
            raise ValueError("Select an available virtual microphone output.")
        number, endpoint = selection
        self._exclusive = None
        if name.endswith("(Steam Streaming Microphone)"):
            self._exclusive = _SteamExclusive(endpoint)
            return
        self._handle = wintypes.HANDLE()
        self._buffers = []
        audio_format = _WaveFormat(1, 1, 16000, 32000, 2, 16, 0)
        _check("waveOutOpen", self._api.waveOutOpen(
            ctypes.byref(self._handle), number, ctypes.byref(audio_format), 0, 0, 0,
        ))
        try:
            opened_number = wintypes.UINT()
            _check("waveOutGetID", self._api.waveOutGetID(self._handle, ctypes.byref(opened_number)))
            if _endpoint_id(self._api, opened_number.value) != endpoint:
                raise OSError("The Windows output device changed while opening it.")
            for _ in range(BUFFER_COUNT):
                storage = ctypes.create_string_buffer(FRAME_BYTES)
                header = _WaveHeader(ctypes.addressof(storage), FRAME_BYTES)
                _check("waveOutPrepareHeader", self._api.waveOutPrepareHeader(
                    self._handle, ctypes.byref(header), ctypes.sizeof(header),
                ))
                self._buffers.append((storage, header))
        except BaseException:
            self.close()
            raise

    def write(self, frame: bytes) -> bool:
        """Queue one frame, returning False if Windows is still playing the prior buffers."""
        if not isinstance(frame, bytes) or len(frame) != FRAME_BYTES:
            raise ValueError("Expected a 20 ms mono S16LE frame at 16 kHz.")
        if self._exclusive is not None:
            return self._exclusive.write(frame)
        if not self._handle:
            raise OSError("Virtual microphone is closed.")
        for storage, header in self._buffers:
            if not header.flags & WHDR_INQUEUE:
                ctypes.memmove(storage, frame, FRAME_BYTES)
                _check("waveOutWrite", self._api.waveOutWrite(
                    self._handle, ctypes.byref(header), ctypes.sizeof(header),
                ))
                return True
        return False

    def close(self):
        """Discard queued audio and release the Windows device."""
        if self._exclusive is not None:
            self._exclusive.close()
            return
        if not self._handle:
            return
        _check("waveOutReset", self._api.waveOutReset(self._handle))
        while self._buffers:
            _, header = self._buffers[-1]
            _check("waveOutUnprepareHeader", self._api.waveOutUnprepareHeader(
                self._handle, ctypes.byref(header), ctypes.sizeof(header),
            ))
            self._buffers.pop()
        _check("waveOutClose", self._api.waveOutClose(self._handle))
        self._handle = None
