"""Local Mandarin keyword spotting on the paired LX06 stream."""
from array import array
from functools import lru_cache
from pathlib import Path
from tempfile import TemporaryDirectory

from pypinyin import lazy_pinyin, Style
from pypinyin.contrib.tone_convert import to_finals_tone, to_initials

from install_asr import KWS_MODEL, KWS_FILES
from local_speech import Decoder, match_rule, normalized


def keyword_lines(rules):
    groups = {}
    for rule in rules:
        word = normalized(rule.word)
        if len(word) < 3 or not all("\u4e00" <= char <= "\u9fff" for char in word):
            continue
        tokens = []
        for sound in lazy_pinyin(word, style=Style.TONE):
            tokens.extend(token for token in (to_initials(sound, strict=False),
                                              to_finals_tone(sound, strict=False)) if token)
        groups.setdefault(tuple(tokens), []).append((word, rule.mode))
    if not groups or not (KWS_MODEL / "tokens.txt").is_file():
        return ()
    valid = {line.split()[0] for line in (KWS_MODEL / "tokens.txt").read_text(encoding="utf-8").splitlines()
             if line.strip()}
    lines = [" ".join(tokens) + " @" + targets[0][0] for tokens, targets in groups.items()
             if tokens and valid.issuperset(tokens) and len({mode for _, mode in targets}) == 1]
    # An isolated 听 otherwise also wins on the native 停 command. Give the
    # second tone a competing acoustic path without adding a user action.
    if ("x", "iǎo", "ài", "t", "īng") in groups and ("x", "iǎo", "ài", "t", "íng") not in groups:
        lines.append("x iǎo ài t íng :1.2 @STOP")
    return tuple(lines)


@lru_cache(maxsize=1)
def spotter(lines, score=2.0, threshold=0.18, blanks=2):
    import sherpa_onnx

    encoder, decoder, joiner, tokens = (str(KWS_MODEL / file) for file in KWS_FILES)
    with TemporaryDirectory() as folder:
        path = Path(folder) / "keywords.txt"
        path.write_text("\n".join(lines) + "\n", encoding="utf-8")
        return sherpa_onnx.KeywordSpotter(
            tokens=tokens, encoder=encoder, decoder=decoder, joiner=joiner,
            keywords_file=str(path), num_threads=1, max_active_paths=8,
            keywords_score=score, keywords_threshold=threshold, num_trailing_blanks=blanks,
        )


class SpotterStream:
    def __init__(self, engine):
        self.engine = engine
        self.stream = engine.create_stream()

    def feed(self, pcm):
        samples = array("h", pcm)
        self.stream.accept_waveform(16000, [value / 32768 for value in samples])
        while self.engine.is_ready(self.stream):
            self.engine.decode_stream(self.stream)
            result = self.engine.get_result(self.stream)
            if result:
                self.engine.reset_stream(self.stream)
                return result
        return ""


class WakeDetector:
    """Confirm an acoustic hit against the streaming transcript."""

    CONFIRM_BYTES = 640 * 32  # 640 ms of 16 kHz mono PCM16
    INCOMPLETE_BYTES = 960 * 32

    def __init__(self, rules, decoder_factory=Decoder):
        self.rules = rules
        self.decoder = decoder_factory()
        lines = keyword_lines(rules)
        self.spotter = SpotterStream(spotter(lines)) if lines else None
        self.buffer = bytearray()
        self.candidate = ""
        self.trailing_bytes = 0

    def feed(self, pcm, *, finish=False):
        if self.spotter:
            self.buffer.extend(pcm)
            if len(self.buffer) >= 2560 or (finish and self.buffer):
                word = self.spotter.feed(self.buffer)
                self.trailing_bytes += len(self.buffer)
                self.buffer.clear()
                if word and word != self.candidate:
                    # Do not choose between conflicting modes in the same
                    # confirmation window or override a native stop command.
                    self.candidate = "STOP" if self.candidate else word
                    self.trailing_bytes = 0
        result = self.decoder.feed(pcm, finish=finish)
        if not result:
            return None
        text, final = result
        # The recognizer may not finalize until after the next command.
        # Allow 640 ms for a suffix such as 歌 in 小爱听歌 to reach partial
        # text, then act on the keyword independently of sentence endings.
        if self.candidate == "STOP":
            if final:
                self.candidate = ""
                return text, None
            return None
        if not final and (not self.candidate or self.trailing_bytes < self.CONFIRM_BYTES):
            return None
        key = normalized(text)
        if not final and len(key) < len(self.candidate) and self.trailing_bytes < self.INCOMPLETE_BYTES:
            return None
        candidate, self.candidate = self.candidate, ""
        rule = match_rule(text, self.rules) if final else None
        if not rule and candidate and self.trailing_bytes <= 2 * 32000:
            # A keyword can be the prefix of a longer native command. In
            # particular, don't route 小爱同学 or 小爱听歌 to 小爱听.
            if len(key) == len(candidate) and key not in ("小爱停", "小艾停", "小爱同", "小艾同"):
                rule = match_rule(candidate, self.rules)
        if not final and not rule:
            return None
        return text, rule


def test_audio(pcm, rules):
    detector = WakeDetector(rules)
    lines = []
    for start in range(0, len(pcm) + 640, 640):
        final = start >= len(pcm)
        result = detector.feed(pcm[start:start + 640], finish=final)
        if result:
            text, rule = result
            if text:
                lines.append(text)
            if rule:
                return " ".join(lines), rule
    return " ".join(lines), None
