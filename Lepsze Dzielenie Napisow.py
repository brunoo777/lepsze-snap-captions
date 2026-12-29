# -*- coding: utf-8 -*-
"""Lepsze Dzielenie Napisów

Dzieli napisy na bloczki według sensu zdania: bloczek kończy się na kropce albo
przecinku, a za długie zdania są cięte przed spójnikiem, nigdy po „i”, „w”, „że”.

Nowe bloczki zastępują stare na tej samej osi. Na czas pracy skrypt robi kopię
zapasową osi i usuwa ją, gdy wszystko się uda.

Czasy słów liczy silnik z pliku „Lepsze Snap Captions.py”, który musi leżeć obok.
"""
import importlib.util
import os
import shutil
import tempfile
import time

NAME = "Lepsze Dzielenie Napisów"
ENGINE = "Lepsze Snap Captions.py"

# Słowa, które ciągną następne: bloczek ani linijka nie powinny się na nich kończyć.
CLINGY = set("""a i o u w z we ze na do od po za bo że by co czy ale lub albo oraz ani ni nie się
dla bez pod nad przed przy przez między jak gdy gdyż jeśli jeżeli kiedy który która które których
którym którą aby żeby więc to ten ta te tę tą mój moja moje swój swoja swoje swoim twój twoja
the an and or but of to in on at for with that if is are my your""".split())
# Słowa, przed którymi najłatwiej zrobić przerwę w długim zdaniu.
OPENERS = set("""a i oraz ale lecz bo że żeby aby gdy gdyż jeśli jeżeli kiedy który która które których
którym którą więc czy albo lub czyli jak ponieważ and or but because that which who when if so""".split())
# Słowa, które trzymają się poprzedniego: przed nimi nie dzielimy.
TRAILING = set("się mi ci go mu jej im".split())
ABBREVIATIONS = set("np m.in tzn tj itp itd dr mgr prof inż ul nr ok godz min tys mln zł".split())

SENTENCE, CLAUSE, HINT, NOTHING = 3, 2, 1, 0
LONG_PAUSE = 0.5


def load_engine():
    folders = [os.path.expanduser("~/Library/Application Support/Blackmagic Design/DaVinci Resolve/Fusion/Scripts/Utility")]
    if "__file__" in globals():
        folders.insert(0, os.path.dirname(os.path.abspath(__file__)))
    for folder in folders:
        path = os.path.join(folder, ENGINE)
        if os.path.exists(path):
            spec = importlib.util.spec_from_file_location("lepsze_snap_captions", path)
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
            return module
    raise RuntimeError("Obok tego skryptu musi leżeć plik „%s”." % ENGINE)


lsc = load_engine()


# ------------------------------------------------------------ podział tekstu

def display_words(groups):
    """Słowa razem ze znakami, które stoją osobno, np. „rolki –”."""
    out = []
    for g in groups:
        waiting = ""
        first = len(out)
        for token in g["text"].split():
            if lsc.normalize(token):
                out.append(waiting + token)
                waiting = ""
            elif len(out) > first:
                out[-1] += " " + token
            else:
                waiting += token + " "
    return out


def strength(word, following):
    """Jak mocno interpunkcja po słowie kończy myśl."""
    bare = word.rstrip("\"'”’»)] ")
    if bare.endswith(("!", "?", "…")):
        return SENTENCE
    if bare.endswith("."):
        stem = bare.rstrip(".").lower().lstrip("(„\"'")
        if following and (stem in ABBREVIATIONS or following[:1].islower() or
                          (stem.isdigit() and not following[:1].isupper())):
            return SENTENCE if bare.endswith("...") else NOTHING
        return SENTENCE
    if bare.endswith((",", ";", ":", "–", "—", " -")):
        return CLAUSE
    return NOTHING


def boundaries(words, heard_words):
    """Siła granicy po każdym słowie. Whisper podpowiada przecinki, których brak w napisach."""
    out = []
    for i, word in enumerate(words):
        following = words[i + 1] if i + 1 < len(words) else ""
        level = strength(word, following)
        if level == NOTHING and heard_words[i] and strength(heard_words[i], following) >= CLAUSE:
            level = HINT
        out.append(level)
    return out


def bare(word):
    return lsc.normalize(word)


