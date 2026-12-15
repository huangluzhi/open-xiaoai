"""Local Mandarin keyword spotting on the paired LX06 stream."""
from array import array
from functools import lru_cache
from pathlib import Path
from tempfile import TemporaryDirectory

from pypinyin import lazy_pinyin, Style
from pypinyin.contrib.tone_convert import to_finals_tone, to_initials

from install_asr import KWS_MODEL, KWS_FILES
from local_speech import Decoder, match_rule, normalized, pronunciation
from personal_wake import Segmenter, match


def acoustic_prefix(prefix, word):
    """Resolve a noisy final syllable only after an independent acoustic hit."""
    if len(prefix) != len(word) or not all("\u4e00" <= char <= "\u9fff" for char in prefix + word):
        return False
    heard = pronunciation(prefix)
    target = pronunciation(word)
    if heard[:-1] != target[:-1] or heard[-1] in {"ting2", "tong2"}:
        return False
    initial = to_initials(target[-1], strict=False)
    if initial and initial == to_initials(heard[-1], strict=False):
        return True

    def rhyme(char):
        return lazy_pinyin(char, style=Style.FINALS, strict=True)[0].removesuffix("g")

    return heard[-1][-1] == target[-1][-1] and rhyme(prefix[-1]) == rhyme(word[-1])


def contracted_call(key, candidate):
    """A compressed 小爱 can lose one ASR syllable. Require a full acoustic hit."""
    if len(key) != 2 or len(candidate) != 3 or not candidate.startswith("小爱"):
        return False
    heard = pronunciation(key)
    if len(heard) != 2 or heard[0] not in {"xiao3", "xiao1", "xiang1", "xiang3", "xia4"}:
        return False
    if heard[1] in {"ting2", "tong2"}:
        return False
    return heard[1].rstrip("12345") == pronunciation(candidate)[-1].rstrip("12345")


def joined_rule(text, candidate, rules):
    """Recognize repeated calls and a confirmed wake prefix without passing on content."""
    key = normalized(text)
    if not key or candidate == "STOP":
        return None
    if candidate and candidate.startswith("小爱") and key.startswith("小i"):
        # The bilingual recognizer sometimes renders 爱 as the English I.
        key = "小爱" + key[2:]
        if candidate == "小爱记" and key.startswith("小爱gy"):
            key = "小爱记" + key[4:]
    matches = []
    for rule in rules:
        word = normalized(rule.word)
        size = len(word)
        if size < 3 or len(key) <= size or (candidate and word != candidate):
            continue
        if not candidate and len(key) % size:
            continue
        # A fast repeat can lose its last syllable in the first ASR token group.
        if candidate and key.startswith(word[:-1]) and match_rule(key[size - 1:], rules) is rule:
            return rule
        prefix = match_rule(key[:size], rules)
        if prefix is not rule and (prefix or not candidate or not acoustic_prefix(key[:size], word)):
            continue
        rest = key[size:]
        while len(rest) >= size and match_rule(rest[:size], rules) is rule:
            rest = rest[size:]
        if not rest:
            matches.append(rule)
            continue
        if not candidate or len(rest) < 2:
            continue
        if any(match_rule(rest[:len(normalized(other.word))], rules) is other for other in rules):
            continue
        if rest in ("小爱", "小艾") or pronunciation(rest[:3]) == pronunciation("小爱停"):
            continue
        if word == "小爱听" and rest.startswith(("歌", "音乐", "故事", "新闻", "广播", "书")):
            continue
        if word == "小爱记" and rest.startswith(("录", "錄")):
            continue
        if word == "小爱录" and rest.startswith(("音", "像")):
            continue
        matches.append(rule)
    return matches[0] if len(matches) == 1 else None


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


@lru_cache(maxsize=2)
def spotter(lines, score=2.0, threshold=0.14, blanks=2):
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

    def __init__(self, rules, decoder_factory=Decoder, *, require_endpoint=False, profile=None):
        self.rules = rules
        self.require_endpoint = require_endpoint
        self.decoder = decoder_factory()
        lines = keyword_lines(rules)
        self.spotter = SpotterStream(spotter(lines)) if lines else None
        self.buffer = bytearray()
        self.candidate = ""
        self.trailing_bytes = 0
        self.personal = profile
        self.segmenter = Segmenter() if profile else None
        self.personal_word = ""
        self.personal_delay = 0
        self.transcript = ""

    def feed(self, pcm, *, finish=False):
        before = self.candidate
        result = self._general(pcm, finish=finish)
        if self.segmenter is None or (result and result[1]):
            return result
        if before == "STOP" or self.candidate == "STOP":
            self.segmenter = Segmenter()
            self.personal_word = ""
            return result
        utterance = self.segmenter.feed(pcm)
        if utterance:
            self.personal_word = match(utterance.vector, self.personal)
            self.personal_delay = 0
        if self.personal_word:
            self.personal_delay += len(pcm)
            if self.personal_delay >= 320 * 32 or finish:
                word, self.personal_word = self.personal_word, ""
                text = normalized(self.transcript)
                if (not self.candidate or self.candidate == word) and len(text) <= len(word) and not (
                        text.startswith("想要") or text.endswith("停")):
                    return self.transcript, match_rule(word, self.rules)
        return result

    def _general(self, pcm, *, finish=False):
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
        self.transcript = text
        # The recognizer may not finalize until after the next command.
        # Allow 640 ms for a suffix such as 歌 in 小爱听歌 to reach partial
        # text, then act on the keyword independently of sentence endings.
        if self.candidate == "STOP":
            if final:
                self.candidate = ""
                return text, None
            return None
        if self.require_endpoint and not final:
            # Gate mode shares one HTTP stream with the subsequent conversation.
            # Finish the entire local utterance before handing off the stream.
            return None
        if not final and (not self.candidate or self.trailing_bytes < self.CONFIRM_BYTES):
            return None
        key = normalized(text)
        if not final and len(key) < len(self.candidate) and self.trailing_bytes < self.INCOMPLETE_BYTES:
            return None
        candidate = self.candidate if self.trailing_bytes <= 2 * 32000 else ""
        if not final and candidate == "小爱听" and self.trailing_bytes < 800 * 32:
            return None
        if final:
            self.candidate = ""
        rule = match_rule(text, self.rules) if final else None
        if not rule and candidate:
            # A keyword can be the prefix of a longer native command. In
            # particular, don't route 小爱同学 or 小爱听歌 to 小爱听.
            if contracted_call(key, candidate):
                rule = match_rule(candidate, self.rules)
            elif (len(key) == len(candidate) and not key.startswith("想要") and pronunciation(key) not in
                    (("xiao3", "ai4", "ting2"), ("xiao3", "ai4", "tong2"))):
                rule = match_rule(candidate, self.rules)
        if not rule and (final or len(key) > len(candidate)):
            rule = joined_rule(text, candidate, self.rules)
        if not final and not rule:
            return None
        if rule:
            self.candidate = ""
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
