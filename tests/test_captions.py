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

    def test_word_already_moving_when_the_title_starts(self):
        keys = self.keys(lsc.retime(COMP, ["Fade"], [(0, -5), (4, 10)], 1000, 50))
        for frame in range(51):
            self.assertAlmostEqual(self.value(keys, frame), min(1, (frame + 5) / 30.0), places=6)

    def test_when_a_word_becomes_visible(self):
        def curve(name, end, handles=("", "")):
            return '%s = BezierSpline {\nKeyFrames = {\n[0] = { 0%s },\n[%d] = { 1%s }\n}\n}\n' % (
                name, handles[0], end, handles[1])
        fast = curve("FollowerOpacity", 30, (", RH = { 10, 0 }", ", LH = { -9.2, 0.97 }"))
        self.assertEqual(lsc.frames_until_visible(fast, ["FollowerOpacity"]), 5)
        self.assertEqual(lsc.frames_until_visible(curve("Move", 6), ["Move"]), 3)
        self.assertEqual(lsc.frames_until_visible(curve("Slow", 90), ["Slow"]), lsc.MAX_HOLD)
        both = fast + curve("Move", 90)
        self.assertEqual(lsc.frames_until_visible(both, ["Move", "FollowerOpacity"]), 5)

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

    def test_old_caption_stays_until_the_new_word_is_visible(self):
        # Regresja: po każdej zamianie napisów ekran był pusty przez kilka klatek.
        gs = self.groups((100, 130, "raz dwa"), (130, 170, "trzy cztery"))
        lsc.plan_titles(gs, [0.0, 0.5, 1.0, 1.5], 100, 30.0, 0, hold=5)
        self.assertEqual([(g["in"], g["out"]) for g in gs], [(100, 135), (135, 170)])
        self.assertEqual(gs[1]["frames"], [130, 145])  # słowa nadal wchodzą w swoim czasie

    def test_gaps_are_filled_up_to_the_limit(self):
        def plan(max_fill):
            gs = self.groups((0, 30, "raz"), (80, 100, "dwa"), (300, 330, "trzy"))
            lsc.plan_titles(gs, [0.0, 80 / 30.0, 10.0], 0, 30.0, 0, hold=5, max_fill=max_fill)
            return [(g["in"], g["out"]) for g in gs]
        self.assertEqual(plan(0), [(0, 30), (80, 100), (300, 330)])
        self.assertEqual(plan(49), [(0, 30), (80, 100), (300, 330)])
        self.assertEqual(plan(50), [(0, 85), (85, 100), (300, 330)])

    def test_silence_at_the_start_of_a_touching_caption(self):
        # Napisy się stykają, ale pierwsze słowo pada dopiero po chwili ciszy.
        gs = self.groups((0, 30, "raz"), (30, 90, "dwa"))
        lsc.plan_titles(gs, [0.0, 2.0], 0, 30.0, 0, hold=5)
        self.assertEqual([(g["in"], g["out"]) for g in gs], [(0, 65), (65, 90)])

    def test_waiting_never_eats_a_short_caption(self):
        gs = self.groups((0, 10, "a"), (10, 14, "b"), (14, 30, "c"))
        lsc.plan_titles(gs, [0.0, 10 / 30.0, 14 / 30.0], 0, 30.0, 0, hold=8)
        self.assertEqual([(g["in"], g["out"]) for g in gs], [(0, 12), (12, 22), (22, 30)])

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


class TextOptions(unittest.TestCase):
    def test_punctuation(self):
        text = "„Biało-czerwony” dom, 3,5 metra…\nTak? No – jasne!"
        self.assertEqual(lsc.restyle_text(text, punctuation="none"), text)
        self.assertEqual(lsc.restyle_text(text, punctuation="basic"),
                         "„Biało-czerwony” dom 3,5 metra\nTak? No – jasne!")
        self.assertEqual(lsc.restyle_text(text, punctuation="all"),
                         "Biało-czerwony dom 3,5 metra\nTak No jasne")
        self.assertEqual(lsc.restyle_text("-5 stopni.", punctuation="all"), "-5 stopni")

    def test_case(self):
        self.assertEqual(lsc.restyle_text("Żółć, „łąka”", "upper"), "ŻÓŁĆ, „ŁĄKA”")
        self.assertEqual(lsc.restyle_text("ŻÓŁĆ Łąka", "lower"), "żółć łąka")
        self.assertEqual(lsc.restyle_text("żółć „łąka” iPhone", "title"), "Żółć „Łąka” IPhone")

    def test_word_positions_follow_the_new_text(self):
        # Pozycja znaku steruje animacją, więc musi pasować do tekstu po zmianach.
        g = {"text": "„Raz”, – dwa.\nTrzy", "words": lsc.split_words("„Raz”, – dwa.\nTrzy")}
        for case in [v for _, v in lsc.CASES]:
            for punctuation in [v for _, v in lsc.PUNCTUATION]:
                h = dict(g)
                lsc.restyle([h], case, punctuation)
                self.assertEqual(len(h["words"]), 3)
                for start, word in h["words"]:
                    self.assertEqual(h["text"][start:start + len(word)], word)


