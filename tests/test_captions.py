"""Testy bez DaVinci Resolve. Uruchom:  python3 -m unittest discover tests -v"""
import array
import importlib.util
import math
import os
import random
import shutil
import tempfile
import unittest
import wave

HERE = os.path.dirname(os.path.abspath(__file__))
SCRIPT = os.path.join(HERE, "..", "Lepsze Snap Captions.py")
spec = importlib.util.spec_from_file_location("lsc", SCRIPT)
lsc = importlib.util.module_from_spec(spec)
spec.loader.exec_module(lsc)

COMP = '''Composition {
	Tools = {
		Follower1 = StyledTextFollower {
			Inputs = { Text = Input { Value = StyledText { Value = "a } b" }, }, },
		},
		Fade = BezierSpline {
			SplineColor = { Red = 179, Green = 28, Blue = 244 },
			KeyFrames = {
				[0] = { 0, RH = { 6.5, 0.01 } },
				[30] = { 1, LH = { 22.3, 0.985 }, Flags = { LockedY = true } }
			}
		},
		Other = BezierSpline {
			KeyFrames = {
				[0] = { 5 }
			}
		}
	}
}'''


def tone(seconds, volume=8000, rate=lsc.RATE):
    return [int(volume * math.sin(2 * math.pi * 300 * i / rate)) for i in range(int(seconds * rate))]


def quiet(seconds, rate=lsc.RATE):
    rng = random.Random(1)
    return [rng.randint(-5, 5) for _ in range(int(seconds * rate))]


def write_wav(path, samples, rate=lsc.RATE):
    with wave.open(path, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(array.array("h", samples).tobytes())


class FakeMedia:
    def __init__(self, path, fps=30.0):
        self.props = {"File Path": path, "FPS": fps}

    def GetClipProperty(self, key):
        return self.props[key]


class FakeClip:
    def __init__(self, start, end, name="", media=None, source=0, source_end=None):
        self.start, self.end, self.name, self.media = start, end, name, media
        self.source = source
        self.source_end = source + end - start if source_end is None else source_end

    def GetStart(self): return self.start
    def GetEnd(self): return self.end
    def GetDuration(self): return self.end - self.start
    def GetName(self): return self.name
    def GetClipEnabled(self): return True
    def GetMediaPoolItem(self): return self.media
    def GetSourceStartFrame(self): return self.source
    def GetSourceEndFrame(self): return self.source_end


class FakeTimeline:
    def __init__(self, fps=30, drop="0", **tracks):
        self.settings = {"timelineFrameRate": fps, "timelineDropFrameTimecode": drop}
        self.tracks = tracks

    def GetSetting(self, key): return self.settings[key]
    def GetItemListInTrack(self, kind, index): return self.tracks.get(kind, [])


class Timecode(unittest.TestCase):
    def test_plain(self):
        self.assertEqual(lsc.frame_to_timecode(108029, FakeTimeline(30)), "01:00:00:29")
        self.assertEqual(lsc.frame_to_timecode(86400, FakeTimeline(23.976)), "01:00:00:00")

    def test_drop_frame(self):
        t = FakeTimeline(29.97, "1")
        self.assertEqual(lsc.frame_to_timecode(1799, t), "00:00:59;29")
        self.assertEqual(lsc.frame_to_timecode(1800, t), "00:01:00;02")
        self.assertEqual(lsc.frame_to_timecode(17982, t), "00:10:00;00")
        self.assertEqual(lsc.frame_to_timecode(107892, t), "01:00:00;00")


@unittest.skipUnless(shutil.which("ffmpeg") or os.path.exists("/opt/homebrew/bin/ffmpeg"), "brak ffmpeg")
class Audio(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.dir)
        self.src = os.path.join(self.dir, "src.wav")
        write_wav(self.src, [0] * 48000 + tone(1, rate=48000) + [0] * 48000, 48000)
        self.out = os.path.join(self.dir, "out.wav")

    def first_sound(self):
        with wave.open(self.out) as w:
            data = array.array("h", w.readframes(w.getnframes()))
        return next(i for i, x in enumerate(data) if abs(x) > 500) / lsc.RATE, len(data) / lsc.RATE

    def test_leading_gap_is_kept(self):
        # Regresja: zapas ciszy ginął i wszystkie słowa wchodziły pół sekundy za wcześnie.
        clip = FakeClip(1015, 1045, "a", FakeMedia(self.src), source=30)
        lsc.extract_audio(FakeTimeline(audio=[clip]), 1, 1000, 1060, 30.0, self.out)
        start, length = self.first_sound()
        self.assertAlmostEqual(start, 0.5, delta=0.01)
        self.assertAlmostEqual(length, 2.0, delta=0.001)

    def test_clip_cut_by_range_start(self):
        clip = FakeClip(1000, 1060, "a", FakeMedia(self.src), source=0)
        lsc.extract_audio(FakeTimeline(audio=[clip]), 1, 1015, 1060, 30.0, self.out)
        self.assertAlmostEqual(self.first_sound()[0], 0.5, delta=0.01)

    def test_clear_errors(self):
        fast = FakeClip(0, 30, "szybki", FakeMedia(self.src), source_end=60)
        with self.assertRaisesRegex(lsc.CaptionError, "prędkość"):
            lsc.extract_audio(FakeTimeline(audio=[fast]), 1, 0, 30, 30.0, self.out)
        with self.assertRaisesRegex(lsc.CaptionError, "nie ma pliku"):
            lsc.extract_audio(FakeTimeline(audio=[FakeClip(0, 30, "x")]), 1, 0, 30, 30.0, self.out)
        with self.assertRaisesRegex(lsc.CaptionError, "nie ma dźwięku"):
            lsc.extract_audio(FakeTimeline(audio=[]), 1, 0, 30, 30.0, self.out)


class Onsets(unittest.TestCase):
    def levels(self, samples):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "a.wav")
            write_wav(path, samples)
            return lsc.loudness(path)

    def test_word_after_pause_starts_with_the_sound(self):
        # Regresja: słowo po pauzie nie może wejść w ciszy.
        s = quiet(0.5) + tone(0.4) + quiet(0.6) + tone(0.4) + quiet(0.3)
        found = lsc.find_onsets([("raz", 0.7, 0.7), ("dwa", 1.7, 1.7)], self.levels(s))
        self.assertAlmostEqual(found[0], 0.5, delta=0.034)
        self.assertAlmostEqual(found[1], 1.5, delta=0.034)

    def test_onsets_always_grow(self):
        s = quiet(0.2) + tone(1.0) + quiet(0.2)
        words = [("a", 0.4, 0.4), ("i", 0.4, 0.4), ("w", 0.41, 0.41), ("to", 0.6, 0.6)]
        found = lsc.find_onsets(words, self.levels(s))
        self.assertTrue(all(b > a for a, b in zip(found, found[1:])), found)

    def test_times_past_the_end_do_not_crash(self):
        found = lsc.find_onsets([("a", 0.1, 0.1), ("b", 9.0, 9.0)], self.levels(tone(0.5)))
        self.assertEqual(len(found), 2)


