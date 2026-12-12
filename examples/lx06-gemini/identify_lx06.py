"""Read the Amlogic USB identification reply on the LX06's original PC port.

Windows x64, Python 3.10+, existing VirtualBox USB monitor v5.
Uses the VirtualBox usbfilter.h / usblib-win.h driver ABI. No virtual machine,
permanent filter, firmware writes, or downloaded executable is required.
"""

import ctypes
from ctypes import wintypes as types
import struct
import argparse
import os
import time
import uuid
from contextlib import contextmanager
from datetime import datetime


def report(message):
    stamp = datetime.now().isoformat(timespec="milliseconds")
    print(f"{stamp} {message}", flush=True)


windows = ctypes.WinDLL("kernel32", use_last_error=True)
open_device = windows.CreateFileW
open_device.argtypes = (types.LPCWSTR, types.DWORD, types.DWORD, types.LPVOID,
                        types.DWORD, types.DWORD, types.HANDLE)
open_device.restype = types.HANDLE
close_device = windows.CloseHandle
close_device.argtypes = (types.HANDLE,)
control = windows.DeviceIoControl
control.argtypes = (types.HANDLE, types.DWORD, types.LPVOID, types.DWORD,
                    types.LPVOID, types.DWORD, ctypes.POINTER(types.DWORD), types.LPVOID)
control.restype = types.BOOL

@contextmanager
def device_handle(path):
    handle = open_device(path, 0xc0000000, 3, None, 3, 0, None)
    if handle == ctypes.c_void_p(-1).value:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        yield handle
    finally:
        close_device(handle)


def driver_request(handle, function, payload, result_size):
    result = ctypes.create_string_buffer(result_size) if result_size else None
    transferred = types.DWORD()
    code = (0x22 << 16) | (2 << 14) | (function << 2)
    if not control(handle, code, payload or None, len(payload), result, result_size,
                   ctypes.byref(transferred), None):
        raise ctypes.WinError(ctypes.get_last_error())
    return result.raw[:transferred.value] if result else b""


monitor_path = r"\\.\VBoxUSBMon"

interface_class = uuid.UUID("00873fdf-cafe-80ee-aa5e-00c04fb1720b")
interface_guid = ctypes.create_string_buffer(interface_class.bytes_le, 16)
configuration = ctypes.WinDLL("cfgmgr32")
get_interfaces = configuration.CM_Get_Device_Interface_ListW
get_interfaces.argtypes = (types.LPVOID, types.LPCWSTR, types.LPWSTR, types.ULONG, types.ULONG)
get_interfaces.restype = types.ULONG
list_storage = ctypes.create_unicode_buffer(4096)

# VirtualBox monitor functions, with filter lifetime limited to this open handle.
GET_MONITOR_VERSION = 0x610
ADD_FILTER = 0x611
REMOVE_FILTER = 0x612
GET_USB_VERSION = 0x60F
GET_USB_DEVICE = 0x603
CLAIM_USB = 0x60B
SEND_USB_REQUEST = 0x607
VENDOR_ID = 0x1B8E
PRODUCT_ID = 0xC003
DEVICE_REVISION = 0x0007
HUB_PORT = int(os.getenv("LX06_USB_PORT", "0"))
USB_REQUEST = struct.Struct("<5IQQI64x")


def connected_interfaces():
    status = get_interfaces(interface_guid, None, list_storage, len(list_storage), 0)
    if status:
        raise OSError(f"USB interface enumeration error {status:#x}")
    entries = list_storage[:].split("\0\0", 1)[0]
    return entries.split("\0") if entries else []


def require_version_5(handle, operation):
    major, minor = struct.unpack("<II", driver_request(handle, operation, b"", 8))
    if major != 5:
        raise RuntimeError(f"Unsupported driver version {major}.{minor}")
    report(f"USB driver version {major}.{minor}")