class Presets(unittest.TestCase):
    def test_round_trip(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "nowy folder", "presety.json")
            mine = dict(lsc.DEFAULTS, case="upper", max_fill=10, fill_gaps=False)
            lsc.save_presets({"Rolki ąę": mine}, path)
            self.assertEqual(lsc.load_presets(path), {"Rolki ąę": mine})

    def test_missing_or_broken_file_does_not_crash(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "presety.json")
            self.assertEqual(lsc.load_presets(path), {})
            for text in ("{", "[]", '{"a": 5}'):
                with open(path, "w") as f:
                    f.write(text)
                self.assertEqual(lsc.load_presets(path), {})

    def test_wrong_values_become_defaults(self):
        bad = {"case": "x", "lead": -1, "max_fill": "10", "fill_gaps": 1, "language": [], "obcy": 1}
        self.assertEqual(lsc.clean_options(bad), lsc.DEFAULTS)


class Look(unittest.TestCase):
    """Przenoszenie kompozycji: wygląd z jednego napisu, tekst i czas słów z drugiego."""
    TEXT = """Composition {
	RenderRange = { 0, %(end)d },
	GlobalRange = { 0, %(end)d },
	Tools = {
		Fade = BezierSpline {
			KeyFrames = {
				[0] = { %(key)d }
			}
		},
		Glow1Gain = BezierSpline {
			KeyFrames = {
				[0] = { %(glow)d }
			}
		},
		Follower1 = StyledTextFollower {
			Inputs = {
				Delay = Input { Value = %(delay)d, },
				Text = Input { Value = "%(text)s", },
				Softness1 = Input { Value = %(glow)d, }
			},
		},
		Template = TextPlus {
			Inputs = { Font = Input { Value = "%(font)s", }, },
		}%(extra)s
	},
}"""
    GLOW = """,
		SoftGlow1 = SoftGlow {
			Inputs = { Text = Input { Value = "nie ruszaj", }, },
		}"""

    def setUp(self):
        self.look = self.TEXT % dict(end=30, key=1, glow=7, delay=1000, text="raz", font="Lato", extra=self.GLOW)
        self.own = self.TEXT % dict(end=50, key=2, glow=0, delay=1500, text="A } dwa", font="Arial", extra="")

    def test_dress(self):
        expected = self.TEXT % dict(end=50, key=2, glow=7, delay=1500, text="A } dwa", font="Lato", extra=self.GLOW)
        self.assertEqual(lsc.dress(self.look, self.own, "Follower1", ["Fade"]), expected)

    def test_different_animation_is_refused(self):
        with self.assertRaisesRegex(lsc.CaptionError, "inną animację"):
            lsc.dress(self.look, self.own.replace("Fade", "Move"), "Follower1", ["Fade"])

    def run_copy(self, playhead, locked=False, own=None):
        texts = {"a": self.look, "b": own or self.own, "c": self.own}

        class Item:
            Name = "Follower1"
            def __init__(self, id, start, end, ours=True):
                self.id, self.a, self.b, self.ours, self.comps, self.got = id, start, end, ours, ["stara"], None
            def GetUniqueId(self): return self.id
            def GetStart(self): return self.a
            def GetEnd(self): return self.b
            def GetFusionCompByIndex(self, i): return self
            def GetFusionCompNameList(self): return list(self.comps)
            def GetFusionCompCount(self): return len(self.comps)
            def DeleteFusionCompByName(self, name): self.comps.remove(name)
            def ExportFusionComp(self, path, i):
                with open(path, "w", encoding="utf-8") as f:
                    f.write(texts[self.id])
                return True
            def ImportFusionComp(self, path):
                with open(path, encoding="utf-8") as f:
                    self.got = f.read()
                self.comps.append("nowa")
                return True

        items = [Item("a", 0, 30), Item("b", 30, 60), Item("c", 60, 90), Item("wzor", 90, 120, ours=False)]
        self.items = items

        class Timeline(FakeTimeline):
            def GetTrackCount(self, kind): return 1
            def GetItemListInTrack(self, kind, n): return items
            def GetIsTrackLocked(self, kind, n): return locked
            def GetCurrentTimecode(self): return playhead
            def SetCurrentTimecode(self, tc): return True

        packed = []
        saved = lsc.generated, lsc.find_follower, lsc.follower_splines, lsc.make_editable
        lsc.generated, lsc.find_follower = lambda i: i.ours, lambda c: c
        lsc.follower_splines = lambda f: ["Fade"]
        lsc.make_editable = lambda p, t, n, titles, log: packed.extend(i.id for i in titles) or True
        try:
            lsc.copy_look(None, Timeline(30), lambda m: None)
        finally:
            lsc.generated, lsc.find_follower, lsc.follower_splines, lsc.make_editable = saved
        return packed

    def test_look_goes_to_other_captions_only(self):
        self.assertEqual(self.run_copy("00:00:00:29"), ["a", "b", "c"])
        a, b, c, other = self.items
        self.assertEqual((a.got, other.got), (None, None))
        self.assertIn("SoftGlow1", b.got)
        self.assertIn("A } dwa", b.got)
        self.assertEqual(b.comps, ["nowa"])

    def test_layout_of_a_pair_stays_with_its_caption(self):
        out = """,
		MediaOut1 = Saver {
			Inputs = {
				Input = Input {
					SourceOp = "Template",
					Source = "Output",
				}
			},
		}"""
        self.look = lsc.add_move(self.look.replace(self.GLOW, self.GLOW + out), 0.05, 20, 8)
        plain = self.TEXT % dict(end=50, key=2, glow=0, delay=1500, text="b", font="Arial", extra=out)
        self.own = plain
        self.run_copy("00:00:00:29", own=lsc.add_move(plain, -0.05, -2, 8))
        self.assertEqual(lsc.read_move(self.items[1].got), (-0.05, -2, 8))
        self.assertIsNone(lsc.read_move(self.items[2].got))

    def test_problem_with_one_caption_changes_nothing(self):
        with self.assertRaises(lsc.CaptionError):
            self.run_copy("00:00:00:29", own=self.own.replace("Fade", "Move"))
        self.assertEqual([i.got for i in self.items], [None] * 4)

    def test_playhead_must_be_on_a_generated_caption(self):
        with self.assertRaisesRegex(lsc.CaptionError, "głowicę"):
            self.run_copy("00:00:03:05")

    def test_locked_track_is_refused(self):
        with self.assertRaisesRegex(lsc.CaptionError, "zablokowana"):
            self.run_copy("00:00:00:05", locked=True)


