"""Back up the two LX06 SquashFS filesystems to this PC, without writing flash.

The two USB storage requests are limited to system0 and system1. No support
for arbitrary commands, memory access, boot changes or personal data export.
The USB packet sizes follow Amlogic update's ReadMedia and bulk status format.
"""

import argparse
import ctypes
from datetime import datetime
import hashlib
import json
from pathlib import Path
import struct
import time

import identify_lx06 as usb


SYSTEMS = ("system1", "system0")
PAGE = 4096
MEDIA_SLOT = 16 * PAGE
USB_READ = 4 * PAGE
MAX_SIZE = 64 * 1024 * 1024
SELECT_CONFIGURATION = 0x60A
EXPECTED_ID = bytes.fromhex("00 07 00 10 00 00 00 00")


def check_device(device):
    usb.require_version_5(device, usb.GET_USB_VERSION)
    usb.driver_request(device, usb.GET_USB_DEVICE, bytes(8), 8)
    claimed = usb.driver_request(device, usb.CLAIM_USB, bytes(2), 2)
    if claimed[1] != 1:
        raise RuntimeError("USB interface is busy")
    descriptor = usb.read_control(device, bytes.fromhex("80 06 00 01 00 00 12 00"))
    identity = struct.unpack_from("<HHH", descriptor, 8)
    if identity != (usb.VENDOR_ID, usb.PRODUCT_ID, usb.DEVICE_REVISION):
        raise RuntimeError("Unexpected USB device")


def transfer(device, buffer, *, endpoint=0, incoming=True, short_ok=False):
    # Only control messages and bulk IN are used. Never send bulk data.
    if endpoint and not incoming:
        raise ValueError("Bulk writes are not permitted")
    packet = usb.USB_REQUEST.pack(
        2 if endpoint else 4, endpoint, 1 if incoming else 2, int(short_ok), 0,
        len(buffer), ctypes.addressof(buffer), 0
    )
    result = usb.driver_request(device, usb.SEND_USB_REQUEST, packet, len(packet))
    status, count = usb.USB_REQUEST.unpack(result)[4:6]
    if status or count > len(buffer) or (not short_ok and count != len(buffer)):
        raise OSError(f"Endpoint {endpoint}: USB status {status}, {count}/{len(buffer)} bytes")
    return buffer.raw[:count]


def bulk_endpoint(device):
    def configuration(length):
        setup = struct.pack("<BBHHH", 0x80, 6, 0x0200, 0, length)
        return transfer(device, ctypes.create_string_buffer(setup, length + 8))[8:]

    header = configuration(9)
    total = int.from_bytes(header[2:4], "little")
    if header[:2] != b"\x09\x02" or not 9 <= total <= 1024 or header[5] != 1:
        raise ValueError("Unexpected USB configuration")
    descriptors = configuration(total)
    position = 0
    inputs = []
    while position < total:
        length, kind = descriptors[position:position + 2]
        if length < 2 or position + length > total:
            raise ValueError("Invalid USB descriptor")
        if kind == 5 and length >= 7:
            address, attributes = descriptors[position + 2:position + 4]
            if address & 0x80 and attributes & 3 == 2:
                inputs.append(address & 15)
        position += length
    if len(inputs) != 1 or not inputs[0]:
        raise ValueError(f"Expected one USB bulk input, got {inputs}")
    # Amlogic starts its host identification timer on SET_CONFIGURATION.
    # Send IDENTIFY after the last configuration change for this connection.
    usb.driver_request(device, SELECT_CONFIGURATION, bytes([header[5]]), 0)
    version = usb.read_control(device, bytes.fromhex("c0 20 00 00 00 00 08 00"))
    if version != EXPECTED_ID:
        raise RuntimeError("Amlogic identification differs from the verified LX06")
    usb.report("LX06 USB 1b8e:c003 rev 0007, IDENTIFY 0-7-0-16-0-0-0-0")
    usb.report(f"USB bulk IN endpoint {inputs[0]}")
    return inputs[0]


def request_status(device, endpoint, system, size):
    if system not in SYSTEMS:
        raise ValueError("Only the LX06 system filesystems are in scope")
    if type(size) is not int or not PAGE <= size <= MAX_SIZE or size % PAGE:
        raise ValueError("Invalid backup length")
    query = f"upload store {system} normal {size:#x}"
    setup = struct.pack("<BBHHH", 0x40, 0x34, 0, 2, 64)
    message = setup + query.encode("ascii").ljust(64, b"\0")
    transfer(device, ctypes.create_string_buffer(message, len(message)), incoming=False)
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        reply = transfer(device, ctypes.create_string_buffer(512),
                         endpoint=endpoint, short_ok=True).split(b"\0", 1)[0]
        if reply.startswith(b"Continue:34"):
            continue
        if not reply.lower().startswith(b"success"):
            raise RuntimeError(f"{query} was not accepted: {reply[:90]!r}")
        return
    raise TimeoutError(f"No completion status for {system}")