class Align(unittest.TestCase):
    def heard(self, text):
        return [(w, 0, 0) for w in text.split()]

    def test_punctuation_and_case_do_not_matter(self):
        times, guessed = lsc.align(["Zażółć,", "GĘŚLĄ!"], self.heard("zażółć gęślą"), [1.0, 2.0], 3)
        self.assertEqual((times, guessed), ([1.0, 2.0], 0))

    def test_one_misheard_word_keeps_its_time(self):
        times, _ = lsc.align("mam dwie godziny czasu".split(), self.heard("mam dwie godzinę czasu"), [1, 2, 3, 4], 5)
        self.assertEqual(times, [1, 2, 3, 4])

    def test_missing_words_are_spread_between_neighbours(self):
        times, guessed = lsc.align("a b c d".split(), self.heard("a d"), [1.0, 4.0], 5)
        self.assertEqual(guessed, 2)
        self.assertEqual(times, sorted(times))
        self.assertTrue(1.0 < times[1] < times[2] < 4.0)

    def test_missing_at_both_ends(self):
        times, guessed = lsc.align("x jeden dwa trzy y".split(), self.heard("jeden dwa trzy"), [1.0, 2.0, 3.0], 4)
        self.assertEqual(guessed, 2)
        self.assertTrue(0 <= times[0] < 1.0 and 3.0 < times[4] < 4.0, times)

    def test_wrong_audio_is_refused(self):
        with self.assertRaisesRegex(lsc.CaptionError, "nie zgadzają się"):
            lsc.align("zupełnie inny tekst napisów".split(), self.heard("coś"), [1.0], 5)