class Selection(unittest.TestCase):
    def test_only_selected_text_titles_are_taken(self):
        class Item:
            def __init__(self, kind, track, tools): self.kind, self.track, self.tools = kind, track, tools
            def GetTrackTypeAndIndex(self): return [self.kind, self.track]
            def GetFusionCompCount(self): return self.tools is not None
            def GetFusionCompByIndex(self, i): return self
            def GetToolList(self, selected, kind): return self.tools
        title = Item("video", 3, {1: "Text+"})
        t = FakeTimeline(30)
        t.GetSelectedClips = lambda: [Item("audio", 1, None), Item("video", 1, None), Item("video", 1, {}), title]
        self.assertEqual(lsc.selected_titles(t), [{"item": title, "track": 3}])
        t.GetSelectedClips = lambda: None
        self.assertEqual(lsc.selected_titles(t), [])


class Important(unittest.TestCase):
    """Ważne zdania: dwa napisy razem na ekranie, górny odjeżdża w górę, dolny w dół."""
    COMP = """Composition {
	Tools = {
		Template = TextPlus {
			Inputs = {
				Size = Input { Value = 0.1, },
				StyledText = Input {
					SourceOp = "Follower1",
					Source = "StyledText",
				},
			},
		},%s
		Glow = ofx.com.firma.Glow {
			Inputs = {
				Source = Input {
					SourceOp = "%s",
					Source = "Output",
				},
			},
		},
		MediaOut1 = Saver {
			Inputs = {
				Index = Input { Value = "0", },
				Input = Input {
					SourceOp = "Glow",
					Source = "Output",
				}
			},
		}
	},
}"""
    BY_HAND = """
		Transform1 = Transform {
			Inputs = {
				Center = Input {
					SourceOp = "Path2",
					Source = "Position",
				},
				Input = Input {
					SourceOp = "Template",
					Source = "Output",
				}
			},
		},
		Path2 = PolyPath {
			Inputs = {
				Displacement = Input {
					SourceOp = "Path2Displacement",
					Source = "Value",
				},
			},
		},
		Path2Displacement = BezierSpline {
			KeyFrames = {
				[25] = { 0 }
			}
		},"""

    def pairs(self, mode, *texts):
        return lsc.important_pairs([{"text": t} for t in texts], mode)

    def test_which_sentences_are_important(self):
        texts = ["Cały czas montujesz", "swoje rolki,", "a ostatecznie", "i tak wygląda", "to amatorsko.",
                 "Sam zobacz.", "Chcesz np.", "taką ofertę?"]
        self.assertEqual(self.pairs("none", *texts), [])
        self.assertEqual(self.pairs("first", *texts), [(0, 1)])
        self.assertEqual(self.pairs("auto", *texts), [(0, 1), (3, 4), (6, 7)])

    def test_pairs_never_share_a_caption_or_join_two_clauses(self):
        self.assertEqual(self.pairs("auto", "Raz dwa", "trzy", "cztery."), [(0, 1)])
        self.assertEqual(self.pairs("auto", "Skoro tak,", "to dobrze."), [])
        self.assertEqual(self.pairs("auto", "Długi\nnapis", "i koniec."), [])
        self.assertEqual(self.pairs("auto", "Sam."), [])

    def group(self, text, start=0, end=60):
        return {"text": text, "words": lsc.split_words(text), "start": start, "end": end}

    def test_long_opening_is_split_into_two_lines(self):
        for text in ("Cały czas\nmontujesz rolki,", "Cały czas montujesz rolki,"):
            gs = [self.group(text), self.group("dalej.", 60, 90)]
            lsc.split_important(gs, "first")
            self.assertEqual([g["text"] for g in gs], ["Cały czas", "montujesz rolki,", "dalej."])
            self.assertEqual((gs[0]["start"], gs[0]["end"], gs[1]["end"]), (0, gs[1]["start"], 60))
            self.assertEqual(lsc.important_pairs(gs, "first"), [(0, 1)])
            self.assertEqual(gs[1]["words"], [(0, "montujesz"), (10, "rolki,")])

    def test_nothing_is_split_when_turned_off(self):
        gs = [self.group("Cały czas\nmontujesz rolki.")]
        lsc.split_important(gs, "none")
        self.assertEqual(len(gs), 1)

    def test_move_can_be_added_read_and_removed(self):
        plain = self.COMP % ("", "Template")
        moved = lsc.add_move(plain, 0.04, 25, 8)
        shift, start, length = lsc.read_move(moved)
        self.assertAlmostEqual(shift, 0.04)
        self.assertEqual((start, length), (25, 8))
        # Regresja: Resolve zmienia nazwy krzywych, a ruch i tak trzeba rozpoznać.
        renamed = moved.replace(lsc.MOVE_CURVE, "Krzywa7").replace(lsc.MOVE_PATH, "Sciezka7")
        self.assertEqual(lsc.read_move(renamed), lsc.read_move(moved))
        self.assertEqual("".join(lsc.remove_moves(renamed, ours_only=True).split()), "".join(plain.split()))
        found = lsc.entries(moved[slice(*lsc.tools_block(moved))], r"[\w.]+")
        self.assertEqual(len(found), 6)
        back = lsc.remove_moves(moved, ours_only=True)
        self.assertEqual("".join(back.split()), "".join(plain.split()))
        self.assertIsNone(lsc.read_move(plain))

    def test_move_made_by_hand_is_replaced_only_on_demand(self):
        hand = self.COMP % (self.BY_HAND, "Transform1")
        self.assertEqual(lsc.remove_moves(hand, ours_only=True), hand)
        self.assertEqual("".join(lsc.remove_moves(hand).split()), "".join((self.COMP % ("", "Template")).split()))

    def flat(self, text): return "".join(text.split())

    def test_stop_motion_can_be_added_read_and_removed(self):
        plain = self.COMP % ("", "Template")
        stop = lsc.add_stop_motion(plain, 3, 0.002, 0.9)
        self.assertEqual(lsc.read_stop_motion(stop), (3, 0.002, 0.9))
        self.assertEqual(self.flat(lsc.remove_stop_motion(stop)), self.flat(plain))
        self.assertEqual(lsc.remove_stop_motion(plain), plain)
        self.assertEqual(self.flat(lsc.add_stop_motion(stop, 4, 0.1, 2)), self.flat(lsc.add_stop_motion(plain, 4, 0.1, 2)))

    def test_stop_motion_stays_last_so_it_covers_the_move(self):
        text = lsc.add_move(lsc.add_stop_motion(self.COMP % ("", "Template"), 3, 0.002, 0.9), 0.04, 25, 8)
        tools = text[slice(*lsc.tools_block(text))]
        found = lsc.entries(tools, r"[\w.]+")
        chain, name = [], "MediaOut1"
        while name in (lsc.JITTER, lsc.HOLD, lsc.MOVE, "MediaOut1"):
            name = lsc.tool_source(tools[slice(*found[name])], "Input")
            chain.append(name)
        self.assertEqual(chain, [lsc.JITTER, lsc.HOLD, lsc.MOVE, "Glow"])
        # Usuwanie ruchu nie rusza stop motion, także przy ruchach zrobionych ręcznie.
        self.assertEqual(lsc.read_stop_motion(lsc.remove_moves(text)), (3, 0.002, 0.9))
        self.assertIsNone(lsc.read_move(lsc.remove_moves(text)))

    def test_stop_motion_step_follows_the_frame_rate(self):
        steps = [[lsc.stop_motion_settings(m, fps)[0] for m in ("soft", "classic", "strong")] for fps in (24, 30, 60)]
        self.assertEqual(steps, [[2, 2, 3], [2, 3, 4], [4, 6, 8]])

    def test_line_height_follows_the_font_and_the_frame(self):
        plain = self.COMP % ("", "Template")
        self.assertAlmostEqual(lsc.line_height(plain, 3840, 2160), 0.058 * 16 / 9)
        self.assertAlmostEqual(lsc.line_height(plain, 1080, 1920), 0.058 * 9 / 16)

    def run_arrange(self, captions, mode="auto"):
        test = self

        class Item:
            def __init__(self, start, end, text): self.a, self.b, self.text, self.comp = start, end, text, test.COMP % ("", "Template")
            def GetStart(self): return self.a
            def GetEnd(self): return self.b
            def SetEnd(self, v): self.b = v; return True
            def SetPosition(self, p):
                for items in tracks.values():
                    if self in items:
                        items.remove(self)
                tracks[p["trackIndex"]].append(self)
                return True
            def GetFusionCompNameList(self): return ["a"]
            def GetFusionCompCount(self): return 1
            def ExportFusionComp(self, path, i):
                with open(path, "w", encoding="utf-8") as f:
                    f.write(self.comp)
                return True
            def ImportFusionComp(self, path):
                with open(path, encoding="utf-8") as f:
                    self.comp = f.read()
                return True

        tracks = {1: [], 2: []}

        class Timeline(FakeTimeline):
            def GetTrackCount(self, kind): return len(tracks)
            def GetItemListInTrack(self, kind, n): return list(tracks[n])
            def GetIsTrackLocked(self, kind, n): return False
            def SetTrackName(self, *a): return True
            def AddTrack(self, kind): tracks[len(tracks) + 1] = []; return True

        made = []
        for track, start, end, text in captions:
            item = Item(start, end, text)
            tracks[track].append(item)
            made.append({"item": item, "track": track, "text": text})
        t = Timeline(30)
        t.settings.update(timelineResolutionWidth="3840", timelineResolutionHeight="2160")
        lsc.arrange(t, made, mode, lambda m: None)
        return made, tracks

    def test_pair_stands_together_and_moves_apart(self):
        made, tracks = self.run_arrange([(2, 0, 30, "Cały czas"), (2, 30, 50, "montujesz,"), (2, 50, 70, "dalej")])
        a, b, c = [m["item"] for m in made]
        self.assertEqual([(i.a, i.b) for i in (a, b, c)], [(0, 50), (30, 50), (50, 70)])
        self.assertEqual((tracks[2], tracks[3]), ([a, c], [b]))
        up, down = lsc.read_move(a.comp), lsc.read_move(b.comp)
        self.assertAlmostEqual(up[0], 0.029 * 16 / 9)
        self.assertAlmostEqual(down[0], -0.029 * 16 / 9)
        # Oba ruszają w tej samej chwili na osi.
        self.assertEqual((a.a + up[1], up[2]), (b.a + down[1], down[2]))
        self.assertIsNone(lsc.read_move(c.comp))

    def test_pair_already_on_two_tracks_stays_there(self):
        made, tracks = self.run_arrange([(1, 0, 50, "Cały czas"), (2, 30, 50, "montujesz,"), (1, 50, 70, "dalej")])
        self.assertEqual(len(tracks), 2)
        self.assertAlmostEqual(lsc.read_move(made[0]["item"].comp)[0], 0.029 * 16 / 9)

    def test_captions_far_apart_are_left_alone(self):
        made, _ = self.run_arrange([(2, 0, 30, "Cały czas"), (2, 90, 120, "montujesz,")])
        self.assertEqual([lsc.read_move(m["item"].comp) for m in made], [None, None])