def read_image(device, endpoint, system, length, partial=None):
    request_status(device, endpoint, system, length)
    result = bytearray()
    while len(result) < length:
        amount = min(MEDIA_SLOT, length - len(result))
        setup = struct.pack("<BBHHH", 0xC0, 0x33, PAGE, amount // PAGE, 16)
        try:
            # Amlogic reports the slot size in the control reply. A shorter
            # host USB read does not advance the device to the next slot.
            reply = transfer(device, ctypes.create_string_buffer(setup, 24), short_ok=True)[8:]
            if len(reply) < 8:
                raise OSError(f"Truncated media header ({len(reply)} bytes)")
            signature, remaining = struct.unpack_from("<II", reply)
            if signature != 0xEFE8 or not 0 < remaining <= amount:
                raise OSError(f"Unexpected media header {signature:#x}, size {remaining}")
            while remaining:
                size = min(remaining, USB_READ)
                block = transfer(device, ctypes.create_string_buffer(size), endpoint=endpoint)
                result.extend(block)
                remaining -= len(block)
        except OSError:
            usb.report(f"{system} interrupted at {len(result)} of {length} bytes")
            if partial and result:
                with partial.open("xb") as stream:
                    stream.write(result)
            raise
        if len(result) % (8 * 1024 * 1024) == 0:
            usb.report(f"{system}: {len(result)} of {length} bytes")
    return result


def filesystem_size(header):
    if header[:4] != b"hsqs" or struct.unpack_from("<HH", header, 28) != (4, 0):
        raise ValueError("No SquashFS 4.0 superblock in this slot")
    used, = struct.unpack_from("<Q", header, 40)
    if not PAGE <= used <= MAX_SIZE:
        raise ValueError("Invalid SquashFS length")
    return used


def save_system(device, endpoint, system, directory):
    usb.report(f"Reading the {system} SquashFS superblock")
    header = read_image(device, endpoint, system, PAGE)
    used = filesystem_size(header)
    length = (used + PAGE - 1) // PAGE * PAGE
    scope = "SquashFS including page padding"
    usb.report(f"{system}: {scope}, {length} bytes, SquashFS uses {used}")
    hashes = []
    for pass_number in (1, 2):
        partial = directory / f"{system}-pass{pass_number}.partial"
        image = read_image(device, endpoint, system, length, partial)
        if image[:PAGE] != header or len(image) != length:
            raise ValueError(f"{system} header or length changed")
        digest = hashlib.sha256(image).hexdigest()
        hashes.append(digest)
        usb.report(f"{system} pass {pass_number} SHA256 {digest}")
        if pass_number == 1:
            pending = directory / f"{system}.unverified"
            with pending.open("xb") as stream:
                stream.write(image)
    if hashes[0] != hashes[1] or hashlib.sha256(pending.read_bytes()).hexdigest() != hashes[0]:
        raise ValueError(f"{system} verification failed")
    saved = pending.with_suffix(".squashfs")
    pending.rename(saved)
    return {"file": saved.name, "scope": scope, "bytes": length,
            "squashfs_bytes_used": used, "sha256_passes": hashes}


def backup(path, directory):
    with usb.device_handle(path) as device:
        check_device(device)
        endpoint = bulk_endpoint(device)
        for system in SYSTEMS:
            record = save_system(device, endpoint, system, directory)
            with (directory / f"{system}.json").open("x", encoding="utf-8") as output:
                json.dump(record, output, indent=2)
                output.write("\n")
            usb.report(f"{system} verified on disk")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--seconds", type=int, default=900)
    options = parser.parse_args()
    if ctypes.sizeof(ctypes.c_void_p) != 8:
        raise SystemExit("64-bit Python is required")
    with usb.device_handle(usb.monitor_path) as monitor:
        usb.require_version_5(monitor, usb.GET_MONITOR_VERSION)
        if usb.connected_interfaces():
            raise SystemExit("VirtualBox USB is already in use")
        with usb.match_speaker(monitor):
            usb.report("Waiting for LX06 on its original USB port")
            deadline = time.monotonic() + options.seconds
            while time.monotonic() < deadline:
                paths = usb.connected_interfaces()
                if len(paths) > 1:
                    raise SystemExit("Ambiguous USB device")
                if paths:
                    directory = Path(__file__).parent / "backups" / datetime.now().strftime("%Y%m%d-%H%M%S")
                    directory.mkdir(parents=True, exist_ok=False)
                    usb.report(f"Local destination {directory.name}")
                    backup(paths[0], directory)
                    return
                time.sleep(0.005)
            raise SystemExit("No LX06 power-on detected")


if __name__ == "__main__":
    main()