def wrap(words, width, lines):
    """Układa słowa w linijki. None, gdy się nie mieszczą."""
    text = " ".join(words)
    if len(text) <= width or len(words) == 1:
        return text
    best = None
    if lines == 2:
        for k in range(1, len(words)):
            top, bottom = " ".join(words[:k]), " ".join(words[k:])
            if max(len(top), len(bottom)) > width:
                continue
            cost = abs(len(top) - len(bottom))
            cost += 12 if bare(words[k - 1]) in CLINGY else 0
            cost += 12 if bare(words[k]) in TRAILING else 0
            cost -= 6 if strength(words[k - 1], words[k]) else 0
            if best is None or cost < best[0]:
                best = (cost, top + "\n" + bottom)
    return best[1] if best else None


def segment(words, levels, pauses, width, lines):
    """Dzieli słowa na bloczki. Zwraca [(pierwsze słowo, za ostatnim, tekst)].

    pauses[i] to cisza po słowie i w sekundach. Szukamy podziału o najniższym koszcie.
    """
    n = len(words)
    capacity = float(width * lines)
    best = [0.0] + [None] * n
    back = [None] * (n + 1)
    for j in range(1, n + 1):
        inside = 0.0
        for i in range(j - 1, -1, -1):
            if i < j - 1:  # słowo i dołącza do bloczka, więc granica po nim ginie
                inside += {SENTENCE: 40, CLAUSE: 8, HINT: 5, NOTHING: 0}[levels[i]]
                inside += 8 if pauses[i] >= LONG_PAUSE else 0
            text = wrap(words[i:j], width, lines)
            if text is None:
                break
            cost = inside + 2 * (len(text) / capacity) ** 2
            if j - i == 1 or len(text) < 8:
                cost += 9
            if j < n:
                if levels[j - 1] == NOTHING:
                    cut = 14.0
                    cut -= 5 if bare(words[j]) in OPENERS else 0
                    cut += 12 if bare(words[j - 1]) in CLINGY else 0
                    cut += 12 if bare(words[j]) in TRAILING else 0
                    cut -= 6 if pauses[j - 1] >= LONG_PAUSE else 0
                else:
                    cut = {SENTENCE: 0, CLAUSE: 1, HINT: 2}[levels[j - 1]]
                cost += cut
            if best[j] is None or best[i] + cost < best[j]:
                best[j], back[j] = best[i] + cost, (i, text)
    blocks, j = [], n
    while j:
        i, text = back[j]
        blocks.append((i, j, text))
        j = i
    return blocks[::-1]


def plan(speech, width, lines):
    """Nowe bloczki: [(klatka początku, klatka końca, tekst)]."""
    groups, times, fps, base = (speech[k] for k in ("groups", "times", "fps", "base"))
    words = display_words(groups)
    owner = [n for n, g in enumerate(groups) for _ in g["words"]]
    matched = lsc.match_words(words, speech["heard"])
    heard = [None if j is None else speech["heard"][j][0] for j in matched]
    # Pauza to przerwa ponad to, ile zwykle trwa wypowiedzenie słowa.
    pauses = [max(0.0, b - a - 0.09 * len(bare(w)) - 0.1) for a, b, w in zip(times, times[1:], words)] + [0.0]

    def gap_after(g):
        return g + 1 >= len(groups) or groups[g + 1]["start"] - groups[g]["end"] > 2

    out = []
    # Przerwa w napisach na osi zawsze kończy bloczek.
    start = 0
    levels = boundaries(words, heard)
    for i in range(len(words)):
        last_of_group = i + 1 == len(words) or owner[i + 1] != owner[i]
        if not (last_of_group and gap_after(owner[i])):
            continue
        part = segment(words[start:i + 1], levels[start:i + 1], pauses[start:i + 1], width, lines)
        frames = [int(round(base + times[start + a] * fps)) for a, _, _ in part]
        frames[0] = groups[owner[start]]["start"]
        final = max(groups[owner[i]]["end"], frames[0] + len(part))
        for k in range(1, len(frames)):
            frames[k] = max(frames[k], frames[k - 1] + 1)
        for k in range(len(frames) - 1, 0, -1):
            frames[k] = min(frames[k], final - (len(frames) - k))
        for k, (_, _, text) in enumerate(part):
            out.append((frames[k], frames[k + 1] if k + 1 < len(part) else final, text))
        start = i + 1
    return out


