"""Fetch verified ARM assets or build the LX06 runtime offline in Ubuntu/WSL."""
import argparse
from hashlib import sha256
import json
import os
from pathlib import Path
import shutil
import subprocess
import tarfile
import tempfile

from install_asr import KWS_PACKAGE, KWS_DIGEST, KWS_FILES

BASE = Path(__file__).resolve().parent
CACHE = BASE / "build/arm-tools"
BUILD = BASE / "build/kws-arm"
RUNTIME = BUILD / "runtime"
RELEASE = "sherpa-onnx-v2.0.4-linux-arm-gnueabihf-shared"
RELEASE_SHA = "ee9d6eb4ed7c07992b03870181d41c7f488c6eef956810578c8746c8a464a8e8"
HEADER_SHA = "584fab7e0a2e5efc2655fcf181f5949bf2fb506fbec0994c042cdf57b3ed277b"
PACKAGES = json.loads((BASE / "arm-packages.json").read_text(encoding="utf-8"))
DOWNLOAD = "https://github.com/k2-fsa/sherpa-onnx/releases/download"
MODEL = BASE / ".local/kws.tar.bz2"
HEADER = BUILD / "c-api.h"
LIBS = BUILD / (RELEASE + ".tar.bz2")
SOURCE = BASE / "speaker/device-kws.c"


def sources():
    for path, digest in PACKAGES.items():
        yield CACHE / Path(path).name, digest, "https://archive.ubuntu.com/ubuntu/" + path
    yield HEADER, HEADER_SHA, "https://raw.githubusercontent.com/k2-fsa/sherpa-onnx/v2.0.4/sherpa-onnx/c-api/c-api.h"
    yield LIBS, RELEASE_SHA, f"{DOWNLOAD}/v2.0.4/{RELEASE}.tar.bz2"
    yield MODEL, KWS_DIGEST, f"{DOWNLOAD}/kws-models/{KWS_PACKAGE}.tar.bz2"


def digest(path):
    return sha256(path.read_bytes()).hexdigest()


def verify(fetch):
    for path, expected, url in sources():
        if not path.exists() and fetch:
            import requests
            path.parent.mkdir(parents=True, exist_ok=True)
            temp = path.with_suffix(".download")
            with requests.get(url, stream=True, timeout=90) as response:
                response.raise_for_status()
                with temp.open("wb") as output:
                    for piece in response.iter_content(1024 * 1024):
                        output.write(piece)
            if digest(temp) != expected:
                raise ValueError(f"Invalid download: {path.name}")
            temp.replace(path)
        if not path.is_file() or digest(path) != expected:
            raise ValueError(f"Missing or incorrect {path.name}; check --fetch")


def unpack(archive, members, destination):
    with tarfile.open(archive, "r|bz2") as source:
        for entry in source:
            if entry.isfile() and entry.name in members:
                with source.extractfile(entry) as stream:
                    (destination / members[entry.name]).write_bytes(stream.read())
    for name in members.values():
        if not (destination / name).is_file():
            raise ValueError(f"Missing archive member {name}")


def build():
    with tempfile.TemporaryDirectory(prefix="lx06-device-") as work:
        root = Path(work)
        stage = root / "runtime"
        stage.mkdir()
        for package in PACKAGES:
            subprocess.run(["dpkg-deb", "--extract", str(CACHE / Path(package).name), work], check=True)
        tools = root / "usr/bin"
        env = dict(os.environ, PATH=str(tools) + ":" + os.environ["PATH"],
                   LD_LIBRARY_PATH=str(root / "usr/lib/x86_64-linux-gnu"))
        syslib = root / "usr/arm-linux-gnueabihf/lib"
        for name in ("ld-linux-armhf.so.3", "libm.so.6", "libc.so.6", "libstdc++.so.6", "libgcc_s.so.1"):
            if not (syslib / name).resolve().is_relative_to(root):
                raise ValueError("Unexpected toolchain symlink")
            shutil.copyfile(syslib / name, stage / name)
        unpack(LIBS, {f"{RELEASE}/lib/{name}": name for name in
                      ("libsherpa-onnx-c-api.so", "libonnxruntime.so")}, stage)
        unpack(MODEL, {f"{KWS_PACKAGE}/{name}": out for name, out in zip(
            (KWS_FILES[0].replace(".onnx", ".int8.onnx"), KWS_FILES[1],
             KWS_FILES[2].replace(".onnx", ".int8.onnx"), "tokens.txt"),
            ("encoder.onnx", "decoder.onnx", "joiner.onnx", "tokens.txt"), strict=True)}, stage)
        for name in ("libsherpa-onnx-c-api.so", "libonnxruntime.so"):
            subprocess.run([str(tools / "arm-linux-gnueabihf-strip"), "--strip-unneeded",
                            str(stage / name)], env=env, check=True)
        subprocess.run([
            str(tools / "arm-linux-gnueabihf-gcc-11"), "--sysroot=" + work,
            "-std=c11", "-Wall", "-Wextra", "-Werror", "-O2", "-s", "-march=armv7-a",
            "-mfpu=neon", "-mfloat-abi=hard", "-I" + str(BUILD), str(SOURCE),
            "-L" + str(stage), "-Wl,-rpath-link," + str(stage), "-lsherpa-onnx-c-api",
            "-Wl,-z,noexecstack", "-o", str(stage / "lx06-kws")
        ], env=env, check=True)
        # A deployed image pins the exact manifest. Keep older versions intact.
        files = sorted(stage.iterdir())
        manifest = "".join(f"{digest(path)}  {path.name}\n" for path in files)
        if RUNTIME.exists():
            old = RUNTIME / "kws-manifest"
            if not old.exists():
                raise ValueError("Unmanaged runtime folder")
            if old.read_text() != manifest:
                previous = BUILD / ("runtime-" + digest(old)[:16])
                if previous.exists():
                    raise ValueError("Old runtime backup path already exists")
                RUNTIME.rename(previous)
        RUNTIME.mkdir(exist_ok=True)
        for path in files:
            target = RUNTIME / path.name
            shutil.copyfile(path, target)
            if digest(target) != digest(path):
                raise ValueError("Copy verification failed")
        (RUNTIME / "kws-manifest").write_text(manifest, encoding="ascii")
        (BUILD / "device-kws-source.sha256").write_text(digest(SOURCE))
        print("runtime bytes", sum(path.stat().st_size for path in files))
        print("manifest", digest(RUNTIME / "kws-manifest"))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--fetch", action="store_true", help="Only populate and check the download cache")
    args = parser.parse_args()
    verify(args.fetch)
    if not args.fetch:
        build()