@contextmanager
def match_speaker(monitor):
    if not 1 <= HUB_PORT <= 255:
        raise ValueError("Set LX06_USB_PORT to the verified local hub port number")
    # Match VID, PID, revision and the port that Windows reported at power-on.
    exact, ignore, capture = 3, 1, 4
    fields = [VENDOR_ID, PRODUCT_ID, DEVICE_REVISION, None, None, None,
              None, HUB_PORT, None, None, None]
    criteria = b"".join(struct.pack("<HH", exact, field) if field is not None
                        else struct.pack("<HH", ignore, 0) for field in fields)
    request = struct.pack("<II", 0x19670408, capture) + criteria + bytes(260)
    result = driver_request(monitor, ADD_FILTER, request, 12)
    rule_id, status = struct.unpack("<Qi", result)
    if status:
        raise RuntimeError(f"Driver rejected temporary USB filter ({status})")
    try:
        yield
    finally:
        result = driver_request(monitor, REMOVE_FILTER, struct.pack("<Q", rule_id), 4)
        status, = struct.unpack("<i", result)
        report(f"Temporary USB filter removal status {status}")


def read_control(device, setup):
    request_type, request, value, index, length = struct.unpack("<BBHHH", setup)
    if (request_type, request, value, index, length) not in (
        (0x80, 6, 0x0100, 0, 18),  # USB GET_DESCRIPTOR, device
        (0xC0, 0x20, 0, 0, 8),    # Amlogic IDENTIFY
    ):
        raise ValueError("Only device descriptor and IDENTIFY reads are permitted")
    transfer = ctypes.create_string_buffer(setup, 8 + length)
    message_type, endpoint, direction_in = 4, 0, 1
    packet = USB_REQUEST.pack(message_type, endpoint, direction_in, 0, 0,
                              len(transfer), ctypes.addressof(transfer), 0)
    response = driver_request(device, SEND_USB_REQUEST, packet, len(packet))
    status, count = USB_REQUEST.unpack(response)[4:6]
    if status != 0 or count != len(transfer):
        raise OSError(f"USB read status {status}, received {count} of {len(transfer)} bytes")
    return transfer.raw[8:]


def identify(path):
    with device_handle(path) as device:
        require_version_5(device, GET_USB_VERSION)
        # Complete the driver's device lookup before claiming its interface.
        driver_request(device, GET_USB_DEVICE, bytes(8), 8)
        claimed = driver_request(device, CLAIM_USB, bytes(2), 2)
        if claimed[1] != 1:
            raise RuntimeError("USB interface busy")
        descriptor = read_control(device, bytes.fromhex("80 06 00 01 00 00 12 00"))
        vendor, product, revision = struct.unpack_from("<HHH", descriptor, 8)
        report(f"Descriptor {vendor:04x}:{product:04x} rev {revision:04x}")
        if (vendor, product, revision) != (VENDOR_ID, PRODUCT_ID, DEVICE_REVISION):
            raise RuntimeError("Different device detected. Stopped before IDENTIFY.")
        version = read_control(device, bytes.fromhex("c0 20 00 00 00 00 08 00"))
        if not any(version) or version == bytes([255]) * 8:
            raise RuntimeError("Empty identification reply")
        report("Amlogic IDENTIFY " + "-".join(str(number) for number in version))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true", help="Test the driver only")
    parser.add_argument("--seconds", type=int, default=240, help="Power-on wait in seconds")
    options = parser.parse_args()
    if ctypes.sizeof(types.HANDLE) != 8 or USB_REQUEST.size != 104:
        raise RuntimeError("Requires 64-bit Windows and 64-bit Python")
    with device_handle(monitor_path) as monitor:
        require_version_5(monitor, GET_MONITOR_VERSION)
        if connected_interfaces():
            raise RuntimeError("Another VirtualBox USB interface is active")
        with match_speaker(monitor):
            if options.check:
                report("Ready. No device I/O.")
                return
            report(f"Waiting for 1b8e:c003 rev 0007 on port {HUB_PORT}")
            deadline = time.monotonic() + options.seconds
            while time.monotonic() < deadline:
                paths = connected_interfaces()
                if len(paths) > 1:
                    raise RuntimeError("Multiple USB interfaces detected")
                if paths:
                    report("USB interface appeared")
                    identify(paths[0])
                    return
                time.sleep(0.005)
            raise SystemExit("No matching VirtualBox USB interface appeared during the wait.")


if __name__ == "__main__":
    main()
