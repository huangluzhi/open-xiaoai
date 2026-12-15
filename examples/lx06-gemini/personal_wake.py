"""Short, isolated spoken word matching on the paired computer.

Only MFCC sequences are enrolled. Windows protects them for the current user.
All comparisons are bounded to one utterance. This is not authentication.
"""
from array import array
import asyncio
from collections import deque
from cmath import exp
from dataclasses import dataclass
from functools import lru_cache
import io
import json
import math
from pathlib import Path
import struct
import tempfile
import time
import wave

from integrations import _dpapi
from local_speech import normalized, transcribe

WORDS = ("小爱聊", "小爱记", "小爱录", "小爱听")
NEGATIVES = ("小鸡", "香炉", "想要聊天", "想要记录", "想要听歌", "想要听")
PROMPTS = WORDS * 4 + NEGATIVES
FRAME = 640
RESPONSE_FRAMES = 114  # 2.28 seconds after each cue, in 20 ms frames
SKIP_EXTRA_FRAMES = 18  # 360 ms acoustic tail skip
WINDOW = 400
FFT = 512
HOP = 240
BANDS = 24


@lru_cache(maxsize=1)
def tables():
    window = [0.5 - 0.5 * math.cos(2 * math.pi * i / (WINDOW - 1)) for i in range(WINDOW)]
    indices = [int(f"{i:09b}"[::-1], 2) for i in range(FFT)]
    factors = [[exp(-1j * math.pi * k / half) for k in range(half)]
               for half in (1, 2, 4, 8, 16, 32, 64, 128, 256)]
    low, high = (math.log1p(f / 700) for f in (120, 7200))
    bins = [round(FFT * 700 * math.expm1(low + (high - low) * i / (BANDS + 1)) / 16000)
            for i in range(BANDS + 2)]
    filters = []
    for start, peak, end in zip(bins, bins[1:], bins[2:]):
        filters.append([(i, min((i - start) / (peak - start), (end - i) / (end - peak)))
                        for i in range(start + 1, end)])
    transform = [[math.cos(math.pi * (n + 0.5) * k / BANDS) for n in range(BANDS)]
                 for k in range(1, 14)]
    return window, indices, factors, filters, transform


