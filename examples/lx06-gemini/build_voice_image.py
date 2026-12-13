"""Offline build for the owner's LX06 1.94.41. This program does not access USB."""

import argparse
from datetime import datetime, timezone
import hashlib
from ipaddress import IPv4Address
import io
import json
import math
from pathlib import Path
import struct
import subprocess
import tempfile
import wave

from verify_lx06_repack import DEFAULT_IMAGE, IMAGE_LIMIT, export_pseudo
from verify_lx06_repack import normalized_entries, read_entries, read_superblock


ROOT = Path(__file__).resolve().parent
FACTORY = ROOT / "backups/factory/LX06_1.94.41_system1_40MiB.img"
FACTORY_HASH = "8ec141127d0bf2dbe507b7c064cfab7026f02a264ed858a6bdbd03fc6733214d"
PAIR = ROOT / ".local/pair"
ASSETS = b"usr/share/lx06-live"
SPEAKER = ROOT / "speaker"
PATCHES = ROOT.parents[1] / "packages/client-patch/patches/LX06"


def sha(data):
    return hashlib.sha256(data).hexdigest()


def cue(frequencies):
    """Two short, distinct audible tones at the start and end of each call."""
    sample_rate = 24000
    count = sample_rate // 8
    output = io.BytesIO()
    with wave.open(output, "wb") as audio:
        audio.setparams((1, 2, sample_rate, 0, "NONE", "NONE"))
        for frequency in frequencies:
            samples = bytearray()
            for number in range(count):
                envelope = min(1, number / 144, (count - 1 - number) / 144)
                value = math.sin(2 * math.pi * frequency * number / sample_rate)
                samples.extend(struct.pack("<h", round(5500 * envelope * value)))
            audio.writeframes(samples)
    return output.getvalue()


def check_startup(init, voice, config):
    for item in (init, voice, config):
        if not item.strip() or b"\0" in item or b"\r" in item:
            raise ValueError("Empty or non-Unix voice service source")
    if not init.startswith(b"#!/bin/sh /etc/rc.common\n") or not voice.startswith(b"#!/bin/sh\n"):
        raise ValueError("Missing expected OpenWrt interpreter")
    # sh -n alone accepts an all-NUL script. Exercise the startup function
    # with a mock procd, without launching speaker commands on this PC.
    hooks = b"""
set -eu
procd_open_instance() { echo OPEN; }
procd_set_param() { printf '%s\\n' "$*"; }
procd_close_instance() { echo CLOSE; }
"""
    result = subprocess.run(["/bin/sh"], input=hooks + init + b"""
test "$USE_PROCD" = 1
test "$START" = 99
start_service
""", check=True, capture_output=True)
    if result.stdout.splitlines() != [
        b"OPEN", b"command /bin/sh /usr/share/lx06-live/voice-session.sh", b"CLOSE"
    ]:
        raise ValueError("OpenWrt service did not register the voice client")
    subprocess.run(["/bin/sh", "-n"], input=voice, check=True)
    if b"IFS= read -r event" not in voice or b"curl -q" not in voice:
        raise ValueError("Missing voice event handling")


def check_built_service(image):
    def read(path):
        return subprocess.check_output(["unsquashfs", "-cat", str(image), path])
    check_startup(read("etc/init.d/lx06-live"), read("usr/share/lx06-live/voice-session.sh"),
                  read("usr/share/lx06-live/local.curl"))
    for label in ("open", "close"):
        with wave.open(io.BytesIO(read(f"usr/share/lx06-live/{label}.wav")), "rb") as sound:
            if sound.getframerate() != 24000 or sound.getnframes() != 6000:
                raise ValueError("Invalid audio cue")
            if not sound.readframes(6000).strip(b"\0"):
                raise ValueError("Silent audio cue")