class Curves(unittest.TestCase):
    def keys(self, text, name="Fade"):
        return lsc.read_keys(lsc.spline_block(text, name)[2])

    def value(self, keys, t):
        """Wartość krzywej (liniowo między kluczami), tak jak czyta ją słowo."""
        keys = [(k[0], float(k[1])) for k in keys]
        if t <= keys[0][0]:
            return keys[0][1]
        for (a, x), (b, y) in zip(keys, keys[1:]):
            if a <= t <= b:
                return x + (y - x) * (t - a) / (b - a)
        return keys[-1][1]

    def test_every_word_starts_at_its_own_frame(self):
        words, zone = [(0, 0), (4, 11), (9, 40)], 1000
        keys = self.keys(lsc.retime(COMP, ["Fade"], words, zone, 90))
        for char, entry in words:
            for frame in range(0, 91):
                expected = min(1, max(0, (frame - entry) / 30.0))
                # Follower: znak nr c widzi krzywą w czasie klatka - Delay * c
                self.assertAlmostEqual(self.value(keys, frame - zone * char), expected, places=6)

    def test_handles_move_with_keys_and_flags_stay(self):
        text = lsc.retime(COMP, ["Fade"], [(3, 10)], 1000, 50)
        self.assertIn("[-2990] = { 0, RH = { -2983.5, 0.01 } }", text)
        self.assertIn("[-2960] = { 1, LH = { -2967.7, 0.985 }, Flags = { LockedY = true } }", text)

    def test_rest_of_the_file_is_untouched(self):
        text = lsc.retime(COMP, ["Fade"], [(0, 0)], 1000, 50)
        self.assertEqual(self.keys(text, "Other"), self.keys(COMP, "Other"))
        self.assertIn('Value = "a } b"', text)
        bare = text.replace("a } b", "")
        self.assertEqual(bare.count("{"), bare.count("}"))

    def test_key_times_strictly_increase(self):
        times = [k[0] for k in self.keys(lsc.retime(COMP, ["Fade"], [(0, 0), (1, 3), (2, 5)], 1000, 14))]
        self.assertEqual(len(times), len(set(times)))

    def test_span(self):
        self.assertEqual(lsc.key_span(COMP, ["Fade"]), 30)

    def test_unknown_curve(self):
        with self.assertRaises(lsc.CaptionError):
            lsc.spline_block(COMP, "Nie ma")


class Titles(unittest.TestCase):
    def groups(self, *clips):
        return lsc.subtitle_groups(FakeTimeline(subtitle=[FakeClip(a, b, t) for a, b, t in clips]), 1)

    def test_character_positions_with_line_break(self):
        g = self.groups((0, 30, "ść żó\u2028łąka  x"))[0]
        self.assertEqual(g["text"], "ść żó\nłąka  x")
        self.assertEqual(g["words"], [(0, "ść"), (3, "żó"), (6, "łąka"), (12, "x")])

    def test_empty_and_symbol_only_captions_are_skipped(self):
        self.assertEqual(len(self.groups((0, 9, "ok"), (9, 12, "..."), (12, 15, " "))), 1)
        with self.assertRaises(lsc.CaptionError):
            self.groups((0, 9, "…"))

    def test_touching_titles_stay_touching_and_never_overlap(self):
        gs = self.groups((100, 130, "raz dwa"), (130, 150, "trzy"), (200, 230, "cztery"))
        lsc.plan_titles(gs, [0.2, 0.6, 1.2, 3.6], 100, 30.0, 4)
        self.assertEqual([(g["in"], g["out"]) for g in gs], [(102, 132), (132, 150), (204, 230)])
        self.assertEqual(gs[0]["frames"], [102, 114])

    def test_titles_do_not_stick_out_before_the_sound(self):
        # Regresja: blok napisów zaczynał się 2 klatki przed klipem audio.
        gs = self.groups((115, 130, "raz"), (130, 150, "dwa"))
        lsc.plan_titles(gs, [17 / 30.0, 1.0], 100, 30.0, 4, floor=115)
        self.assertEqual([(g["in"], g["out"]) for g in gs], [(115, 126), (126, 150)])

    def test_very_fast_captions_keep_at_least_one_frame(self):
        gs = self.groups((0, 2, "a"), (2, 4, "b"), (4, 6, "c"))
        lsc.plan_titles(gs, [0.0, 0.01, 0.02], 0, 30.0, 0)
        for a, b in zip(gs, gs[1:]):
            self.assertLess(a["in"], a["out"])
            self.assertLessEqual(a["out"], b["in"])


