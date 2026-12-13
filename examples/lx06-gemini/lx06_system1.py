"""Install the verified, paired voice app or put back this LX06's factory image.

This is limited to pinned files and one partition. It has no bootloader,
environment, user-data or general command operations. The USB media format is
the Amlogic update partition protocol (TPL, 64 KiB media records, status).
"""

import argparse
from contextlib import contextmanager
import ctypes
from datetime import datetime
import hashlib
import json
import struct
import sys
import time

import backup_lx06 as backup
import identify_lx06 as usb
from verify_lx06_slot import EXTENT, ROOT, verify_image


FACTORY_FILE = ROOT / "backups/factory/LX06_1.94.41_system1_40MiB.img"
FACTORY_DIGEST = "8ec141127d0bf2dbe507b7c064cfab7026f02a264ed858a6bdbd03fc6733214d"
# Pairing changes the image and therefore its hash. Never select an image by
# searching the build directory, or automatically trust a newly built image.
PIN_FILE = ROOT / ".local/verified-images.json"
PINS = json.loads(PIN_FILE.read_text(encoding="utf-8-sig")) if PIN_FILE.is_file() else {}
APP_DIGEST = PINS.get("image_sha256", "")
APP_FILE = ROOT / "build" / f"LX06-1.94.41-voice-{APP_DIGEST[:12]}.squashfs"
STANDBY_DIGEST = PINS.get("standby_image_sha256", "")
STANDBY_FILE = ROOT / "build" / f"LX06-1.94.41-voice-{STANDBY_DIGEST[:12]}.squashfs"
STANDBY_CHANGES = {"upgrade-standby", "rollback-standby"}
DEVICE_CHANGES = {"upgrade-device", "rollback-device"}
PAIRED_CHANGES = STANDBY_CHANGES | DEVICE_CHANGES
MODES = ("install", "restore", "repair", *sorted(PAIRED_CHANGES))
PREVIOUS_DIGEST = PINS.get("previous_slot_sha256", "")
PREVIOUS_SLOTS = {PREVIOUS_DIGEST} if PREVIOUS_DIGEST else set()
OTHER_DIGEST = "2e88e5fc14370832991850d879dd271b955c9ca2a10848778ea00716af5ac4ad"
OTHER_LENGTH = 37502976
ERASE_BLOCK = 128 * 1024
RECORD_SIZE = 64 * 1024
ACK_SIZE = 256
MEDIA_PREFIX = struct.Struct("<IIIIHH12x")


def digest(data):
    return hashlib.sha256(data).hexdigest()


def local_images():
    if len(APP_DIGEST) != 64 or any(c not in "0123456789abcdef" for c in APP_DIGEST):
        raise ValueError("No verified image pinned in .local/verified-images.json")
    factory = FACTORY_FILE.read_bytes()
    app = APP_FILE.read_bytes()
    if verify_image(factory) != FACTORY_DIGEST or digest(app) != APP_DIGEST:
        raise ValueError("Pinned image verification failed")
    # Cover the old and new filesystems with complete erase blocks. No need
    # to transfer the unused part of the known blank tail.
    occupied = max(backup.filesystem_size(factory[:4096]), len(app))
    span = (occupied + ERASE_BLOCK - 1) // ERASE_BLOCK * ERASE_BLOCK
    if span > EXTENT or factory[span:].strip(b"\xff"):
        raise ValueError("Unexpected data past the replacement range")
    return factory, app.ljust(EXTENT, b"\xff"), span


def standby_image(span):
    if len(STANDBY_DIGEST) != 64 or any(c not in "0123456789abcdef" for c in STANDBY_DIGEST):
        raise ValueError("No verified standby image pinned in .local/verified-images.json")
    if STANDBY_DIGEST == APP_DIGEST:
        raise ValueError("The standby and Gemini images need separate pins")
    image = STANDBY_FILE.read_bytes()
    if digest(image) != STANDBY_DIGEST or len(image) > span:
        raise ValueError("Pinned standby image verification failed")
    return image.ljust(EXTENT, b"\xff")