def validate_source():
    raw = FACTORY.read_bytes()
    if len(raw) != IMAGE_LIMIT or sha(raw) != FACTORY_HASH:
        raise ValueError("Original 40 MiB system1 backup failed verification")
    used = read_superblock(DEFAULT_IMAGE)[3]
    if raw[:used] != DEFAULT_IMAGE.read_bytes() or raw[used:].strip(b"\xff"):
        raise ValueError("Factory content differs or nonblank tail found")
    check_startup((SPEAKER / "lx06-live").read_bytes(), (SPEAKER / "voice-session.sh").read_bytes(),
                  (SPEAKER / "local.curl").read_bytes())
    addresses = json.loads((PAIR / "addresses.json").read_text())
    host = IPv4Address(addresses["computer"])
    peer = IPv4Address(addresses["speaker"])
    if host == peer or any(not ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_unspecified
                           for ip in (host, peer)):
        raise ValueError("The paired computer and speaker need distinct private IPv4 addresses")
    for role, purpose in (("speaker", "sslclient"), ("computer", "sslserver")):
        subprocess.run(["openssl", "verify", "-CAfile", str(PAIR / "ca.pem"),
                        "-purpose", purpose, "-verify_ip", addresses[role],
                        str(PAIR / f"{role}.pem")], check=True)
        public = subprocess.check_output(["openssl", "x509", "-in", str(PAIR / f"{role}.pem"),
                                          "-pubkey", "-noout"])
        actual = subprocess.check_output(["openssl", "pkey", "-in", str(PAIR / f"{role}.key"),
                                          "-pubout"])
        if public != actual:
            raise ValueError(f"{role} certificate does not match its key")
    return host


def shared_audio(work):
    """Use the LX06 ALSA route from Open-XiaoAI, limited to the local service user."""
    modified = {}
    for path, patch, source_digest in (
        ("etc/asound.conf", "01-asound.patch",
         "96cdc075b1d372353fe5ea9c0ee66321cb2fa4f36eb42c1ca65b68ff886db705"),
        ("etc/asound.conf.dts", "02-asound-dts.patch",
         "9ffbd6c3107dc05ffbae4c3787877d17c1a2ec8a3ca9ccbc9bb78bcbe44e03db")
    ):
        config = subprocess.check_output(["unsquashfs", "-cat", str(DEFAULT_IMAGE), path])
        if sha(config) != source_digest:
            raise ValueError(f"Unexpected factory audio configuration {path}")
        local = work / Path(path).name
        local.write_bytes(config)
        diff = (PATCHES / patch).read_bytes().replace(b"\r\n", b"\n")
        subprocess.run(["patch", "--batch", "--fuzz=0", str(local)], input=diff, check=True)
        content = local.read_bytes().replace(b"ipc_perm 0666", b"ipc_perm 0600")
        if content.count(b"slave.pcm Capture") != 2 or b"ipc_perm 0600" not in content:
            raise ValueError("Unexpected shared ALSA route")
        modified[path.encode()] = content
    # The project redirects the stock audio engine from the exclusive hardware
    # PCM to the shared noop PCM. Only replace this one device-name string.
    engine_path = "usr/lib/libxaudio_engine.so"
    engine = subprocess.check_output(["unsquashfs", "-cat", str(DEFAULT_IMAGE), engine_path])
    if sha(engine) != "ae3f7ca5502f74eb88d2001253cb0c3cd4fdb9d6e860c902b44964f0aa2dc65c":
        raise ValueError("Unknown audio engine")
    if engine.count(b"\0hw:0,3\0") != 1:
        raise ValueError("Expected one original ALSA device name")
    modified[engine_path.encode()] = engine.replace(b"\0hw:0,3\0", b"\0noop\0\0\0")
    return modified