# ------------------------------------------------------------------ Resolve

def srt(blocks, fps):
    def stamp(frame):
        ms = int(round((frame + 0.3) * 1000.0 / fps)) + 1000
        return "%02d:%02d:%02d,%03d" % (ms // 3600000, ms // 60000 % 60, ms // 1000 % 60, ms % 1000)

    first = blocks[0][0]
    return "".join("%d\n%s --> %s\n%s\n\n" % (n + 1, stamp(a - first), stamp(b - first), text)
                   for n, (a, b, text) in enumerate(blocks))


def copy_timeline(project, timeline):
    names = {project.GetTimelineByIndex(i).GetName() for i in range(1, project.GetTimelineCount() + 1)}
    stem = "%s (kopia przed podziałem)" % timeline.GetName()
    name, n = stem, 1
    while name in names:
        n += 1
        name = "%s %d" % (stem, n)
    copy = timeline.DuplicateTimeline(name)
    if not copy:
        raise lsc.CaptionError("Resolve nie zrobił kopii osi.")
    return copy


def read_blocks(timeline):
    return [(i.GetStart(), i.GetEnd(), i.GetName().replace("\u2028", "\n"))
            for i in timeline.GetItemListInTrack("subtitle", 1) or []]


def write(project, timeline, track, blocks, fps, log):
    """Podmienia napisy na osi. Na czas pracy istnieje kopia zapasowa osi."""
    for k in range(1, timeline.GetTrackCount("subtitle") + 1):
        if k != track and timeline.GetItemListInTrack("subtitle", k):
            raise lsc.CaptionError("Oś ma napisy także na ścieżce %d, a Resolve kazałby je usunąć. "
                                   "Zostaw na osi jedną ścieżkę napisów." % k)
    pool = project.GetMediaPool()
    playhead = timeline.GetCurrentTimecode()
    title = timeline.GetTrackName("subtitle", track)
    backup, imported = copy_timeline(project, timeline), None
    folder = tempfile.mkdtemp(prefix="lepsze-dzielenie-")
    try:
        project.SetCurrentTimeline(timeline)
        path = os.path.join(folder, "napisy.srt")
        with open(path, "w", encoding="utf-8") as f:
            f.write(srt(blocks, fps))
        imported = pool.ImportMedia([path])
        if not imported:
            raise lsc.CaptionError("Resolve nie wczytał nowych napisów.")
        while timeline.GetTrackCount("subtitle"):
            if not timeline.DeleteTrack("subtitle", 1):
                raise lsc.CaptionError("Resolve nie pozwolił usunąć starych napisów. "
                                       "Sprawdź, czy ścieżka nie jest zablokowana.")
        if not any(pool.AppendToTimeline(imported) or []):
            raise lsc.CaptionError("Resolve nie wstawił nowych napisów na oś.")
        items = timeline.GetItemListInTrack("subtitle", 1) or []
        if len(items) != len(blocks):
            raise lsc.CaptionError("Resolve wczytał %d z %d bloczków." % (len(items), len(blocks)))
        log("Układam %d bloczków…" % len(blocks))
        for item, (start, end, _) in zip(items, blocks):
            item.SetPosition({"trackIndex": 1, "startFrame": start})
            if item.GetEnd() != end:
                item.SetEnd(end)
        if read_blocks(timeline) != blocks:
            raise lsc.CaptionError("Resolve nie ustawił bloczków we właściwych miejscach.")
        timeline.SetTrackName("subtitle", 1, title)
        timeline.SetCurrentTimecode(playhead)
    except Exception as e:
        # Nie zgadujemy, co zostało na osi: użytkownik dostaje nietkniętą kopię.
        project.SetCurrentTimeline(backup)
        raise lsc.CaptionError("%s Stan sprzed podziału jest na osi „%s”, właśnie ją otworzyłem."
                               % (e, backup.GetName())) from e
    finally:
        if imported:
            pool.DeleteClips(imported)
        shutil.rmtree(folder, ignore_errors=True)
    pool.DeleteTimelines([backup])


def generate(project, timeline, subtitle_track=1, audio_track=1, language="pl", width=28, lines=2, log=print):
    started = time.time()
    speech = lsc.listen(timeline, subtitle_track, audio_track, language, log)
    blocks = plan(speech, width, lines)
    write(project, timeline, subtitle_track, blocks, speech["fps"], log)
    log("Gotowe: %d bloczków zamiast %d (%d s)."
        % (len(blocks), len(speech["groups"]), time.time() - started))
    return blocks


def default_width(timeline):
    """Pion mieści mniej liter niż poziom."""
    try:
        w, h = (int(timeline.GetSetting(k)) for k in ("timelineResolutionWidth", "timelineResolutionHeight"))
    except (TypeError, ValueError):
        return 28
    return 18 if h > w else 28


# --------------------------------------------------------------------- okno

def show_window(resolve, fusion, bmd):
    project = resolve.GetProjectManager().GetCurrentProject()
    timeline = project.GetCurrentTimeline() if project else None
    ui = fusion.UIManager
    disp = bmd.UIDispatcher(ui)

    def row(label, widget):
        return ui.HGroup({"Weight": 0}, [ui.Label({"Text": label, "Weight": 0.35}), widget])

    win = disp.AddWindow({"ID": "LDN", "WindowTitle": NAME, "Geometry": [500, 300, 520, 300]}, [
        ui.VGroup({"Spacing": 8}, [
            row("Napisy", ui.ComboBox({"ID": "Subs", "Weight": 0.65})),
            row("Głos", ui.ComboBox({"ID": "Audio", "Weight": 0.65})),
            row("Język", ui.ComboBox({"ID": "Lang", "Weight": 0.65})),
            row("Liter w linijce (maks.)", ui.SpinBox({"ID": "Width", "Minimum": 8, "Maximum": 80, "Value": 28, "Weight": 0.65})),
            row("Linijek w bloczku", ui.SpinBox({"ID": "Lines", "Minimum": 1, "Maximum": 2, "Value": 2, "Weight": 0.65})),
            ui.Label({"ID": "Status", "Text": "", "WordWrap": True, "Weight": 1}),
            ui.HGroup({"Weight": 0}, [
                ui.Button({"ID": "Close", "Text": "Zamknij"}),
                ui.Button({"ID": "Go", "Text": "Podziel napisy", "Default": True}),
            ]),
        ])
    ])
    items = win.GetItems()
    languages = [("Polski", "pl"), ("Angielski", "en"), ("Wykryj sam", "auto")]

    def log(text):
        items["Status"].Text = text
        win.Update()
        win.Repaint()
        disp.StepLoop() if hasattr(disp, "StepLoop") else None

    if timeline:
        for k in range(1, timeline.GetTrackCount("subtitle") + 1):
            items["Subs"].AddItem("%d: %s" % (k, timeline.GetTrackName("subtitle", k)))
        for k in range(1, timeline.GetTrackCount("audio") + 1):
            items["Audio"].AddItem("A%d: %s" % (k, timeline.GetTrackName("audio", k)))
        items["Width"].Value = default_width(timeline)
    for label, _ in languages:
        items["Lang"].AddItem(label)

    problem = None
    if not timeline:
        problem = "Najpierw otwórz timeline."
    elif not timeline.GetTrackCount("subtitle"):
        problem = "Ten timeline nie ma ścieżki napisów. Zrób najpierw transkrypcję."
    items["Go"].Enabled = problem is None
    items["Status"].Text = problem or "Oś: %s. Nowe bloczki zastąpią obecne." % timeline.GetName()

    def on_close(ev):
        disp.ExitLoop()

    def on_go(ev):
        items["Go"].Enabled = False
        try:
            generate(project, timeline, items["Subs"].CurrentIndex + 1, items["Audio"].CurrentIndex + 1,
                     languages[items["Lang"].CurrentIndex][1], int(items["Width"].Value),
                     int(items["Lines"].Value), log)
        except lsc.CaptionError as e:
            log("Nie wyszło: %s" % e)
        except Exception as e:
            log("Nieoczekiwany błąd: %r" % e)
            raise
        finally:
            items["Go"].Enabled = True

    win.On.LDN.Close = on_close
    win.On.Close.Clicked = on_close
    win.On.Go.Clicked = on_go
    win.Show()
    disp.RunLoop()
    win.Hide()


if __name__ == "__main__":
    show_window(resolve, fusion, bmd)  # noqa: F821 - zmienne podaje Resolve
