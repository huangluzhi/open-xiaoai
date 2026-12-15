"""Synthetic profile tests. No access to an enrolled speaker or microphone."""
import asyncio
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import AsyncMock, patch
import os
import unittest

from personal_wake import (WORDS, PROMPTS, PersonalWake, match, load_profile,
                           RESPONSE_FRAMES, diagnose_features)
from studio import Studio, Settings, Rule
from test_studio import samples


def synthetic_vectors():
    vectors = []
    for i, word in enumerate(PROMPTS):
        index = list(dict.fromkeys(PROMPTS)).index(word)
        vectors.append([[float(k == index) for k in range(13)] for _ in range(25)])
    return vectors


class PersonalTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.folder = Path(self.enterContext(TemporaryDirectory()))
        self.studio = Studio(folder=self.folder)
        self.studio.settings = Settings(standby=True, rules=[
            Rule(word=word, mode=mode) for word,mode in zip(WORDS, ("live","text","both","audio"))])
        self.profile = self.studio.profile
        self.rules = self.studio.settings.rules

    @unittest.skipUnless(os.name == "nt", "Windows DPAPI required")
    def test_private_storage_enable_disable_delete_and_ambiguity(self):
        vectors = synthetic_vectors()
        self.profile.evaluate(vectors, [""] * 6, self.rules)
        self.assertNotIn("小爱".encode(), self.profile.path.read_bytes())
        profile = PersonalWake(self.folder)
        data = profile.enabled(self.rules)
        self.assertEqual(match(vectors[12],data), "小爱聊")
        self.assertFalse(match(vectors[20],data))
        self.assertFalse(profile.enabled(self.rules[1:]))
        profile.update("disable", self.rules)
        self.assertFalse(PersonalWake(self.folder).enabled(self.rules))
        profile.update("enable", self.rules)
        self.assertTrue(load_profile(profile.path)["enabled"])
        profile.update("delete", self.rules)
        self.assertFalse(profile.path.exists())
        self.assertFalse(profile.enabled(self.rules))

    def test_no_improvement_never_activates(self):
        vectors = synthetic_vectors()
        self.profile.evaluate(vectors, [*WORDS,"",""],self.rules)
        self.assertIsNone(self.profile.data)
        self.assertFalse(self.profile.path.exists())

    def test_bad_negative_rejects_matching_word(self):
        vectors = synthetic_vectors()
        vectors[20] = vectors[0]
        self.profile.evaluate(vectors, ["", *WORDS[1:],"",""], self.rules)
        self.assertFalse(self.profile.path.exists())

    async def test_enrollment_isolated_from_all_normal_routes(self):
        self.profile.armed_until = float("inf")
        self.profile.prompts = {word: bytes(960) for word in PROMPTS}
        queue = asyncio.Queue()
        self.studio.listeners.add(queue)
        play = AsyncMock()
        with patch("studio.converse") as cloud, patch.object(self.studio, "capture") as normal, \
                patch("stop_word.StopDetector") as stop, patch("keyword_audio.test_audio",return_value=("",None)):
            stop.return_value.feed.return_value = False
            await self.studio.run(samples(bytes(640*(25+len(PROMPTS)*(RESPONSE_FRAMES+1)))),play)
            self.assertEqual(play.await_count,len(PROMPTS))
            self.assertFalse(self.profile.armed)
            self.assertFalse(self.profile.prompts)
            self.assertFalse(self.profile.path.exists())
            self.assertFalse(self.studio.lines or self.studio.recording)
            self.assertTrue(queue.empty())
            cloud.assert_not_called()
            normal.assert_not_called()

    async def test_aborted_session_has_no_template(self):
        self.profile.armed_until=float("inf")
        self.profile.prompts={word:bytes(960) for word in PROMPTS}
        await self.studio.run(samples(bytes(640)),AsyncMock())
        self.assertFalse(self.profile.armed)
        self.assertFalse(self.profile.prompts)
        self.assertFalse(self.profile.path.exists())

    def test_diagnose_features_handles_short_speech_leading_tail_and_reasons(self):
        import struct
        quiet = [b"\x00\x00" * 320 for _ in range(30)]
        self.assertEqual(diagnose_features(quiet)["reason"], "音量过低或接近底噪")
        short = [b"\x00\x00" * 320 for _ in range(5)]
        self.assertEqual(diagnose_features(short)["reason"], "音频过短")
        tone = struct.pack("<320h", *([2400 if i % 2 else -2400 for i in range(320)]))
        noise = b"\x00\x00" * 320
        # Leading beep tail (frames 0..2) followed by silence then 6 frames (120ms) of speech
        frames = [tone] * 3 + [noise] * 14 + [tone] * 6 + [noise] * 10
        diag_strict = diagnose_features(frames, allow_leading_tail=False)
        self.assertFalse(diag_strict["valid"])
        diag_clean = diagnose_features(frames, allow_leading_tail=True)
        self.assertTrue(diag_clean["valid"])
        self.assertEqual(diag_clean["start_frame"], 17)
        self.assertEqual(diag_clean["end_frame"], 23)
        self.assertTrue(diag_clean["vector"])

    async def test_debug_samples_save_trim_reevaluate_and_clear(self):
        import struct
        self.profile.armed_until = float("inf")
        self.profile.debug_enabled = True
        self.profile.prompts = {word: bytes(960) for word in PROMPTS}
        tone = struct.pack("<320h", *([2400 if i % 2 else -2400 for i in range(320)]))
        raw_frames = bytes(640 * 25) + (tone * (RESPONSE_FRAMES + 1)) * len(PROMPTS)
        with patch("stop_word.StopDetector") as stop, \
                patch("keyword_audio.test_audio", return_value=("", None)), \
                patch("personal_wake.transcribe", return_value=["小爱记"]):
            stop.return_value.feed.return_value = False
            await self.studio.run(samples(raw_frames), AsyncMock())
        self.assertEqual(len(self.profile.samples), len(PROMPTS))
        wav = self.profile.sample_wav(1, cut=False)
        self.assertTrue(wav.startswith(b"RIFF"))
        with patch("personal_wake.transcribe", return_value=["小爱记"]):
            trimmed = self.profile.trim_sample(1, start_frame=5, end_frame=20)
        self.assertTrue(trimmed["manual_trim"])
        self.assertEqual((trimmed["start_frame"], trimmed["end_frame"]), (5, 20))
        with patch("keyword_audio.test_audio", return_value=("", None)):
            status = self.profile.reevaluate(self.rules)
        self.assertEqual(status["debug_count"], len(PROMPTS))
        self.profile.clear_debug()
        self.assertFalse(self.profile.debug_dir.exists())
        self.assertEqual(self.profile.samples, [])

    @unittest.skipUnless(os.name == "nt", "Windows DPAPI required")
    def test_cv_evaluation_enables_clean_words_and_rejects_negative_fp(self):
        vectors = synthetic_vectors()
        self.profile.evaluate(vectors, [""] * 6, self.rules, cv_baseline=[""] * 16)
        self.assertEqual(self.profile.data["routes"], {r.word: r.mode for r in self.rules})
        self.assertEqual(len(self.profile.data["templates"]["小爱记"]), 4)
        self.assertEqual(len(self.profile.data["templates"][""]), 6)
        # Inject a negative false positive matching 小爱聊
        bad = synthetic_vectors()
        bad[20] = bad[0]
        self.profile.evaluate(bad, [""] * 6, self.rules, cv_baseline=[""] * 16)
        self.assertNotIn("小爱聊", self.profile.data["routes"])