class Widget:
    """Atrapa kontrolki: listy zachowują się jak w Resolve, reszta to zwykłe pola."""
    def __init__(self, attrs):
        self.labels, self.CurrentIndex, self.typed = [], -1, None
        self.__dict__.update(attrs)

    def AddItem(self, label):
        self.labels.append(label)
        self.CurrentIndex = max(self.CurrentIndex, 0)

    def Clear(self):
        self.labels, self.CurrentIndex, self.typed = [], -1, None

    @property
    def CurrentText(self):
        return self.typed or (self.labels[self.CurrentIndex] if self.CurrentIndex >= 0 else "")


class Events:
    def __getattr__(self, name):
        self.__dict__[name] = Events()
        return self.__dict__[name]

    def __getitem__(self, name):
        return getattr(self, name)


class Loop(unittest.TestCase):
    class Resolve:
        """Zachowuje się jak pętla w Resolve: zdarzenie z nieznanego okna to KeyError."""
        def __init__(self, events): self.events, self.seen, self.on_event = list(events), [], None
        def GetEvent(self, wait):
            if not self.events and wait:
                raise AssertionError("pętla czeka bez końca")
            return self.events.pop(0) if self.events else None
        def Dispatch(self, event):
            self.seen.append({"moje": event}[event["window"]]["what"])
            self.on_event(event)

    def test_events_of_other_windows_do_not_close_ours(self):
        # Regresja: KeyError 'On' w RunLoop zamykał okno zaraz po otwarciu.
        r = self.Resolve([{"window": "LSC", "what": "Close"}, {"what": "Default"}, {"window": "moje", "what": "Clicked"},
                          None, {"window": "moje", "what": "Close"}])
        loop = lsc.EventLoop(r, r, "moje")
        r.on_event = lambda ev: loop.stop() if ev["what"] == "Close" else None
        loop.run()
        self.assertEqual(r.seen, ["Clicked", "Close"])

    def test_flush_handles_waiting_events_and_returns(self):
        r = self.Resolve([{"window": "obce", "what": "a"}, {"window": "moje", "what": "b"}])
        r.on_event = lambda ev: None
        lsc.EventLoop(r, r, "moje").flush()
        self.assertEqual((r.seen, r.events), (["b"], []))


