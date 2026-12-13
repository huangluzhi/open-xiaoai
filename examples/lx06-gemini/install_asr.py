"""Install checksum-pinned X-ASR and keyword model data, never archive code."""
from hashlib import sha256
from pathlib import Path
import shutil
import tarfile
import tempfile

import requests

ROOT = Path(__file__).resolve().parent / ".local"
MODEL = ROOT / "x-asr"
PACKAGE = "sherpa-onnx-x-asr-160ms-streaming-zipformer-transducer-zh-en-punct-int8-2026-06-05"
DIGEST = "8a6fca056e1a342546edd78be4d50274e2c01898e7b8ae8fc336f6410319c399"
FILES = ("encoder.int8.onnx", "decoder.onnx", "joiner.int8.onnx", "tokens.txt", "README.md")
KWS_MODEL = ROOT / "kws"
KWS_PACKAGE = "sherpa-onnx-kws-zipformer-zh-en-3M-2025-12-20"
KWS_DIGEST = "68447f4fbc67e70eee3a93961f36e81e98f47aef73ce7e7ca00885c6cd3616a6"
KWS_FILES = ("encoder-epoch-13-avg-2-chunk-8-left-64.onnx",
             "decoder-epoch-13-avg-2-chunk-8-left-64.onnx",
             "joiner-epoch-13-avg-2-chunk-8-left-64.onnx", "tokens.txt")


def install_model(group, package, digest, files, destination):
    ROOT.mkdir(exist_ok=True)
    archive = ROOT / f"{group}.tar.bz2"
    url = f"https://github.com/k2-fsa/sherpa-onnx/releases/download/{group}-models/{package}.tar.bz2"
    with tempfile.TemporaryDirectory(dir=ROOT) as folder:
        stage = Path(folder)
        if not archive.is_file():
            with requests.get(url, stream=True, timeout=90) as response:
                response.raise_for_status()
                with (stage / "download").open("wb") as target:
                    for data in response.iter_content(1024 * 1024):
                        target.write(data)
            (stage / "download").replace(archive)
        if sha256(archive.read_bytes()).hexdigest() != digest:
            raise ValueError(f"Check failed: {archive}")
        with tarfile.open(archive, "r|bz2") as source:
            for item in source:
                name = Path(item.name).name
                if item.isfile() and name in files and item.name == f"{package}/{name}":
                    with source.extractfile(item) as stream, (stage / name).open("xb") as target:
                        shutil.copyfileobj(stream, target)
        if not all((stage / name).is_file() for name in files):
            raise ValueError(f"Incomplete archive: {package}")
        destination.mkdir(exist_ok=True)
        for name in files:
            (stage / name).replace(destination / name)
    print(f"Verified {package}: {destination}")


def install():
    install_model("asr", PACKAGE, DIGEST, FILES, MODEL)
    install_model("kws", KWS_PACKAGE, KWS_DIGEST, KWS_FILES, KWS_MODEL)


if __name__ == "__main__":
    install()
