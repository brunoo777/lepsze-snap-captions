"""Testy podziału napisów, bez DaVinci Resolve."""
import importlib.util
import os
import random
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
spec = importlib.util.spec_from_file_location("ldn", os.path.join(HERE, "..", "Lepsze Dzielenie Napisow.py"))
ldn = importlib.util.module_from_spec(spec)
spec.loader.exec_module(ldn)


def split(text, width=28, lines=2, heard=None, pauses=None):
    words = text.split()
    levels = ldn.boundaries(words, heard or [None] * len(words))
    blocks = ldn.segment(words, levels, pauses or [0.0] * len(words), width, lines)
    return [b[2].replace("\n", " ") for b in blocks]


def speech(*clips, fps=30.0, base=0, times=None, heard=None):
    """clips = (początek, koniec, tekst)."""
    groups = []
    for start, end, text in clips:
        words = [(0, w) for w in text.split() if ldn.lsc.normalize(w)]
        groups.append({"text": text, "words": words, "start": start, "end": end})
    count = sum(len(g["words"]) for g in groups)
    if times is None:
        times = [(g["start"] - base + (g["end"] - g["start"]) * k / len(g["words"])) / fps
                 for g in groups for k in range(len(g["words"]))]
    heard = heard or [w for g in groups for _, w in g["words"]]
    assert len(times) == count
    return {"groups": groups, "times": times, "fps": fps, "base": base, "heard": [(w, 0, 0) for w in heard]}


class Sense(unittest.TestCase):
    def test_block_ends_at_the_comma(self):
        self.assertEqual(split("Rano piszemy krótki plan, potem nagrywamy całe wideo."),
                         ["Rano piszemy krótki plan,", "potem nagrywamy całe wideo."])

    def test_sentences_are_never_joined(self):
        self.assertEqual(split("Tak. Nie. Może jutro."), ["Tak.", "Nie.", "Może jutro."])

    def test_tiny_clause_joins_its_neighbour(self):
        self.assertEqual(split("Wiem, że to działa."), ["Wiem, że to działa."])

    def test_long_sentence_is_cut_before_a_conjunction(self):
        self.assertEqual(split("nagrywamy dzisiaj długi materiał bo jutro nie będzie czasu", 34, 1),
                         ["nagrywamy dzisiaj długi materiał", "bo jutro nie będzie czasu"])

    def test_no_cut_after_a_clingy_word_or_before_sie(self):
        # Węziej bywa to nie do uniknięcia, bo „bezpośrednio na wynik” ma 21 znaków.
        for width in range(22, 40):
            blocks = split("ten film przekłada się bezpośrednio na wynik w kolejnym miesiącu", width, 1)
            for b in blocks[:-1]:
                self.assertNotIn(b.split()[-1], ("na", "w", "ten"), blocks)
            for b in blocks[1:]:
                self.assertNotEqual(b.split()[0], "się", blocks)

    def test_missing_comma_is_taken_from_whisper(self):
        words = "Zobacz czy jutro znajdziesz trochę czasu na montaż"
        heard = words.replace("Zobacz", "Zobacz,").split()
        levels = ldn.boundaries(words.split(), heard)
        self.assertEqual(levels[0], ldn.HINT)

    def test_abbreviations_and_ordinals_are_not_sentence_ends(self):
        for word, following in (("np.", "tutaj"), ("dr", "Nowak"), ("dr.", "Nowak"), ("3.", "miejsce")):
            self.assertEqual(ldn.strength(word, following), ldn.NOTHING, word)
        for word, following in (("koniec.", "Potem"), ("co?!", "nic"), ("„tak.”", ""), ("no...", "tak")):
            self.assertEqual(ldn.strength(word, following), ldn.SENTENCE, word)

    def test_long_pause_splits(self):
        text = "to jest pierwsza myśl druga myśl"
        self.assertEqual(split(text, pauses=[0, 0, 0, 1.2, 0, 0]), ["to jest pierwsza myśl", "druga myśl"])


class Lines(unittest.TestCase):
    def test_balanced_lines(self):
        self.assertEqual(ldn.wrap("spędzamy godzinę nad jednym filmem".split(), 20, 2),
                         "spędzamy godzinę\nnad jednym filmem")

    def test_single_line_mode(self):
        self.assertIsNone(ldn.wrap("spędzamy godzinę nad jednym filmem".split(), 20, 1))

    def test_random_text_never_loses_words_or_overflows(self):
        rng = random.Random(7)
        for _ in range(150):
            words = ["".join(rng.choice("aąbcćżw") for _ in range(rng.randint(1, 14))) + rng.choice(["", "", "", ",", "."])
                     for _ in range(rng.randint(1, 40))]
            width, lines = rng.randint(10, 40), rng.randint(1, 2)
            blocks = ldn.segment(words, ldn.boundaries(words, [None] * len(words)), [0.0] * len(words), width, lines)
            self.assertEqual(" ".join(b[2] for b in blocks).split(), words)
            for a, b, text in blocks:
                rows = text.split("\n")
                self.assertLessEqual(len(rows), lines)
                if b - a > 1:
                    self.assertLessEqual(max(map(len, rows)), width)