def device_image():
    pin_file = ROOT / ".local" / "verified-images.json"
    pins = json.loads(pin_file.read_text(encoding="utf-8-sig")) if pin_file.is_file() else {}
    pinned = pins.get("device_image_sha256", "") if isinstance(pins, dict) else ""
    if not isinstance(pinned, str) or len(pinned) != 64 or any(c not in "0123456789abcdef" for c in pinned):
        raise ValueError("No verified device image pinned in .local/verified-images.json")
    if pinned in (APP_DIGEST, STANDBY_DIGEST, FACTORY_DIGEST):
        raise ValueError("The device image needs a separate pin")
    image_file = ROOT / "build" / f"LX06-1.94.41-voice-{pinned[:12]}.squashfs"
    image = image_file.read_bytes()
    if not backup.PAGE <= len(image) <= EXTENT or digest(image) != pinned:
        raise ValueError("Pinned device image verification failed")
    used = backup.filesystem_size(image[:backup.PAGE])
    page_end = (used + backup.PAGE - 1) // backup.PAGE * backup.PAGE
    if used > len(image) or image[used:page_end].strip(b"\x00\xff") or image[page_end:].strip(b"\xff"):
        raise ValueError("Unexpected data following the device filesystem")
    return image


def device_transition(span, mode):
    standby = standby_image(span)
    image = device_image()
    occupied = max(span, backup.filesystem_size(image[:backup.PAGE]), len(image.rstrip(b"\xff")))
    span = (occupied + ERASE_BLOCK - 1) // ERASE_BLOCK * ERASE_BLOCK
    target = image.ljust(EXTENT, b"\xff")
    if span > EXTENT or standby[span:].strip(b"\xff") or target[span:].strip(b"\xff"):
        raise ValueError("Unexpected data past the replacement range")
    if standby == target:
        raise ValueError("The verified standby and device slots are identical")
    source, target = (standby, target) if mode == "upgrade-device" else (target, standby)
    return source, target, span


def check_endpoints(device):
    # Read the active interface descriptors before considering a write.
    def configuration(length):
        setup = struct.pack("<BBHHH", 0x80, 6, 0x0200, 0, length)
        return backup.transfer(device, ctypes.create_string_buffer(setup, length + 8))[8:]

    header = configuration(9)
    length = int.from_bytes(header[2:4], "little")
    if not 9 <= length <= 1024:
        raise ValueError("Unexpected configuration size")
    reply = configuration(length)
    if len(reply) < 9 or len(reply) != int.from_bytes(reply[2:4], "little"):
        raise ValueError("Incomplete configuration descriptor")
    position = 0
    bulk = []
    while position < len(reply):
        length, kind = reply[position:position + 2]
        if length < 2 or position + length > len(reply):
            raise ValueError("Malformed configuration descriptor")
        if kind == 5 and length >= 7 and reply[position + 3] & 3 == 2:
            bulk.append(reply[position + 2])
        position += length
    if sorted(bulk) != [2, 129]:
        raise ValueError(f"Unrecognized USB endpoint set: {bulk}")


@contextmanager
def keep_awake():
    set_state = ctypes.windll.kernel32.SetThreadExecutionState
    set_state.argtypes = (ctypes.c_uint32,)
    set_state.restype = ctypes.c_uint32
    continuous, required = 0x80000000, 0x00000001
    if not set_state(continuous | required):
        raise OSError("Cannot request a system wake lock")
    try:
        yield
    finally:
        set_state(continuous)


def media_packet(number, content):
    if len(content) != RECORD_SIZE or sys.byteorder != "little":
        raise ValueError("Expected a 64 KiB media record on a little-endian PC")
    checksum = sum(memoryview(content).cast("I")) & 0xffffffff
    return MEDIA_PREFIX.pack(0, len(content), number * 16, checksum, 0xEF, ACK_SIZE)


def send_record(device, content):
    if len(content) != RECORD_SIZE:
        raise ValueError("Invalid record size")
    buffer = ctypes.create_string_buffer(content, RECORD_SIZE)
    # VBoxUSB v5 bulk OUT on the verified Amlogic media endpoint.
    packet = usb.USB_REQUEST.pack(2, 2, 2, 0, 0, len(buffer), ctypes.addressof(buffer), 0)
    returned = usb.driver_request(device, usb.SEND_USB_REQUEST, packet, len(packet))
    status, actual = usb.USB_REQUEST.unpack(returned)[4:6]
    if status or actual != len(content):
        raise OSError(f"USB transfer status {status}, sent {actual} of {len(content)}")


