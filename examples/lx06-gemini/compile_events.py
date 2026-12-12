"""Build the event follower with system armhf GCC or a local Ubuntu package cache."""

import hashlib
import json
import os
from pathlib import Path
import subprocess
import tempfile


ROOT = Path(__file__).resolve().parent
CACHE = ROOT / "build/arm-tools"


def main():
    source = ROOT / "speaker/events.c"
    output = ROOT / "build/lx06-events"
    CACHE.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="lx06-gcc-") as folder:
        root = Path(folder)
        source_list = CACHE / "sources.json"
        packages = json.loads(source_list.read_text()) if source_list.exists() else []
        for versions in packages:
            package = versions[0]
            path = CACHE / Path(package["Filename"]).name
            if hashlib.sha256(path.read_bytes()).hexdigest() != package["SHA256"]:
                raise ValueError(f"Ubuntu package hash mismatch for {path.name}")
            subprocess.run(["dpkg-deb", "--extract", str(path), folder], check=True)
        env = os.environ.copy()
        compiler = ["arm-linux-gnueabihf-gcc"]
        if packages:
            tools = root / "usr/bin"
            env["PATH"] = f"{tools}:{env['PATH']}"
            env["LD_LIBRARY_PATH"] = str(root / "usr/lib/x86_64-linux-gnu")
            compiler = [str(tools / "arm-linux-gnueabihf-gcc-11"), "--sysroot=" + folder]
        executable = root / "lx06-events"
        subprocess.run([
            *compiler,
            "-std=c11", "-Wall", "-Wextra", "-Werror", "-Os", "-static",
            "-march=armv7-a", "-mfpu=vfpv3-d16", "-mfloat-abi=hard",
            "-Wl,-z,noexecstack", "-s", str(source), "-o", str(executable),
        ], env=env, check=True)
        info = subprocess.check_output(["readelf", "-h", "-l", "-A", str(executable)],
                                       text=True, env=dict(env, LC_ALL="C"))
        for property_name in ("ELF32", "ARM", "hard-float ABI", "Tag_CPU_arch: v7"):
            if property_name not in info:
                raise ValueError(f"Unexpected architecture, missing {property_name}")
        if "INTERP" in info or "DYNAMIC" in info:
            raise ValueError("The event helper unexpectedly requires dynamic libraries")
        data = executable.read_bytes()
        output.write_bytes(data)
        (CACHE / "events-source.sha256").write_text(hashlib.sha256(source.read_bytes()).hexdigest())
        print(subprocess.check_output(["file", str(output)], text=True).strip())
        print(len(data), hashlib.sha256(data).hexdigest())


if __name__ == "__main__":
    main()