class Models(unittest.TestCase):
    def test_preset(self):
        self.assertEqual(lsc.dtw_preset("/x/ggml-large-v3-turbo.bin"), "large.v3.turbo")
        self.assertEqual(lsc.dtw_preset("/x/ggml-small-q5_1.bin"), "small")
        self.assertIsNone(lsc.dtw_preset("/x/ggml-silero-v5.bin"))


class Styles(unittest.TestCase):
    def test_generated_captions_are_not_offered_as_styles(self):
        class Follower:
            Name = "Follower1"
            def __init__(self, text, delay): self.values = {"Text": text, "Delay": delay}
            def GetInput(self, key): return self.values[key]

        class Comp:
            def __init__(self, f): self.f = f
            def GetToolList(self, selected, kind): return {1: self.f}

        class Title(FakeClip):
            def GetFusionCompCount(self): return 1
            def GetFusionCompByIndex(self, i): return self.media

        class T(FakeTimeline):
            def GetTrackCount(self, kind): return 1

        titles = [Title(0, 9, media=Comp(Follower("wzór", 1.7))), Title(9, 20, media=Comp(Follower("gotowy", 1000.0)))]
        self.assertEqual([s[0] for s in lsc.list_styles(T(video=titles))], ["wzór  (V1, 00:00:00:00)"])


class FreeTrack(unittest.TestCase):
    def pick(self, tracks, locked=()):
        class T:
            def GetTrackCount(self, kind): return len(tracks)
            def GetItemListInTrack(self, kind, n): return tracks[n - 1]
            def GetIsTrackLocked(self, kind, n): return n in locked
        return lsc.free_track(T())

    def test_lowest_empty_track_with_nothing_above(self):
        self.assertEqual(self.pick([["x"], []]), 2)
        self.assertEqual(self.pick([["x"], [], []]), 2)
        self.assertIsNone(self.pick([["x"], [], ["y"]]))
        self.assertIsNone(self.pick([["x"], []], locked=(2,)))


class BuildSafety(unittest.TestCase):
    """Gdy coś pójdzie źle w połowie, oś ma wrócić do stanu sprzed uruchomienia."""

    def test_failure_removes_everything_that_was_added(self):
        log = []

        class Item:
            def __init__(self): self.a, self.b = 500, 650
            def GetStart(self): return self.a
            def GetEnd(self): return self.b
            def SetEnd(self, v): self.b = v; return True
            def SetPosition(self, p):
                self.a, self.b = p["startFrame"], p["startFrame"] + self.b - self.a
                return True
            def ImportFusionComp(self, path): return False  # awaria

        class Timeline(FakeTimeline):
            count, items, playhead = 1, [], "00:00:01:00"
            def GetIsTrackLocked(self, kind, n): return n == 1
            def GetTrackCount(self, kind): return self.count
            def AddTrack(self, kind): self.count += 1; return True
            def DeleteTrack(self, kind, n): self.count -= 1; log.append("track"); return True
            def SetTrackName(self, *a): return True
            def GetCurrentTimecode(self): return self.playhead
            def SetCurrentTimecode(self, tc): self.playhead = tc; return True
            def GetEndFrame(self): return 400
            def InsertFusionTitleIntoTimeline(self, name):
                self.items = [Item()]
                return self.items[0]
            def GetItemListInTrack(self, kind, n): return self.items
            def DeleteClips(self, clips, ripple):
                log.append(("clips", len(clips), ripple))
                self.items = []
                return True

        class Style:
            def GetFusionCompByIndex(self, i): return None
            def ExportFusionComp(self, path, i):
                with open(path, "w", encoding="utf-8") as f:
                    f.write(COMP)
                return True

        originals = lsc.find_follower, lsc.follower_splines
        lsc.find_follower, lsc.follower_splines = lambda c: None, lambda f: ["Fade"]
        try:
            t = Timeline(30)
            group = {"text": "a", "words": [(0, "a")], "frames": [10], "in": 10, "out": 20}
            with self.assertRaisesRegex(lsc.CaptionError, "nie wczytał"):
                lsc.build(None, t, Style(), [group], lambda s: None)
        finally:
            lsc.find_follower, lsc.follower_splines = originals
        self.assertEqual(log, [("clips", 1, False), "track"])
        self.assertEqual((t.count, t.playhead), (1, "00:00:01:00"))


if __name__ == "__main__":
    unittest.main()