def expect_reply(device, expected, busy, length):
    deadline = time.monotonic() + 90
    while time.monotonic() < deadline:
        reply = backup.transfer(device, ctypes.create_string_buffer(length),
                                endpoint=1, short_ok=True).split(b"\0", 1)[0]
        if reply.startswith(expected):
            return
        if not reply.startswith(busy):
            raise OSError(f"Unexpected media acknowledgement: {reply[:70]!r}")
        time.sleep(0.25)
    raise TimeoutError("Device is still busy; do not remove power")


def install_system1(device, content, mode="install"):
    if mode not in MODES:
        raise ValueError("Unrecognized system1 operation")
    factory, app, span = local_images()
    if mode in DEVICE_CHANGES:
        _, target, span = device_transition(span, mode)
        allowed = (target[:span],)
    elif mode == "upgrade-standby":
        allowed = (standby_image(span)[:span],)
    elif mode == "rollback-standby":
        allowed = (app[:span],)
    else:
        allowed = (factory[:span], app[:span])
    if content not in allowed:
        raise ValueError("The target is not a verified system1 image for this operation")
    records = [content[start:start + RECORD_SIZE] for start in range(0, span, RECORD_SIZE)]
    headers = [media_packet(number, block) for number, block in enumerate(records)]
    setup = struct.pack("<BBHHH", 0x40, 0x30, 0, 1, 64)
    request = f"download store system1 normal {span:#x}".encode("ascii").ljust(64, b"\0")
    usb.report(f"Starting system1 only, {span} bytes. Keep power connected.")
    backup.transfer(device, ctypes.create_string_buffer(setup + request, 72), incoming=False)
    status = struct.pack("<BBHHH", 0xC0, 0x31, 0, 0, 64)
    reply = backup.transfer(device, ctypes.create_string_buffer(status, 72), short_ok=True)[8:]
    if not reply.startswith(b"success"):
        raise OSError(f"Device did not accept system1: {reply.split(bytes(1))[0][:60]!r}")
    setup = struct.pack("<BBHHH", 0x40, 0x32, 1, 0xffff, MEDIA_PREFIX.size)
    for number, (header, block) in enumerate(zip(headers, records, strict=True)):
        try:
            transfer = ctypes.create_string_buffer(setup + header, 8 + len(header))
            backup.transfer(device, transfer, incoming=False)
            # Allow the USB device to prepare its bulk endpoint after setup.
            time.sleep(0.002)
            send_record(device, block)
            expect_reply(device, b"OK!!", b"Continue:32", ACK_SIZE)
        except OSError:
            usb.report(f"Interrupted at record {number}. No automatic retry.")
            raise
        if (number + 1) % 64 == 0 or number + 1 == len(records):
            usb.report(f"system1 acknowledged {number + 1}/{len(records)}")
    query = struct.pack("<BBHHH", 0x40, 0x34, 0, 2, 64) + b"download get_status".ljust(64, b"\0")
    backup.transfer(device, ctypes.create_string_buffer(query, len(query)), incoming=False)
    expect_reply(device, b"success", b"Continue:34", 512)


def known_interrupted_update(observed, app):
    # The direct USB session acknowledged at least 512 complete records
    # before stopping. The erased tail must not contain unrelated data.
    confirmed = 512 * RECORD_SIZE
    if len(observed) != EXTENT or observed[:confirmed] != app[:confirmed]:
        return False
    last = ROOT / "build/previous.squashfs"
    previous = last.read_bytes().ljust(EXTENT, b"\xff")
    if digest(previous) != PREVIOUS_DIGEST:
        return False
    for offset in range(confirmed, EXTENT, backup.PAGE):
        page = observed[offset:offset + backup.PAGE]
        if page not in (app[offset:offset + backup.PAGE], previous[offset:offset + backup.PAGE],
                        bytes([255]) * backup.PAGE):
            return False
    return True