class Window(unittest.TestCase):
    def open(self, timeline, actions, styles=(("wzór", "tytuł"),)):
        items, on, calls, window = {}, Events(), [], []

        class UI:
            def GetEvent(self, wait):
                if wait:  # jedyne zdarzenie: użytkownik klika, a potem zamyka okno
                    actions(items, on, calls)
                    return {"window": window[0], "who": window[0], "what": "Close"}

            def __getattr__(self, kind):
                def make(attrs, children=()):
                    w = Widget(attrs if isinstance(attrs, dict) else {})
                    if "ID" in w.__dict__:
                        items[w.ID] = w
                    return w
                return make

        class Win:
            On = on
            def GetItems(self): return items
            def Update(self): pass
            Repaint = Show = Hide = Update

        class Disp:
            def AddWindow(self, attrs, children):
                window.append(attrs["ID"])
                return Win()
            def Dispatch(self, event): on[event["who"]].Close(event)

        class Any:
            def __init__(self, **k): self.__dict__.update(k)

        project = Any(GetCurrentTimeline=lambda: timeline[0])
        resolve = Any(GetCurrentPage=lambda: "edit", GetProjectManager=lambda: Any(GetCurrentProject=lambda: project))
        saved = lsc.PRESETS, lsc.list_styles, lsc.generate, lsc.load_presets, lsc.save_presets
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "p.json")
            lsc.list_styles = lambda t: list(styles)
            lsc.generate = lambda *a: calls.append(a)
            lsc.load_presets = lambda: saved[3](path)
            lsc.save_presets = lambda p: saved[4](p, path)
            try:
                lsc.show_window(resolve, Any(UIManager=UI()), Any(UIDispatcher=lambda ui: Disp()))
            finally:
                _, lsc.list_styles, lsc.generate, lsc.load_presets, lsc.save_presets = saved
        return calls

    def timeline(self, name="Oś", subtitles=1):
        class T:
            def GetName(self): return name
            def GetCurrentTimecode(self): return "01:00:00:00"
            def GetTrackCount(self, kind): return subtitles if kind == "subtitle" else 2
            def GetTrackName(self, kind, n): return "%s %d" % (kind, n)
        return T()

    def test_generate_gets_the_chosen_options(self):
        t = self.timeline()

        def use(items, on, calls):
            self.assertTrue(items["Go"].Enabled)
            items["Audio"].CurrentIndex = 1
            items["Case"].CurrentIndex = 1
            items["Punctuation"].CurrentIndex = 2
            items["Fill"].Checked = False
            on.Fill.Clicked(None)
            self.assertFalse(items["MaxFill"].Enabled)
            on.Go.Clicked(None)
        calls = self.open([t], use)
        self.assertEqual(calls[0][1:5], (t, "tytuł", 1, 2))
        self.assertEqual(calls[0][5], dict(lsc.DEFAULTS, case="upper", punctuation="all", fill_gaps=False))
        self.assertEqual(len(calls), 1)

    def test_work_started_on_the_fusion_page_moves_to_edit(self):
        # Regresja: na stronie Fusion GetCurrentTimecode zwraca None.
        class Resolve:
            page = "fusion"
            def GetCurrentPage(self): return self.page
            def OpenPage(self, page): self.page = page

        class Timeline:
            asked = 0
            def GetCurrentTimecode(self):
                self.asked += 1
                return "01:00:00:00" if resolve.page == "edit" and self.asked > 2 else None
        resolve = Resolve()
        lsc.open_edit_page(resolve, Timeline())
        self.assertEqual(resolve.page, "edit")
        resolve.OpenPage = lambda page: None
        resolve.page = "fusion"
        with self.assertRaisesRegex(lsc.CaptionError, "stronę Edit"):
            lsc.open_edit_page(resolve, Timeline(), wait=0)

    def test_look_button_uses_the_current_timeline(self):
        current, used = [self.timeline("A")], []
        original, lsc.copy_look = lsc.copy_look, lambda p, t, log: used.append(t.GetName())

        def use(items, on, calls):
            current[0] = self.timeline("B")
            on.Look.Clicked(None)
            current[0] = None
            on.Look.Clicked(None)
            self.assertIn("otwórz timeline", items["Status"].Text)
            self.assertTrue(items["Look"].Enabled)
        try:
            self.open(current, use)
        finally:
            lsc.copy_look = original
        self.assertEqual(used, ["B"])

    def test_important_sentences_are_optional(self):
        used = []
        original, lsc.arrange_existing = lsc.arrange_existing, lambda p, t, n, mode, log: used.append((n, mode))

        def use(items, on, calls):
            self.assertEqual(items["Important"].CurrentText, "Bez wyróżniania")
            items["Important"].CurrentIndex = 2
            on.Arrange.Clicked(None)
        try:
            self.open([self.timeline()], use)
        finally:
            lsc.arrange_existing = original
        self.assertEqual(used, [(1, "auto")])
        used = []
        original, lsc.stop_motion_existing = lsc.stop_motion_existing, lambda p, t, mode, log: used.append(mode)

        def stop(items, on, calls):
            on.StopNow.Clicked(None)
            items["Stop"].CurrentIndex = 3
            on.StopNow.Clicked(None)
        try:
            self.open([self.timeline()], stop)
        finally:
            lsc.stop_motion_existing = original
        self.assertEqual(used, ["none", "strong"])
        with self.assertRaisesRegex(lsc.CaptionError, "Wybierz"):
            lsc.arrange_existing(None, None, 1, "none")

    def test_presets_can_be_saved_picked_and_deleted(self):
        def use(items, on, calls):
            on.Save.Clicked(None)  # bez nazwy nic się nie zapisuje
            self.assertEqual(items["Preset"].labels, ["Domyślny"])
            items["MaxFill"].Value = 10
            items["Preset"].typed = " Rolki "
            on.Save.Clicked(None)
            self.assertEqual(items["Preset"].labels, ["Domyślny", "Rolki"])
            items["Preset"].CurrentIndex = 0
            on.Preset.CurrentIndexChanged(None)
            self.assertEqual(items["MaxFill"].Value, 60)
            items["Preset"].CurrentIndex = 1
            on.Preset.CurrentIndexChanged(None)
            self.assertEqual(items["MaxFill"].Value, 10)
            on.Delete.Clicked(None)
            self.assertEqual(items["Preset"].labels, ["Domyślny"])
            on.Delete.Clicked(None)  # domyślnego nie da się usunąć
            self.assertEqual(items["Preset"].labels, ["Domyślny"])
        self.open([self.timeline()], use)

    def test_refresh_follows_the_current_timeline(self):
        current = [None]

        def use(items, on, calls):
            self.assertFalse(items["Go"].Enabled)
            current[0] = self.timeline(subtitles=0)
            on.RefreshSubs.Clicked(None)
            self.assertFalse(items["Go"].Enabled)
            current[0] = self.timeline("Nowa", subtitles=2)
            on.RefreshStyle.Clicked(None)
            self.assertTrue(items["Go"].Enabled)
            self.assertEqual(items["Status"].Text, "Oś: Nowa")
            items["Subs"].CurrentIndex = 1
            on.RefreshSubs.Clicked(None)
            self.assertEqual(items["Subs"].CurrentIndex, 1)
        self.open(current, use)