class Plan(unittest.TestCase):
    def test_blocks_touch_and_keep_outer_edges(self):
        s = speech((100, 130, "Rano piszemy"), (130, 160, "plan, potem"), (160, 190, "nagrywamy wideo."), base=90)
        out = ldn.plan(s, 28, 2)
        self.assertEqual([b[2] for b in out], ["Rano piszemy plan,", "potem nagrywamy wideo."])
        self.assertEqual((out[0][0], out[0][1], out[-1][1]), (100, out[1][0], 190))
        self.assertEqual(out[1][0], 145)  # początek słowa „potem”

    def test_gap_on_the_timeline_is_kept(self):
        out = ldn.plan(speech((0, 30, "to jest"), (90, 120, "nowe ujęcie")), 28, 2)
        self.assertEqual([b[:2] for b in out], [(0, 30), (90, 120)])

    def test_squeezed_times_still_give_valid_blocks(self):
        s = speech((0, 4, "Raz. Dwa. Trzy. Cztery."), times=[0.0, 5.0, 5.0, 5.0])
        out = ldn.plan(s, 28, 2)
        self.assertEqual([b[:2] for b in out], [(0, 1), (1, 2), (2, 3), (3, 4)])

    def test_standalone_dash_is_not_lost(self):
        s = speech((0, 60, "rolki – to praca"))
        self.assertEqual(ldn.display_words(s["groups"]), ["rolki –", "to", "praca"])


class Srt(unittest.TestCase):
    def test_every_frame_survives_the_milliseconds(self):
        for fps in (24000 / 1001.0, 25.0, 30000 / 1001.0, 30.0, 60.0):
            blocks = [(1000 + k, 1001 + k, "x") for k in range(400)]
            stamps = [l.split(" --> ")[0] for l in ldn.srt(blocks, fps).splitlines() if "-->" in l]
            for k, s in enumerate(stamps):
                h, m, rest = s.split(":")
                sec, ms = rest.split(",")
                t = int(h) * 3600 + int(m) * 60 + int(sec) + int(ms) / 1000.0 - 1
                self.assertEqual(int(t * fps), k)


class FakeTimeline:
    def __init__(self, name, tracks): self.name, self.tracks = name, tracks
    def GetName(self): return self.name
    def GetCurrentTimecode(self): return "00:00:00:00"
    def SetCurrentTimecode(self, tc): return True
    def DuplicateTimeline(self, name): return FakeTimeline(name, [list(t) for t in self.tracks])
    def GetTrackCount(self, kind): return len(self.tracks)
    def GetTrackName(self, kind, n): return "Napisy"
    def SetTrackName(self, kind, n, name): return True
    def GetItemListInTrack(self, kind, n): return self.tracks[n - 1]
    def DeleteTrack(self, kind, n): del self.tracks[n - 1]; return True


class FakeItem:
    """Napis, który ląduje za końcem osi, tak jak w Resolve."""
    def __init__(self, start, end, text): self.start, self.end, self.text = start, end, text
    def GetStart(self): return self.start
    def GetEnd(self): return self.end
    def GetName(self): return self.text.replace("\n", "\u2028")
    def SetEnd(self, end): self.end = end; return True
    def SetPosition(self, p):
        self.start, self.end = p["startFrame"], p["startFrame"] + self.end - self.start
        return True


class FakeProject:
    def __init__(self, timeline, blocks, works=True):
        self.timeline, self.current, self.blocks, self.works = timeline, timeline, blocks, works
        self.deleted, self.clips = [], []
    def GetMediaPool(self): return self
    def GetTimelineCount(self): return 1
    def GetTimelineByIndex(self, i): return self.timeline
    def SetCurrentTimeline(self, t): self.current = t; return True
    def ImportMedia(self, paths): return ["srt"]
    def AppendToTimeline(self, items):
        if not self.works:
            return [None]
        # celowo o klatkę za długie, jak po zaokrągleniu milisekund
        self.timeline.tracks.append([FakeItem(5000 + a, 5001 + b, t) for a, b, t in self.blocks])
        return [True]
    def DeleteTimelines(self, t): self.deleted += [x.name for x in t]; return True
    def DeleteClips(self, c): self.clips += c; return True


class Write(unittest.TestCase):
    blocks = [(100, 130, "raz\ndwa"), (130, 150, "trzy")]

    def test_replaces_captions_on_the_same_timeline(self):
        t = FakeTimeline("Film", [["stary"]])
        p = FakeProject(t, self.blocks)
        ldn.write(p, t, 1, self.blocks, 30.0, lambda s: None)
        self.assertEqual(ldn.read_blocks(t), self.blocks)
        self.assertIs(p.current, t)
        self.assertEqual(p.deleted, ["Film (kopia przed podziałem)"])
        self.assertEqual(p.clips, ["srt"])

    def test_failure_opens_the_untouched_backup(self):
        t = FakeTimeline("Film", [["stary"]])
        p = FakeProject(t, self.blocks, works=False)
        with self.assertRaisesRegex(ldn.lsc.CaptionError, "kopia przed podziałem"):
            ldn.write(p, t, 1, self.blocks, 30.0, lambda s: None)
        self.assertEqual(p.current.tracks, [["stary"]])
        self.assertEqual(p.deleted, [])

    def test_second_caption_track_is_never_deleted(self):
        t = FakeTimeline("Film", [["pl"], ["en"]])
        p = FakeProject(t, self.blocks)
        with self.assertRaisesRegex(ldn.lsc.CaptionError, "ścieżce 2"):
            ldn.write(p, t, 1, self.blocks, 30.0, lambda s: None)
        self.assertEqual(t.tracks, [["pl"], ["en"]])


if __name__ == "__main__":
    unittest.main()
