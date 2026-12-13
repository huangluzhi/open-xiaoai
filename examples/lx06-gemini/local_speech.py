"""Streaming local recognition. Each source owns a separate decoder stream."""
from array import array
from functools import lru_cache
import unicodedata
from pypinyin import Style, lazy_pinyin

from install_asr import MODEL, FILES


def normalized(text):
    return "".join(char for char in unicodedata.normalize("NFKC", text).casefold()
                   if char.isalnum())


def pronunciation(word):
    return tuple(lazy_pinyin(word, style=Style.TONE3, neutral_tone_with_five=True))


def match_rule(text, rules):
    key = normalized(text)
    words = [(normalized(rule.word), rule) for rule in rules]
    for word, rule in words:
        if word == key:
            return rule
    for _, rule in words:
        if any(normalized(alias) == key for alias in rule.aliases):
            return rule
    if not 3 <= len(key) <= 32 or not all("\u4e00" <= char <= "\u9fff" for char in key):
        return None
    sounds = pronunciation(key)
    matches = [rule for word, rule in words if len(word) == len(key) and pronunciation(word) == sounds]
    if matches and len({rule.mode for rule in matches}) == 1:
        return matches[0]
    return None


@lru_cache(maxsize=1)
def recognizer():
    import sherpa_onnx

    if not all((MODEL / name).is_file() for name in FILES):
        raise FileNotFoundError("运行 install_asr.py 安装语音模型")
    return sherpa_onnx.OnlineRecognizer.from_transducer(
        encoder=str(MODEL / "encoder.int8.onnx"),
        decoder=str(MODEL / "decoder.onnx"),
        joiner=str(MODEL / "joiner.int8.onnx"),
        tokens=str(MODEL / "tokens.txt"),
        enable_endpoint_detection=True,
        rule2_min_trailing_silence=0.65,
        # Streaming inference runs in short bursts. A second ONNX worker
        # spends most of the time spinning between incoming frames.
        num_threads=1,
    )


class Decoder:
    def __init__(self):
        self.engine = recognizer()
        self.stream = self.engine.create_stream()
        self.buffer = bytearray()

    def feed(self, pcm, *, finish=False):
        self.buffer.extend(pcm)
        if not finish and len(self.buffer) < 5120:
            return None
        samples = array("h", self.buffer)
        self.buffer.clear()
        self.stream.accept_waveform(16000, [value / 32768 for value in samples])
        if finish:
            self.stream.accept_waveform(16000, [0.0] * 12800)
            self.stream.input_finished()
        while self.engine.is_ready(self.stream):
            self.engine.decode_stream(self.stream)
        text = self.engine.get_result(self.stream).strip()
        final = finish or self.engine.is_endpoint(self.stream)
        if final and not finish:
            self.engine.reset(self.stream)
        return text, final


def transcribe(pcm):
    decoder = Decoder()
    lines = []
    for start in range(0, len(pcm), 5120):
        result = decoder.feed(pcm[start:start + 5120])
        if result and result[1] and result[0]:
            lines.append(result[0])
    last, _ = decoder.feed(b"", finish=True)
    if last:
        lines.append(last)
    return lines
