"""Verify only the Steam virtual endpoints using a short synthetic signal."""

from array import array
import ctypes
from ctypes import wintypes
import json
import math
import os
import re
import struct
import time

import virtual_mic


RATE = 16000
FREQUENCIES = (700, 1300)
STEAM_DRIVER = r"root\steamstreamingmicrophone"
STEAM_NAME = "Steam Streaming Microphone"
DEVICE_FORMAT = "{f19f064d-082c-4e27-bc73-6882a1bb8e4c},0"


def steam_capture(api):
    import winreg

    names = []
    for number in range(api.waveInGetNumDevs()):
        endpoint = capture_id(api, number)
        match = re.fullmatch(r"\{0\.0\.1\.00000000\}\.(\{[0-9a-fA-F-]{36}\})", endpoint or "")
        if match is None:
            continue
        path = (virtual_mic._RENDER_KEY.removesuffix("Render") + "Capture\\"
                + match[1] + r"\Properties")
        try:
            with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, path) as key:
                driver, _ = winreg.QueryValueEx(key, virtual_mic._DRIVER)
                name, _ = winreg.QueryValueEx(key, virtual_mic._INTERFACE_NAME)
        except OSError:
            continue
        if driver.casefold() == STEAM_DRIVER and name == STEAM_NAME:
            names.append((number, endpoint))
    if len(names) != 1:
        raise RuntimeError("Expected exactly one Steam Streaming Microphone capture endpoint.")
    return names[0]


