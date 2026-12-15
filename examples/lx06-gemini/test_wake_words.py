"""Three-syllable Mandarin wake words used on the paired LX06."""
import asyncio
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from local_speech import match_rule
from keyword_audio import WakeDetector
from studio import Rule, Studio, Settings
from test_studio import samples


RULES = [Rule(word=word, mode=mode) for word, mode in
         [("小爱聊", "live"), ("小爱记", "text"), ("小爱录", "both"), ("小爱听", "audio")]]


class WakeWordsTest(unittest.IsolatedAsyncioTestCase):
    def test_repeated_and_joined_wake_words(self):
        from keyword_audio import joined_rule
        for text, hit, expected in [
            ("小爱聊小爱聊小爱聊", "", "live"),
            ("小爱既小爱记", "小爱记", "text"),
            ("小艾听，小爱听", "", "audio"),
            ("小艾陆小爱鹿", "小爱录", "both"),
            ("小爱聊今天星期几", "小爱聊", "live"),
            ("小 I 即明天八点开会", "小爱记", "text"),
            ("小 Igy 今天阳光很好", "小爱记", "text"),
            ("小爱听歌", "小爱听", None),
            ("小艾听音乐", "小爱听", None),
            ("小爱同学现在几点", "小爱听", None),
            ("小爱记录一下", "小爱记", None),
            ("小爱录音", "小爱录", None),
            ("我要小爱聊今天星期几", "小爱聊", None),
            ("小爱聊小爱记", "小爱聊", None),
            ("小爱聊小爱停", "小爱聊", None),
            ("小爱停", "小爱听", None),
            ("小爱聊今天星期几", "", None),
        ]:
            with self.subTest(text=text, hit=hit):
                result = joined_rule(text, hit, RULES)
                self.assertEqual(result.mode if result else None, expected)

    def test_stop_word_is_reserved(self):
        for word in ("小爱停", "小艾停", "小爱婷"):
            with self.assertRaises(ValueError):
                Settings(rules=[Rule(word=word, mode="audio")])

    def test_silence_conflicts_and_stop_never_start_a_session(self):
        with patch("keyword_audio.SpotterStream") as stream, patch("keyword_audio.spotter"), \
                patch("keyword_audio.keyword_lines", return_value=("test",)), patch("studio.Decoder") as decoder:
            for words, text in [(["小爱聊"], ""), (["小爱聊", "小爱录"], "小爱录"),
                                (["STOP", "小爱听"], "小爱听"), (["小爱听", "STOP"], "小爱听")]:
                with self.subTest(words=words, text=text):
                    detector = WakeDetector(RULES, decoder)
                    stream.return_value.feed.side_effect = words + [""] * (16 - len(words))
                    decoder.return_value.feed.side_effect = [(text, False)] * 15 + [(text, True)]
                    results = [detector.feed(bytes(2560)) for _ in range(16)]
                    self.assertFalse(any(result and result[1] for result in results))

    def test_acoustic_candidate_need_not_wait_for_multiword_final(self):
        with patch("keyword_audio.SpotterStream") as stream, patch("keyword_audio.spotter"), \
                patch("keyword_audio.keyword_lines", return_value=("test",)), patch("studio.Decoder") as decoder:
            for text, expected in [("小二厅", "audio"), ("小爱听歌", None), ("小爱同学", None)]:
                with self.subTest(text=text):
                    detector = WakeDetector(RULES, decoder)
                    stream.return_value.feed.side_effect = ["小爱听"] + [""] * 13
                    decoder.return_value.feed.side_effect = [("小爱", False)] * 6 + [(text, False)] * 8
                    results = [detector.feed(bytes(2560)) for _ in range(14)]
                    hits = [result[1].mode for result in results if result and result[1]]
                    self.assertEqual(hits, [expected] if expected else [])

    def setUp(self):
        self.folder = Path(self.enterContext(TemporaryDirectory()))

    async def test_completed_window_clears_only_standby_errors(self):
        studio = Studio(folder=self.folder)
        studio.settings = Settings(standby=True, rules=RULES)
        with patch.object(studio, "wait_word", side_effect=[TimeoutError(), None, None]):
            await studio.standby(samples(b""))
            self.assertIn("TimeoutError", studio.problem)
            await studio.standby(samples(b""))
            self.assertEqual(studio.problem, "")
            studio.problem = "桌面输入失败"
            await studio.standby(samples(b""))
            self.assertEqual(studio.problem, "桌面输入失败")

    async def test_standby_continues_decoder_only_across_adjacent_windows(self):
        studio = Studio(folder=self.folder)
        studio.settings = Settings(standby=True, rules=RULES)
        with patch("studio.Decoder") as decoder:
            decoder.return_value.feed.side_effect = [
                ("小", False), ("小爱聊", True), ("小", False), ("听", True),
            ]
            self.assertIsNone(await studio.standby(samples(bytes(640))))
            self.assertEqual(await studio.standby(samples(bytes(640))), "live")
            self.assertEqual(decoder.call_count, 1)
            self.assertIsNone(await studio.standby(samples(bytes(640))))
            self.assertEqual(decoder.call_count, 2)
            await asyncio.sleep(2.1)
            self.assertIsNone(await studio.standby(samples(bytes(640))))
            self.assertEqual(decoder.call_count, 3)

    async def test_realistic_finals_in_standby_and_gate(self):
        studio = Studio(folder=self.folder)
        studio.settings = Settings(standby=True, rules=RULES)
        with patch("studio.Decoder") as decoder:
            for final, expected in [("小爱聊", "live"), ("小艾记。", "text"), ("小艾露", "both"),
                                    ("小爱路", "both"), ("小爱听", "audio")]:
                with self.subTest(final=final):
                    decoder.return_value.feed.return_value = (final, True)
                    for standby in [True, False]:
                        self.assertEqual(await studio.wait_word(samples(bytes(640)), standby), expected)

    def test_no_similar_phrases_or_partial_commands(self):
        for phrase in ["小爱", "小爱同学", "小艾同学", "小爱听歌", "小爱了", "小爱鸡", "我想小爱录", "小爱记录"]:
            self.assertIsNone(match_rule(phrase, RULES), phrase)

    async def test_keyword_hit_requires_complete_short_command(self):
        studio = Studio(folder=self.folder)
        studio.settings = Settings(standby=True, rules=RULES)
        with patch("studio.Decoder") as decoder, patch("keyword_audio.SpotterStream") as engine, \
                patch("keyword_audio.spotter"), patch("keyword_audio.keyword_lines", return_value=("test",)):
            engine.return_value.feed.return_value = "小爱听"
            for transcript, expected in [("小二厅", "audio"), ("小爱同学", None),
                                         ("小爱听歌", None), ("小爱停", None), ("小艾停", None)]:
                with self.subTest(transcript=transcript):
                    decoder.return_value.feed.return_value = (transcript, True)
                    result = await studio.wait_word(samples(bytes(2560)), standby=True)
                    self.assertEqual(result, expected)
            engine.return_value.feed.return_value = "STOP"
            decoder.return_value.feed.side_effect = [None, None, None, ("小爱听", True)]
            self.assertIsNone(await studio.wait_word(samples(bytes(2560)), standby=True))

    def test_exact_priority_and_ambiguous_aliases(self):
        rules = RULES + [Rule(word="小爱路", mode="audio")]
        self.assertEqual(match_rule("小爱路", rules).mode, "audio")
        self.assertEqual(match_rule("小爱录", rules).mode, "both")
        self.assertIsNone(match_rule("小艾露", rules))

    def test_speaker_recognized_words_with_scoped_alias(self):
        rules = list(RULES)
        rules[1] = Rule(word="小爱记", mode="text", aliases=["小二记"])
        for text, mode in zip(["小二记", "小爱聊", "小爱鹿", "小爱听"],
                              ["text", "live", "both", "audio"]):
            self.assertEqual(match_rule(text, rules).mode, mode)
        self.assertIsNone(match_rule("小二记", RULES))
        self.assertIsNone(match_rule("小二记一下", rules))
        with self.assertRaises(ValueError):
            Settings(rules=rules + [Rule(word="小二记", mode="live")])

    def test_contracted_call_accepts_xia4_compression(self):
        from keyword_audio import contracted_call
        self.assertTrue(contracted_call("下路", "小爱录"))
        self.assertFalse(contracted_call("下路", "小爱听"))
        self.assertFalse(contracted_call("小停", "小爱听"))