def device_assets():
    runtime = ROOT / "build/kws-arm/runtime"
    manifest = (runtime / "kws-manifest").read_bytes()
    fingerprint = (runtime.parent / "device-kws-source.sha256").read_text().strip()
    if sha((SPEAKER / "device-kws.c").read_bytes()) != fingerprint:
        raise ValueError("Rebuild the ARM detector after editing its source")
    files = {}
    for line in manifest.decode("ascii").splitlines():
        checksum, name = line.split("  ")
        if Path(name).name != name or name in files or name.startswith("."):
            raise ValueError("Invalid device asset name")
        source = runtime / name
        if not source.is_file() or source.is_symlink() or sha(source.read_bytes()) != checksum:
            raise ValueError("Device asset hash mismatch")
        files[name] = checksum
    if not {"lx06-kws", "ld-linux-armhf.so.3", "encoder.onnx", "decoder.onnx", "joiner.onnx",
            "tokens.txt", "libsherpa-onnx-c-api.so", "libonnxruntime.so"} <= files.keys():
        raise ValueError("Incomplete ARM runtime")
    library = (SPEAKER / "local-wake.sh").read_bytes()
    if not library.strip() or b"\r" in library or b"\0" in library:
        raise ValueError("Invalid local wake script")
    subprocess.run(["/bin/sh", "-n"], input=library, check=True)
    return {"kws-manifest": manifest, "local-wake.sh": library}


