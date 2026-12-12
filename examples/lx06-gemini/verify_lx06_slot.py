"""Read the documented LX06 system1 extent and compare it with the first backup."""

from datetime import datetime
import hashlib
import json
from pathlib import Path
import time

import backup_lx06 as backup
import identify_lx06 as usb


ROOT = Path(__file__).resolve().parent
FACTORY_HASH = "9958a635e7e8dcf5eb0329208ee4f7e5f15e7f297e88b5cf359b5a8f11509efa"
FACTORY = ROOT / "backups/factory/LX06_1.94.41_system1.squashfs"
EXTENT = 40 * 1024 * 1024


def verify_image(data):
    if len(data) != EXTENT:
        raise ValueError("Short system1 read")
    used = backup.filesystem_size(data[:backup.PAGE])
    if hashlib.sha256(data[:used]).hexdigest() != FACTORY_HASH:
        raise ValueError("The on-device system1 filesystem has changed")
    return hashlib.sha256(data).hexdigest()


def capture(path):
    with usb.device_handle(path) as device:
        backup.check_device(device)
        endpoint = backup.bulk_endpoint(device)
        first = backup.read_image(device, endpoint, "system1", EXTENT)
        first_hash = verify_image(first)
        usb.report(f"system1 first SHA-256 {first_hash}")
        second = backup.read_image(device, endpoint, "system1", EXTENT)
        if first != second or verify_image(second) != first_hash:
            raise ValueError("Repeated reads do not match")
    used = backup.filesystem_size(first[:backup.PAGE])
    directory = ROOT / "backups" / datetime.now().strftime("%Y%m%d-%H%M%S")
    directory.mkdir(exist_ok=False)
    output = directory / "LX06_1.94.41_system1_40MiB.img"
    with output.open("xb") as stream:
        stream.write(first)
    if verify_image(output.read_bytes()) != first_hash:
        raise ValueError("Disk verification failed")
    details = {
        "file": output.name, "read_bytes": EXTENT, "squashfs_bytes": used,
        "repeated_sha256": [first_hash, first_hash], "squashfs_sha256": FACTORY_HASH,
        "trailing_ff_bytes": first[used:].count(255), "trailing_bytes": EXTENT - used,
    }
    (directory / "readback.json").write_text(json.dumps(details, indent=2), encoding="ascii")
    usb.report(f"Validated {directory.name}/{output.name}")
    usb.report(f"Erased bytes after SquashFS: {details['trailing_ff_bytes']} / {EXTENT - used}")


def main():
    if hashlib.sha256(FACTORY.read_bytes()).hexdigest() != FACTORY_HASH:
        raise ValueError("Expected the previously verified factory image")
    with usb.device_handle(usb.monitor_path) as monitor:
        usb.require_version_5(monitor, usb.GET_MONITOR_VERSION)
        if usb.connected_interfaces():
            raise SystemExit("Another USB session is active")
        with usb.match_speaker(monitor):
            usb.report("Read-only system1 verification waiting for the original LX06 port")
            deadline = time.monotonic() + 900
            while time.monotonic() < deadline:
                paths = usb.connected_interfaces()
                if len(paths) > 1:
                    raise SystemExit("Ambiguous USB connection")
                if paths:
                    capture(paths[0])
                    return
                time.sleep(0.005)
            raise SystemExit("No power-on detected during the verification window")


if __name__ == "__main__":
    main()
