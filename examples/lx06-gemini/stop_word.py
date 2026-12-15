"""Streaming local detection for the 小爱停 session control."""
from array import array
from collections import deque
import re

from install_asr import KWS_FILES, KWS_MODEL
from keyword_audio import SpotterStream, spotter

WORDS = (
    "x iǎo ài t íng :2.8 @STOP",
    "x iǎo ài t īng :1.2 @LISTEN",
    "x iǎo ài t óng x ué @STOCK",
    "x iǎo ài j ì @NOTE",
    "x iǎo ài l iáo @CHAT",
    "x iǎo ài l ù @RECORD",
)
STOP_SUFFIX = re.compile(r"(?:小\s*[爱艾]\s*[停亭婷庭][\s，、。！!？?；;：:,.…]*)+$")
BLOCK = 2560  # 80 ms of PCM16 at 16 kHz


def is_stop_text(text):
    """Return whether a transcript ends in the explicit stop command."""
    return STOP_SUFFIX.search(text) is not None


def strip_stop(text):
    """Keep dictated text that preceded a sentence-ending stop command."""
    return STOP_SUFFIX.sub("", text).rstrip(" ，、,")


class StopDetector:
    """Confirm the rising tone and a short pause without running full ASR."""

    def __init__(self):
        model_available = all((KWS_MODEL / filename).is_file() for filename in KWS_FILES)
        self.stream = SpotterStream(spotter(WORDS, threshold=0.14, blanks=1)) if model_available else None
        self.buffer = bytearray()
        self.energy = deque(maxlen=16)
        self.limit = 0
        self.confirm = 0
        self.recent_stop = 0

    def feed(self, pcm16):
        if self.stream is None:
            return False
        self.buffer.extend(pcm16)
        while len(self.buffer) >= BLOCK:
            block = self.buffer[:BLOCK]
            del self.buffer[:BLOCK]
            samples = array("h", block)
            power = sum(sample * sample for sample in samples) / len(samples)
            self.energy.append(power)
            label = self.stream.feed(block)
            self.recent_stop = max(0, self.recent_stop - 1)
            if label:
                self.confirm = 0
                if label == "STOP" or (label == "LISTEN" and self.recent_stop):
                    self.recent_stop = 15 if label == "STOP" else 0
                    powers = sorted(self.energy)
                    self.limit = powers[len(powers) // 5] * 2 + powers[-1] * 0.012 + 400
                    # Continuing speech such as 停一下 can still be loud at
                    # the last decoder block even if later blocks are quiet.
                    if power <= self.limit:
                        self.confirm = 4
                else:
                    self.recent_stop = 0
            elif self.confirm:
                if power > self.limit:
                    self.confirm = 0
                else:
                    self.confirm -= 1
                    if self.confirm == 0:
                        return True
        return False