def verify_and_apply(device, mode):
    if mode not in MODES:
        raise ValueError("Unrecognized system1 operation")
    factory, app, span = local_images()
    if mode in DEVICE_CHANGES:
        source, target, span = device_transition(span, mode)
    elif mode in STANDBY_CHANGES:
        standby = standby_image(span)
        source, target = (app, standby) if mode == "upgrade-standby" else (standby, app)
    else:
        target = factory if mode == "restore" else app
    alternate = backup.read_image(device, 1, "system0", OTHER_LENGTH)
    if digest(alternate) != OTHER_DIGEST:
        raise ValueError("Alternate system has changed. No write.")
    original = backup.read_image(device, 1, "system1", EXTENT)
    usb.report(f"system1 before {digest(original)}")
    if original == target:
        usb.report("Already matches target, no write.")
    else:
        if mode in PAIRED_CHANGES:
            if original != source:
                raise ValueError("system1 does not match the pinned source for this operation. No write.")
            if backup.read_image(device, 1, "system1", EXTENT) != original:
                raise ValueError("Repeated source reads differ. No write.")
        elif mode == "repair":
            if digest(original) not in PREVIOUS_SLOTS and not known_interrupted_update(original, app):
                name = ROOT / "backups" / datetime.now().strftime("system1-incomplete-%Y%m%d-%H%M%S.img")
                with name.open("xb") as stream:
                    stream.write(original)
                raise ValueError("Unrecognized partial data. No write.")
            if backup.read_image(device, 1, "system1", EXTENT) != original:
                raise ValueError("Inconsistent reads. No write.")
            usb.report("Interrupted image is stable and matches the acknowledged records")
        elif mode == "install" and original != factory and digest(original) not in PREVIOUS_SLOTS:
            raise ValueError("The original and previously installed hashes do not match. No write.")
        if mode == "restore" and original != app and digest(original) not in PREVIOUS_SLOTS:
            raise ValueError("This is not the verified installed voice image. No write.")
        install_system1(device, target[:span], mode)
    checks = []
    for number in (1, 2):
        observed = backup.read_image(device, 1, "system1", EXTENT)
        checks.append(digest(observed))
        usb.report(f"system1 readback {number} SHA-256 {checks[-1]}")
        if observed != target:
            raise ValueError("Readback differs from expected system1. Keep power connected.")
    unchanged = backup.read_image(device, 1, "system0", OTHER_LENGTH)
    if unchanged != alternate:
        raise ValueError("The comparison of system0 failed")
    record = {"mode": mode, "before": digest(original), "system0": digest(unchanged),
              "changed": original != target, "system1_readback": checks, "bytes_checked": EXTENT}
    name = ROOT / "build" / datetime.now().strftime("usb-%Y%m%d-%H%M%S-%f.json")
    with name.open("x", encoding="utf-8") as stream:
        json.dump(record, stream, indent=2)
    usb.report("Double readback complete. system0 filesystem unchanged.")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=MODES)
    parser.add_argument("--preflight", action="store_true",
                        help="Verify device upgrade or rollback inputs without opening USB")
    args = parser.parse_args()
    _, _, span = local_images()
    if args.mode in DEVICE_CHANGES:
        source, target, span = device_transition(span, args.mode)
        if args.preflight:
            print(json.dumps({"mode": args.mode, "source_slot_sha256": digest(source),
                              "target_slot_sha256": digest(target), "write_bytes": span}))
            return
    elif args.preflight:
        parser.error("--preflight is only available for the device upgrade and rollback")
    if args.mode in STANDBY_CHANGES:
        standby_image(span)
    with usb.device_handle(usb.monitor_path) as monitor:
        usb.require_version_5(monitor, usb.GET_MONITOR_VERSION)
        if usb.connected_interfaces():
            raise SystemExit("Another USB session is active")
        with usb.match_speaker(monitor):
            usb.report(f"Waiting for the paired LX06 on direct port {usb.HUB_PORT}: {args.mode}")
            deadline = time.monotonic() + 900
            while time.monotonic() < deadline:
                paths = usb.connected_interfaces()
                if len(paths) > 1:
                    raise SystemExit("More than one USB interface present")
                if paths:
                    with keep_awake(), usb.device_handle(paths[0]) as device:
                        backup.check_device(device)
                        if backup.bulk_endpoint(device) != 1:
                            raise ValueError("Unexpected endpoint")
                        check_endpoints(device)
                        verify_and_apply(device, args.mode)
                    return
                time.sleep(0.005)
            raise SystemExit("Power-on wait expired, no changes made")


if __name__ == "__main__":
    main()