def capture_id(api, number):
    size = wintypes.DWORD()
    if api.waveInMessage(number, 0x812, ctypes.addressof(size), 0):
        return None
    if not 4 <= size.value <= 2048 or size.value % 2:
        return None
    name = ctypes.create_unicode_buffer(size.value // 2)
    if api.waveInMessage(number, 0x811, ctypes.addressof(name), size.value):
        return None
    return name.value


def measure(signal, frequencies):
    window = RATE // 10
    measurements = {}
    for frequency in frequencies:
        phase = 2 * math.pi * frequency / RATE
        cosine = [math.cos(phase * index) for index in range(window)]
        sine = [math.sin(phase * index) for index in range(window)]
        peaks = []
        for start in range(0, len(signal) - window + 1, window // 2):
            chunk = signal[start:start + window]
            real = sum(value * reference for value, reference in zip(chunk, cosine))
            imaginary = sum(value * reference for value, reference in zip(chunk, sine))
            amplitude = 2 * math.hypot(real, imaginary) / window
            power = sum(value * value for value in chunk)
            fraction = min(1.0, amplitude * amplitude * window / (2 * power)) if power else 0
            peaks.append((amplitude, fraction))
        amplitude, fraction = max(peaks, default=(0, 0))
        measurements[str(frequency)] = {
            "peak_amplitude": round(amplitude, 2),
            "fraction_of_window_power": round(fraction, 3),
        }
    return measurements


def tone_durations(signal):
    window = RATE // 50
    durations = {}
    for frequency in FREQUENCIES:
        phase = 2 * math.pi * frequency / RATE
        reference = [complex(math.cos(phase * index), math.sin(phase * index))
                     for index in range(window)]
        blocks = 0
        for start in range(0, len(signal) - window + 1, window):
            chunk = signal[start:start + window]
            projection = sum(value * expected for value, expected in zip(chunk, reference))
            power = sum(value * value for value in chunk)
            if power and abs(projection) > max(window * 25, math.sqrt(power * window / 4)):
                blocks += 1
        durations[str(frequency)] = round(blocks * window / RATE, 2)
    return durations


def mix_format(kind, endpoint):
    import winreg

    guid = endpoint.rsplit(".", 1)[-1]
    path = virtual_mic._RENDER_KEY.removesuffix("Render") + kind + "\\" + guid + r"\Properties"
    with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, path) as key:
        blob, _ = winreg.QueryValueEx(key, DEVICE_FORMAT)
    # Registry property serialization has an eight-byte header before WAVEFORMATEX.
    _, channels, rate = struct.unpack_from("<HHI", blob, 8)
    return {"channels": channels, "rate": rate}


def run():
    if os.name != "nt":
        raise OSError("This verification requires Windows.")
    api = virtual_mic._winmm()
    handle_type = wintypes.HANDLE
    api.waveInGetNumDevs.argtypes = []
    api.waveInGetNumDevs.restype = wintypes.UINT
    signatures = {
        "waveInMessage": [handle_type, wintypes.UINT, ctypes.c_size_t, ctypes.c_size_t],
        "waveInGetID": [handle_type, ctypes.POINTER(wintypes.UINT)],
        "waveInOpen": [
            ctypes.POINTER(handle_type), wintypes.UINT, ctypes.POINTER(virtual_mic._WaveFormat),
            ctypes.c_size_t, ctypes.c_size_t, wintypes.DWORD,
        ],
        "waveInPrepareHeader": [handle_type, ctypes.POINTER(virtual_mic._WaveHeader), wintypes.UINT],
        "waveInAddBuffer": [handle_type, ctypes.POINTER(virtual_mic._WaveHeader), wintypes.UINT],
        "waveInUnprepareHeader": [handle_type, ctypes.POINTER(virtual_mic._WaveHeader), wintypes.UINT],
        "waveInStart": [handle_type],
        "waveInReset": [handle_type],
        "waveInClose": [handle_type],
    }
    for name, args in signatures.items():
        function = getattr(api, name)
        function.argtypes = args
        function.restype = wintypes.UINT

    outputs = [
        (name, endpoint) for name, (_, endpoint) in virtual_mic._targets(api).items()
        if name.endswith(f"({STEAM_NAME})")
    ]
    if len(outputs) != 1:
        raise RuntimeError("Expected exactly one Steam Streaming Microphone render endpoint.")
    output_name, render_endpoint = outputs[0]
    number, endpoint = steam_capture(api)
    render_mix = mix_format("Render", render_endpoint)
    capture_mix = mix_format("Capture", endpoint)
    output = virtual_mic.VirtualMic(output_name)
    handle = handle_type()
    storage = ctypes.create_string_buffer(RATE * 2 * 3)
    header = virtual_mic._WaveHeader(ctypes.addressof(storage), len(storage))
    header_size = ctypes.sizeof(header)
    audio_format = virtual_mic._WaveFormat(1, 1, RATE, RATE * 2, 2, 16, 0)
    prepared = False
    queued_frames = 0
    check = virtual_mic._check
    try:
        check("waveInOpen", api.waveInOpen(
            ctypes.byref(handle), number, ctypes.byref(audio_format), 0, 0, 0,
        ))
        opened_number = wintypes.UINT()
        check("waveInGetID", api.waveInGetID(handle, ctypes.byref(opened_number)))
        if capture_id(api, opened_number.value) != endpoint:
            raise OSError("The selected Steam capture endpoint changed while opening it.")
        check("waveInPrepareHeader", api.waveInPrepareHeader(handle, ctypes.byref(header), header_size))
        prepared = True
        check("waveInAddBuffer", api.waveInAddBuffer(handle, ctypes.byref(header), header_size))
        check("waveInStart", api.waveInStart(handle))
        start = time.monotonic()
        for frame_number in range(65):
            frequency = 0
            if 10 <= frame_number < 55:
                frequency = FREQUENCIES[0 if frame_number < 33 else 1]
            pcm = array("h", (
                round(400 * math.sin(2 * math.pi * frequency * sample / RATE))
                for sample in range(320)
            ))
            queued_frames += output.write(pcm.tobytes())
            time.sleep(max(0, start + (frame_number + 1) * 0.02 - time.monotonic()))
        time.sleep(0.25)
    finally:
        try:
            if handle:
                check("waveInReset", api.waveInReset(handle))
                if prepared:
                    check("waveInUnprepareHeader", api.waveInUnprepareHeader(
                        handle, ctypes.byref(header), header_size,
                    ))
                check("waveInClose", api.waveInClose(handle))
        finally:
            output.close()
    pcm = array("h", storage.raw[:header.bytes_recorded])
    durations = tone_durations(pcm)
    results = {
        "queued_frames": queued_frames,
        "captured_samples": len(pcm),
        "rms": round(math.sqrt(sum(value * value for value in pcm) / max(1, len(pcm))), 2),
        "render_mix_format": render_mix,
        "capture_mix_format": capture_mix,
        "frequencies": measure(pcm, FREQUENCIES),
        "tone_durations_seconds": durations,
    }
    correct_frequencies = all(data["peak_amplitude"] >= 5 and data["fraction_of_window_power"] >= 0.5
                              for data in results["frequencies"].values())
    correct_durations = all(abs(durations[str(frequency)] - expected) <= 0.08
                            for frequency, expected in zip(FREQUENCIES, (0.46, 0.44)))
    results["passed"] = correct_frequencies and correct_durations and queued_frames == 65
    if not results["passed"]:
        render_samples_per_second = render_mix["rate"] * render_mix["channels"]
        capture_samples_per_second = capture_mix["rate"] * capture_mix["channels"]
        ratio = capture_samples_per_second / render_samples_per_second
        if ratio != 1:
            shifted = [round(frequency * ratio, 2) for frequency in FREQUENCIES]
            results["frequencies_if_samples_are_reinterpreted"] = measure(pcm, shifted)
    print(json.dumps(results, indent=2))
    return results["passed"]


if __name__ == "__main__":
    raise SystemExit(0 if run() else 1)