def coefficients(samples):
    window, indices, factors, filters, transform = tables()
    values = [0j] * FFT
    previous = 0
    for i, value in enumerate(samples):
        values[indices[i]] = (value - 0.96 * previous) * window[i]
        previous = value
    for stage in factors:
        half = len(stage)
        for start in range(0, FFT, 2 * half):
            for k, factor in enumerate(stage):
                left = start + k
                right = left + half
                even = values[left]
                odd = values[right] * factor
                values[left], values[right] = even + odd, even - odd
    energy = [v.real * v.real + v.imag * v.imag for v in values[:FFT // 2 + 1]]
    bands = [math.log(1 + sum(energy[i] * weight for i, weight in filt)) for filt in filters]
    return [sum(x * y for x, y in zip(bands, row)) for row in transform]


def level(frame):
    samples = memoryview(frame).cast("h")
    mean = sum(samples) / len(samples)
    return math.sqrt(max(0, sum(value * value for value in samples) / len(samples) - mean * mean))


def _waveform_bars(rms, bins=80):
    if not rms:
        return []
    scale = max(max(rms), 400.0)
    if len(rms) <= bins:
        return [round(100 * min(1.0, v / scale)) for v in rms]
    step = len(rms) / bins
    bars = []
    for idx in range(bins):
        start = int(idx * step)
        end = max(start + 1, int((idx + 1) * step))
        bars.append(round(100 * min(1.0, max(rms[start:end]) / scale)))
    return bars


def _extract_cepstra(frames):
    raw = array("h", b"".join(frames))
    if len(raw) < WINDOW:
        return []
    cepstra = [coefficients(raw[i:i + WINDOW]) for i in range(0, len(raw) - WINDOW + 1, HOP)]
    if not cepstra:
        return []
    mean = [sum(column) / len(cepstra) for column in zip(*cepstra)]
    result = []
    for vector in cepstra:
        centered = [x - 0.8 * y for x, y in zip(vector, mean)]
        scale = max(math.hypot(*centered), 1.0)
        result.append([round(v / scale, 4) for v in centered])
    return result


def diagnose_features(frames, *, allow_leading_tail=False, frame_slice=None):
    """Trim silence, reject multiple speech bursts, and return diagnostic details."""
    total = len(frames)
    rms = [level(frame) for frame in frames]
    waveform = _waveform_bars(rms)
    floor = sorted(rms)[total // 7] if total else 0.0
    peak = max(rms) if rms else 0.0
    snr_db = round(20 * math.log10(max(peak, 1.0) / max(floor, 1.0)), 1) if total else 0.0

    def fail(reason, start_frame=0, end_frame=0):
        return dict(
            valid=False, reason=reason, start_frame=start_frame, end_frame=end_frame,
            total_frames=total, floor_rms=round(floor, 1), peak_rms=round(peak, 1),
            snr_db=snr_db, voiced_ms=max(0, (end_frame - start_frame) * 20),
            waveform=waveform, vector=[],
        )

    if frame_slice is not None:
        s, e = frame_slice
        s = max(0, min(total, int(s)))
        e = max(0, min(total, int(e)))
        if e - s < 5:
            return fail("手动切分过短", s, e)
        vector = _extract_cepstra(frames[s:e])
        if not vector:
            return fail("有效特征帧不足", s, e)
        return dict(
            valid=True, reason="", start_frame=s, end_frame=e,
            total_frames=total, floor_rms=round(floor, 1), peak_rms=round(peak, 1),
            snr_db=snr_db, voiced_ms=(e - s) * 20, waveform=waveform, vector=vector,
        )

    if total < 10:
        return fail("音频过短")
    if peak < max(100, floor * 1.65):
        return fail("音量过低或接近底噪")
    high = max(floor * 2.4, floor + 0.14 * (peak - floor))
    low = max(floor * 1.65, floor + 0.06 * (peak - floor))
    core = [i for i, value in enumerate(rms) if value >= high]
    if len(core) < 3:
        return fail("有效语音过短")
    # Group core speech frames with gap <= 10 (200 ms) to allow internal stops
    # without bridging distant background noise blips.
    groups = []
    for index in core:
        if not groups or index - groups[-1][-1] > 10:
            groups.append([])
        groups[-1].append(index)
    if allow_leading_tail and len(groups) > 1:
        if groups[0][0] == 0 and groups[1][0] - groups[0][-1] > 10 and len(groups[1]) >= 5:
            e0 = sum((rms[i] - floor) ** 2 for i in groups[0])
            e1 = sum((rms[i] - floor) ** 2 for i in groups[1])
            if e1 >= 0.30 * e0:
                groups.pop(0)
    groups.sort(key=lambda group: sum((rms[i] - floor) ** 2 for i in group), reverse=True)
    main = groups[0]
    first, last = main[0], main[-1] + 1
    if not allow_leading_tail and len(groups) > 1 and sum((rms[i] - floor) ** 2 for i in groups[1]) > (
            0.40 * sum((rms[i] - floor) ** 2 for i in main)):
        return fail("检测到多段等响语音", first, last)
    if allow_leading_tail and len(groups) > 1 and sum((rms[i] - floor) ** 2 for i in groups[1]) > (
            0.55 * sum((rms[i] - floor) ** 2 for i in main)):
        return fail("检测到多段等响语音", first, last)
    # Expand outward continuously while above low threshold (allowing 2-frame plosive dip).
    gap = 0
    idx = first - 1
    while idx >= 0:
        if rms[idx] >= low:
            first = idx
            gap = 0
        else:
            gap += 1
            if gap > 2:
                break
        idx -= 1
    gap = 0
    idx = last
    while idx < total:
        if rms[idx] >= low:
            last = idx + 1
            gap = 0
        else:
            gap += 1
            if gap > 2:
                break
        idx += 1
    if last - first < 6:
        return fail("有效语音过短", first, last)
    if last - first > 65:
        return fail("有效语音过长", first, last)
    # The distinguishing last syllable is often substantially quieter than 爱.
    vector = _extract_cepstra(frames[max(0, first - 2):min(total, last + 3)])
    if not vector:
        return fail("有效特征帧不足", first, last)
    return dict(
        valid=True, reason="", start_frame=first, end_frame=last,
        total_frames=total, floor_rms=round(floor, 1), peak_rms=round(peak, 1),
        snr_db=snr_db, voiced_ms=(last - first) * 20, waveform=waveform, vector=vector,
    )


def features(frames):
    """Trim silence, reject multiple speech bursts and normalize channel coloration."""
    return diagnose_features(frames, allow_leading_tail=False)["vector"]


def distance(a, b):
    """Tail-weighted constrained dynamic time warping with start and end anchors."""
    n, m = len(a), len(b)
    if min(n, m) == 0 or max(n, m) > 2.2 * min(n, m):
        return math.inf
    width = max(5, int(m * 0.25))
    wi = [1.0 + max(0.0, (i / n - 0.35) / 0.65) for i in range(n)]
    wj = [1.0 + max(0.0, (j / m - 0.35) / 0.65) for j in range(m)]
    wsum = sum(wi) + sum(wj)
    previous = [0.0] + [math.inf] * m
    for i, vector in enumerate(a, 1):
        current = [math.inf] * (m + 1)
        center = round(i * m / n)
        wa = wi[i - 1]
        for j in range(max(1, center - width), min(m, center + width) + 1):
            w = 0.5 * (wa + wj[j - 1])
            cost = math.dist(vector, b[j - 1]) * w
            current[j] = min(previous[j - 1] + 2.0 * cost,
                             previous[j] + cost + 0.12 * w,
                             current[j - 1] + cost + 0.12 * w)
        previous = current
    return previous[m] / wsum


def ranks(vector, templates):
    scores = []
    for word, refs in templates.items():
        distances = sorted(distance(vector, ref) for ref in refs)
        if not distances:
            continue
        score = distances[0]
        if word and len(distances) > 1:
            score = 0.75 * score + 0.25 * distances[1]
        scores.append((score, word))
    return sorted(scores)


def match(vector, profile):
    if not vector:
        return ""
    scores = ranks(vector, profile["templates"])
    if len(scores) < 2:
        return ""
    best, word = scores[0]
    if not word or word not in profile["limits"]:
        return ""
    if best > profile["limits"][word] or best + profile["margin"] >= scores[1][0]:
        return ""
    return word


def fit_subset(refs_by_word, neg_refs, limit_add=0.075, margin=0.035):
    refs = {w: list(refs_by_word.get(w, ())) for w in WORDS}
    refs[""] = [v for v in neg_refs if v]
    limits = {}
    for word in WORDS:
        if len(refs[word]) < 2:
            continue
        similar = []
        for i, vector in enumerate(refs[word]):
            other = [distance(vector, ref) for j, ref in enumerate(refs[word]) if i != j]
            similar.append(min(other))
        # A held-out word must beat each other class as well as this ceiling.
        limits[word] = round(min(1.02, sorted(similar)[len(similar) // 2] + limit_add), 4)
    return {"templates": refs, "margin": margin, "limits": limits}


def fit(vectors):
    """Only the first three rounds and the four training negatives are references."""
    refs = {w: [] for w in WORDS}
    for word, vector in zip(PROMPTS[:12], vectors[:12]):
        if vector:
            refs[word].append(vector)
    return fit_subset(refs, vectors[16:20], limit_add=0.065)


def fit_full(vectors):
    """Use all four validated rounds and all six negatives for the final saved profile."""
    refs = {w: [] for w in WORDS}
    for word, vector in zip(PROMPTS[:16], vectors[:16]):
        if vector:
            refs[word].append(vector)
    return fit_subset(refs, vectors[16:22], limit_add=0.075)


def save_profile(path, profile):
    protected = _dpapi(json.dumps(profile, ensure_ascii=False, allow_nan=False).encode(), True)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as file:
        staging = Path(file.name)
        file.write(protected)
    try:
        staging.replace(path)
    finally:
        staging.unlink(missing_ok=True)


def load_profile(path):
    return json.loads(_dpapi(path.read_bytes(), False))


@dataclass
class ShortWord:
    vector: list
    duration: float


class Segmenter:
    """Measure local noise in a rolling window and segment short isolated words."""
    def __init__(self):
        self.warmup = deque(maxlen=8)
        self.background = deque(maxlen=100)
        self.speech = []
        self.quiet = 0
        self.trigger = 0
        self.too_long = False

    def feed(self, frame):
        if len(frame) != FRAME:
            return None
        power = level(frame)
        floor = sorted(self.background)[len(self.background) // 5] if self.background else power
        if not self.speech and not self.too_long:
            self.background.append(power)
            self.warmup.append(frame)
            self.trigger = self.trigger + 1 if power > max(140, floor * 2.0) else 0
            if self.trigger >= 3 and len(self.warmup) == self.warmup.maxlen:
                self.speech = list(self.warmup)
                self.quiet = self.trigger = 0
            return None
        self.quiet = self.quiet + 1 if power < max(120, floor * 1.75) else 0
        if not self.too_long:
            self.speech.append(frame)
            if len(self.speech) > 95:
                self.speech.clear()
                self.too_long = True
        if self.quiet < 12:
            return None
        utterance, self.speech = self.speech, []
        self.warmup.clear()
        self.quiet = 0
        self.too_long = False
        if utterance:
            return ShortWord(features(utterance), len(utterance) * 0.02)
        return None


def segment(frames):
    detector = Segmenter()
    for frame in frames:
        part = detector.feed(frame)
        if part and part.vector:
            return part.vector
    return diagnose_features(frames, allow_leading_tail=True)["vector"]


def segment_diagnosed(frames):
    return diagnose_features(frames, allow_leading_tail=True)


def prompt_audio(say):
    """Generate fixed, local reference words only. Never use the enrollment audio."""
    prompts = {}
    tone = b"".join(struct.pack("<h", round(3500 * math.sin(j * math.pi / 12) *
                                            min(1, j / 120, (1920 - j) / 120))) for j in range(1920))
    for word in dict.fromkeys(PROMPTS):
        raw = array("h", say(word))
        audible = [index for index, value in enumerate(raw) if abs(value) >= 120]
        if not audible:
            raise ValueError("本机语音合成没有产生可用的提示词")
        clip = raw[max(0, audible[0] - 480):audible[-1] + 720]
        prompts[word] = clip.tobytes() + bytes(4800) + tone
    if sum(len(prompts[word]) / 48000 + RESPONSE_FRAMES * 0.02 for word in PROMPTS) > 83:
        raise ValueError("本机语音合成过慢，无法在一次会话内完成校准")
    return prompts


def _pcm_to_wav(raw, rate=16000):
    stream = io.BytesIO()
    with wave.open(stream, "wb") as sound:
        sound.setparams((1, 2, rate, 0, "NONE", "NONE"))
        sound.writeframes(raw)
    return stream.getvalue()


class PersonalWake:
    def __init__(self, folder):
        self.path = folder / "personal-wake.dpapi"
        self.debug_dir = folder / "enroll-debug"
        self.data = None
        self.note = ""
        self.armed_until = 0
        self.preparing = False
        self.debug_enabled = False
        self.prompts = {}
        self.progress = 0
        self.report = None
        self.samples = []
        if self.path.is_file():
            try:
                self.data = load_profile(self.path)
                self.report = self.data["report"]
            except (RuntimeError, ValueError, KeyError, OSError):
                self.note = "无法读取个人模板，仍使用通用识别"
        meta_path = self.debug_dir / "meta.json"
        if meta_path.is_file():
            try:
                loaded = json.loads(meta_path.read_text(encoding="utf-8"))
                if isinstance(loaded, list):
                    self.samples = loaded
            except (OSError, ValueError):
                self.samples = []

    @property
    def armed(self):
        return self.armed_until > time.monotonic()

    def enabled(self, rules):
        if not self.data or not self.data["enabled"]:
            return None
        routes = {rule.word: rule.mode for rule in rules}
        if any(routes.get(w) != mode for w, mode in self.data["routes"].items()):
            return None
        return self.data

    def status(self, rules):
        return dict(armed=self.armed, preparing=self.preparing, step=self.progress, total=len(PROMPTS),
                    saved=self.data is not None, enabled=bool(self.enabled(rules)), note=self.note,
                    prompt=PROMPTS[self.progress - 1] if self.progress else "", report=self.report,
                    debug_armed=self.debug_enabled, debug_count=len(self.samples))

    def update(self, action, rules):
        self.armed_until = 0
        self.debug_enabled = False
        self.prompts.clear()
        if action == "delete":
            self.path.unlink(missing_ok=True)
            self.data = self.report = None
            self.note = "已删除本机个人模板"
        elif action == "cancel":
            self.note = "已取消校准"
        elif action in ("enable", "disable") and self.data:
            updated = dict(self.data, enabled=action == "enable")
            if action == "enable" and not updated["routes"].items() <= {r.word: r.mode for r in rules}.items():
                raise ValueError("口令或模式已改变，请重新校准")
            save_profile(self.path, updated)
            self.data = updated
            self.note = "已启用" if updated["enabled"] else "已停用"
        else:
            raise ValueError("没有可操作的个人模板")

    async def arm(self, studio, say, debug=False):
        if self.preparing or self.armed:
            raise ValueError("正在准备或等待校准")
        if not set(WORDS) <= {rule.word for rule in studio.settings.rules}:
            raise ValueError("请先配置小爱聊、小爱记、小爱录和小爱听")
        self.preparing = True
        try:
            prompts = await asyncio.to_thread(prompt_audio, say)
            if studio.active:
                raise ValueError("请结束当前会话后再开始校准")
            self.prompts = prompts
            self.debug_enabled = bool(debug)
            self.armed_until = time.monotonic() + 300
            self.note = "已就绪。五分钟内说「小爱同学，开始双子对话」"
        finally:
            self.preparing = False

    def _save_debug_samples(self, raw_clips, diags):
        self.debug_dir.mkdir(parents=True, exist_ok=True)
        samples = []
        for idx, (word, raw, diag) in enumerate(zip(PROMPTS, raw_clips, diags), 1):
            (self.debug_dir / f"sample_{idx:02d}.pcm").write_bytes(raw)
            asr_lines = transcribe(raw + bytes(38400))
            samples.append(dict(
                index=idx,
                round=f"第{(idx - 1) // 4 + 1}轮" if idx <= 16 else "近音对照",
                prompt=word,
                valid=bool(diag["valid"]),
                reason=diag["reason"],
                start_frame=diag["start_frame"],
                end_frame=diag["end_frame"],
                total_frames=diag["total_frames"],
                floor_rms=diag["floor_rms"],
                peak_rms=diag["peak_rms"],
                snr_db=diag["snr_db"],
                voiced_ms=diag["voiced_ms"],
                waveform=diag["waveform"],
                asr_text=" ".join(asr_lines),
                manual_trim=False,
            ))
        (self.debug_dir / "meta.json").write_text(
            json.dumps(samples, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        self.samples = samples

    def get_samples(self):
        return {"count": len(self.samples), "samples": list(self.samples)}

    def sample_wav(self, index, cut=False):
        if not 1 <= index <= len(PROMPTS):
            raise ValueError("样本编号无效")
        pcm_path = self.debug_dir / f"sample_{index:02d}.pcm"
        if not pcm_path.is_file():
            raise FileNotFoundError("找不到该样本录音")
        raw = pcm_path.read_bytes()
        if cut and 1 <= index <= len(self.samples):
            info = self.samples[index - 1]
            s = info.get("start_frame", 0)
            e = info.get("end_frame", 0)
            if e > s:
                start_byte = max(0, s - 2) * FRAME
                end_byte = min(len(raw), (e + 3) * FRAME)
                raw = raw[start_byte:end_byte]
        return _pcm_to_wav(raw, 16000)

    def trim_sample(self, index, start_frame=None, end_frame=None, reset=False):
        if not 1 <= index <= len(self.samples):
            raise ValueError("样本编号无效")
        pcm_path = self.debug_dir / f"sample_{index:02d}.pcm"
        if not pcm_path.is_file():
            raise FileNotFoundError("找不到该样本录音")
        raw = pcm_path.read_bytes()
        frames = [raw[i:i + FRAME] for i in range(0, len(raw) - (len(raw) % FRAME), FRAME)]
        if reset:
            diag = diagnose_features(frames, allow_leading_tail=True)
            manual_trim = False
        else:
            if start_frame is None or end_frame is None:
                raise ValueError("请提供起止帧范围")
            diag = diagnose_features(frames, frame_slice=(start_frame, end_frame))
            manual_trim = True
        s, e = diag["start_frame"], diag["end_frame"]
        asr_raw = raw[max(0, s - 2) * FRAME:min(len(frames), e + 3) * FRAME] if e > s else raw
        asr_lines = transcribe(asr_raw + bytes(38400))
        entry = dict(self.samples[index - 1])
        entry.update(
            valid=bool(diag["valid"]),
            reason=diag["reason"],
            start_frame=s,
            end_frame=e,
            total_frames=diag["total_frames"],
            floor_rms=diag["floor_rms"],
            peak_rms=diag["peak_rms"],
            snr_db=diag["snr_db"],
            voiced_ms=diag["voiced_ms"],
            waveform=diag["waveform"],
            asr_text=" ".join(asr_lines),
            manual_trim=manual_trim,
        )
        self.samples[index - 1] = entry
        (self.debug_dir / "meta.json").write_text(
            json.dumps(self.samples, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        return entry

    def reevaluate(self, rules):
        from keyword_audio import test_audio
        if len(self.samples) != len(PROMPTS):
            raise ValueError("调试样本不完整，无法重新生成模板")
        vectors = []
        raw_clips = []
        for idx, info in enumerate(self.samples, 1):
            pcm_path = self.debug_dir / f"sample_{idx:02d}.pcm"
            if not pcm_path.is_file():
                raise ValueError("调试录音文件缺失，无法重新生成模板")
            raw = pcm_path.read_bytes()
            raw_clips.append(raw)
            frames = [raw[i:i + FRAME] for i in range(0, len(raw) - (len(raw) % FRAME), FRAME)]
            if info.get("manual_trim"):
                diag = diagnose_features(frames, frame_slice=(info["start_frame"], info["end_frame"]))
            else:
                diag = diagnose_features(frames, allow_leading_tail=True)
            vectors.append(diag["vector"])
            info["valid"] = bool(diag["valid"])
            info["reason"] = diag["reason"]
            info["start_frame"] = diag["start_frame"]
            info["end_frame"] = diag["end_frame"]
            info["voiced_ms"] = diag["voiced_ms"]
        baseline = []
        for idx in (12, 13, 14, 15, 20, 21):
            _, rule = test_audio(raw_clips[idx] + bytes(38400), rules)
            baseline.append(rule.word if rule else "")
        cv_baseline = []
        for idx in range(16):
            _, rule = test_audio(raw_clips[idx] + bytes(38400), rules)
            cv_baseline.append(rule.word if rule else "")
        self.evaluate(vectors, baseline, rules, cv_baseline=cv_baseline)
        (self.debug_dir / "meta.json").write_text(
            json.dumps(self.samples, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        return self.status(rules)

    def clear_debug(self):
        if self.debug_dir.is_dir():
            for child in self.debug_dir.iterdir():
                child.unlink(missing_ok=True)
            self.debug_dir.rmdir()
        self.samples = []

    async def collect(self, frames, play, rules):
        """The next manual session after arming bypasses every normal output."""
        from keyword_audio import test_audio
        from stop_word import StopDetector
        self.armed_until = 0
        save_debug = self.debug_enabled
        self.debug_enabled = False
        self.note = "校准中，请听到短音后跟读"
        vectors = []
        validation = []
        cv_tasks = []
        raw_clips = []
        diags = []
        try:
            for index in range(25):
                if await anext(frames, None) is None:
                    return
            for index, word in enumerate(PROMPTS):
                self.progress = index + 1
                clip = self.prompts[word]
                stop = await asyncio.to_thread(StopDetector)
                await play(clip)
                # Drop playback, transport latency and the cue's acoustic tail.
                skip = math.ceil(len(clip) / 960) + SKIP_EXTRA_FRAMES
                response = []
                for frame_number in range(skip + RESPONSE_FRAMES - SKIP_EXTRA_FRAMES):
                    frame = await anext(frames, None)
                    if frame is None:
                        return
                    if frame_number >= skip:
                        if await asyncio.to_thread(stop.feed, frame):
                            return
                        response.append(frame)
                diag = await asyncio.to_thread(segment_diagnosed, response)
                vectors.append(diag["vector"])
                raw_joined = b"".join(response)
                if save_debug:
                    raw_clips.append(raw_joined)
                    diags.append(diag)
                if index in (12, 13, 14, 15, 20, 21):
                    validation.append(asyncio.create_task(asyncio.to_thread(
                        test_audio, raw_joined + bytes(38400), rules)))
                if index < 16:
                    cv_tasks.append(asyncio.create_task(asyncio.to_thread(
                        test_audio, raw_joined + bytes(38400), rules)))
                response.clear()
            baseline = []
            for task in validation:
                _, rule = await task
                baseline.append(rule.word if rule else "")
            cv_baseline = []
            for task in cv_tasks:
                _, rule = await task
                cv_baseline.append(rule.word if rule else "")
            self.evaluate(vectors, baseline, rules, cv_baseline=cv_baseline)
            if save_debug and len(raw_clips) == len(PROMPTS):
                await asyncio.to_thread(self._save_debug_samples, raw_clips, diags)
        finally:
            for task in validation + cv_tasks:
                task.cancel()
            await asyncio.gather(*validation, *cv_tasks, return_exceptions=True)
            self.prompts.clear()
            self.progress = 0
            self.debug_enabled = False
            if self.note.startswith("校准中"):
                self.note = "校准已中止，原设置保持不变"

    def evaluate(self, vectors, baseline, rules, cv_baseline=None):
        data = fit(vectors)
        held = [match(vectors[i], data) for i in (12, 13, 14, 15, 20, 21)]
        if cv_baseline is None:
            off_target = {w for i, w in enumerate(held) if w and (i >= 4 or w != WORDS[i])}
            accepted = [word for i, word in enumerate(WORDS)
                        if held[i] == word and word not in off_target and baseline[i] != word]
            if not all(vectors[i] for i in (16, 17, 20, 21)):
                accepted = []
            self.report = dict(before=sum(word == baseline[i] for i, word in enumerate(WORDS)),
                               added=accepted, negatives=sum(bool(w) for w in held[4:]),
                               usable=[int(bool(v)) for v in vectors], template=held, original=baseline)
        else:
            cv_added = {w: 0 for w in WORDS}
            cv_off_target = set()
            for hold_round in range(4):
                refs = {w: [vectors[r * 4 + wi] for r in range(4) if r != hold_round and vectors[r * 4 + wi]]
                        for wi, w in enumerate(WORDS)}
                fold_data = fit_subset(refs, vectors[16:20], limit_add=0.075)
                for wi, word in enumerate(WORDS):
                    idx = hold_round * 4 + wi
                    pred = match(vectors[idx], fold_data)
                    if not pred:
                        continue
                    if pred != word:
                        cv_off_target.add(pred)
                    elif cv_baseline[idx] != word:
                        cv_added[word] += 1
            neg_fp_words = set()
            refs_all = {w: [vectors[r * 4 + wi] for r in range(4) if vectors[r * 4 + wi]]
                        for wi, w in enumerate(WORDS)}
            for ni in range(16, 22):
                neg_refs = [vectors[k] for k in range(16, 22) if k != ni]
                neg_data = fit_subset(refs_all, neg_refs, limit_add=0.075)
                pred = match(vectors[ni], neg_data)
                if pred:
                    neg_fp_words.add(pred)
            accepted = [word for word in WORDS
                        if cv_added[word] >= 1 and word not in cv_off_target and word not in neg_fp_words]
            if not all(vectors[i] for i in (16, 17, 20, 21)):
                accepted = []
            self.report = dict(
                before=sum(word == baseline[i] for i, word in enumerate(WORDS)),
                added=accepted,
                negatives=len(neg_fp_words),
                usable=[int(bool(v)) for v in vectors],
                template=held,
                original=baseline,
                cv_before=sum(cv_baseline[i] == PROMPTS[i] for i in range(16)),
                cv_added=cv_added,
            )
        if not accepted:
            self.note = f"有效样本 {sum(bool(v) for v in vectors)}/{len(PROMPTS)}，未达到启用条件，保留原配置"
            return
        if cv_baseline is not None:
            data = fit_full(vectors)
        data["limits"] = {w: data["limits"][w] for w in accepted}
        data["enabled"] = True
        data["routes"] = {rule.word: rule.mode for rule in rules if rule.word in accepted}
        data["report"] = self.report
        save_profile(self.path, data)
        self.data = data
        self.note = "已验证并启用个人模板"