class Editable(unittest.TestCase):
    """Tytuły po ImportFusionComp trzeba odtworzyć, inaczej Inspector jest pusty."""

    def run_it(self, ours="abc", packs=True, unpacks=True, moves=False):
        log = []

        class Clip(FakeClip):
            def GetUniqueId(self): return self.GetName()

        clips = [Clip(0, 30, "a"), Clip(40, 60, "b"), Clip(60, 90, "c")]
        t = FakeTimeline(30, video=list(clips))

        class Pack(Clip):
            def __init__(self, items): self.items = items
            def GetMediaPoolItem(self): return "pula"
            def DecomposeInPlace(self):
                if unpacks:
                    t.tracks["video"] = sorted([i for i in t.tracks["video"] if i is not self]
                                               + ([] if moves else self.items), key=lambda i: i.GetStart())
                return unpacks

        def pack(items, info):
            log.append("".join(i.GetName() for i in items))
            if not packs:
                return None
            made = Pack(items)
            t.tracks["video"] = [i for i in t.tracks["video"] if i not in items]
            return made

        class Project:
            def GetMediaPool(self): return self
            def DeleteClips(self, clips): log.append(clips)
        t.CreateCompoundClip = pack
        titles = [c for c in clips if c.GetName() in ours]
        return lsc.make_editable(Project(), t, 2, titles, lambda m: None), log

    def test_titles_are_recreated_and_the_pool_is_clean(self):
        self.assertEqual(self.run_it(), (True, ["abc", ["pula"]]))

    def test_clip_in_the_middle_splits_the_pack(self):
        # Regresja: pakowanie ponad obcym klipem przenosiło napisy na nową ścieżkę.
        self.assertEqual(self.run_it(ours="ac"), (True, ["a", ["pula"], "c", ["pula"]]))

    def test_refused_packing_leaves_the_titles(self):
        self.assertEqual(self.run_it(packs=False), (False, ["abc"]))

    def test_problems_are_reported(self):
        with self.assertRaisesRegex(lsc.CaptionError, "Decompose in Place"):
            self.run_it(unpacks=False)
        with self.assertRaisesRegex(lsc.CaptionError, "inne miejsce"):
            self.run_it(moves=True)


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

        t = Timeline(30)
        group = {"text": "a", "words": [(0, "a")], "frames": [10], "in": 10, "out": 20}
        with self.assertRaisesRegex(lsc.CaptionError, "nie wczytał"):
            lsc.build(t, COMP, ["Fade"], [group], lambda s: None)
        self.assertEqual(log, [("clips", 1, False), "track"])
        self.assertEqual((t.count, t.playhead), (1, "00:00:01:00"))


if __name__ == "__main__":
    unittest.main()