def add_voice_app(source, destination, timestamp, device_files, host):
    original, start = read_entries(source)
    stamp = str(timestamp).encode("ascii")
    definitions = {
        ASSETS: (b"D", b"755", b""),
        b"etc/rc.d/S99lx06-live": (b"S", b"777", b"../init.d/lx06-live"),
        b"etc/init.d/lx06-live": (b"R", b"755", (SPEAKER / "lx06-live").read_bytes()),
    }
    definitions[ASSETS + b"/local.curl"] = (b"R", b"644", (SPEAKER / "local.curl").read_bytes())
    voice = (SPEAKER / "voice-session.sh").read_bytes()
    server = b'server="${LX06_SERVER:?Missing paired server}"'
    if voice.count(server) != 1:
        raise ValueError("Expected one voice server setting")
    voice = voice.replace(server, f"server=https://{host}:4399".encode("ascii"))
    definitions[ASSETS + b"/voice-session.sh"] = (b"R", b"644", voice)
    for name, content in device_files.items():
        definitions[ASSETS + b"/" + name.encode()] = (b"R", b"644", content)
    listener = (ROOT / "build/lx06-events").read_bytes()
    source_digest = (ROOT / "build/arm-tools/events-source.sha256").read_text().strip()
    if sha((SPEAKER / "events.c").read_bytes()) != source_digest:
        raise ValueError("Rebuild the event listener after editing its source")
    if listener[:6] != b"\x7fELF\x01\x01" or int.from_bytes(listener[18:20], "little") != 40:
        raise ValueError("The event reader must be ARM ELF32")
    definitions[ASSETS + b"/lx06-events"] = (b"R", b"755", listener)
    for name in ("ca.pem", "speaker.pem", "speaker.key"):
        mode = b"600" if name.endswith(".key") else b"644"
        definitions[ASSETS + b"/" + name.encode()] = (b"R", mode, (PAIR / name).read_bytes())
    definitions[ASSETS + b"/open.wav"] = (b"R", b"644", cue((660, 990)))
    definitions[ASSETS + b"/close.wav"] = (b"R", b"644", cue((990, 660)))
    if original.keys() & definitions.keys():
        raise ValueError("Refusing to overwrite a factory entry")
    data = source.read_bytes()
    marker = b"#\n# START OF DATA - DO NOT MODIFY\n#\n"
    if not data[:start].endswith(marker):
        raise ValueError("Unrecognized pseudo-file format")
    expected = normalized_entries(source)
    extra = bytearray()
    modified = shared_audio(destination.parent)
    records = data[:start - len(marker)].splitlines(keepends=True)
    with destination.open("xb") as target:
        for line in records:
            name = line.split(b" ", 1)[0]
            if name not in modified:
                target.write(line)
                continue
            value = modified[name]
            properties = original[name][:5]
            if properties[0] != b"R":
                raise ValueError("Audio replacement must be an existing regular file")
            fields = [name, *properties, str(len(value)).encode(), str(len(data)-start+len(extra)).encode()]
            target.write(b" ".join(fields) + b"\n")
            expected[name] = properties + ((len(value), sha(value)),)
            extra.extend(value)
        for name, (kind, mode, value) in definitions.items():
            properties = (kind, stamp, mode, b"0", b"0")
            fields = [name, *properties]
            if kind == b"R":
                fields.extend([str(len(value)).encode(), str(len(data) - start + len(extra)).encode()])
                extra.extend(value)
                expected[name] = properties + ((len(value), sha(value)),)
            else:
                if value:
                    fields.append(value)
                expected[name] = properties + (value,)
            target.write(b" ".join(fields) + b"\n")
        target.write(marker)
        target.write(data[start:])
        target.write(extra)
    return expected, sorted(name.decode() for name in definitions), sorted(name.decode() for name in modified)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--device-wake", action="store_true",
                        help="Embed the verified local wake controller and pinned manifest")
    args = parser.parse_args()
    device_files = device_assets() if args.device_wake else {}
    host = validate_source()
    build = ROOT / "build"
    build.mkdir(exist_ok=True)
    now = int(datetime.now(timezone.utc).timestamp())
    with tempfile.TemporaryDirectory(prefix="lx06-voice-") as folder:
        temp = Path(folder)
        source = temp / "factory.pf"
        combined = temp / "voice.pf"
        verified = temp / "audit.pf"
        image = temp / "app.squashfs"
        empty = temp / "empty"
        empty.mkdir()
        export_pseudo(DEFAULT_IMAGE, source)
        expected, additions, modified = add_voice_app(source, combined, now, device_files, host)
        root = expected[b"/"]
        block_size = read_superblock(DEFAULT_IMAGE)[2]
        subprocess.run([
            "mksquashfs", str(empty), str(image), "-pf", str(combined),
            "-comp", "xz", "-b", str(block_size), "-Xbcj", "arm,armthumb",
            "-noappend", "-no-progress", "-no-xattrs", "-processors", "4",
            "-root-time", root[1].decode(), "-root-mode", root[2].decode(),
            "-root-uid", root[3].decode(), "-root-gid", root[4].decode(),
            "-mkfs-time", str(now)
        ], check=True, stdout=subprocess.DEVNULL)
        if image.stat().st_size > IMAGE_LIMIT:
            raise ValueError("New image is too large")
        export_pseudo(image, verified)
        actual = normalized_entries(verified)
        differences = [key for key in expected.keys() | actual.keys()
                       if expected.get(key) != actual.get(key)]
        if differences:
            raise ValueError(f"Repack mismatch: {len(differences)}, including {differences[:3]!r}")
        check_built_service(image)
        for asset, content in device_files.items():
            actual_bytes = subprocess.check_output(["unsquashfs", "-cat", str(image),
                                                    f"usr/share/lx06-live/{asset}"])
            if actual_bytes != content:
                raise ValueError("Local wake control files differ after build")
        data = image.read_bytes()
        digest = sha(data)
        candidate = build / f"LX06-1.94.41-voice-{digest[:12]}.squashfs"
        report = {
            "file": candidate.name, "sha256": digest, "size": len(data),
            "space_left": IMAGE_LIMIT - len(data), "factory_system1_sha256": FACTORY_HASH,
            "factory_entries_preserved": len(actual) - len(additions) - len(modified),
            "audio_changes": modified,
            "additions": additions, "xz_options_bytes": read_superblock(image)[4],
            "device_manifest": sha(device_files["kws-manifest"]) if device_files else None,
            "startup_registration": "tested from extracted image"
        }
        with candidate.open("xb") as stream:
            stream.write(data)
        if sha(candidate.read_bytes()) != digest:
            raise ValueError("Saved image hash mismatch")
        candidate.with_suffix(".json").write_text(json.dumps(report, indent=2) + "\n")
        print(json.dumps(report, indent=2))


if __name__ == "__main__":
    main()
