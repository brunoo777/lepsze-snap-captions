# -*- coding: utf-8 -*-
"""Lepsze Snap Captions

Zamienia ścieżkę napisów w animowane tytuły Text+, w których każde słowo
wchodzi dokładnie wtedy, gdy pada w nagraniu.

  tekst i podział na linijki  -> ścieżka napisów w Resolve
  czas każdego słowa          -> Whisper (lokalnie, whisper-cli) + początek dźwięku
  wygląd i animacja           -> wybrany tytuł Text+ z osi (musi mieć Follower)

Jak działa osobny czas słów: Follower ma jeden wspólny Delay liczony na znak.
Ustawiamy go na bardzo dużą wartość, więc każde słowo czyta krzywe animacji
z własnego, odległego odcinka czasu. W każdym odcinku leży kopia oryginalnej
animacji, przesunięta na moment, w którym słowo ma wejść.
"""
import array
import difflib
import glob
import json
import math
import os
import re
import shutil
import subprocess
import tempfile
import time
import wave

NAME = "Lepsze Snap Captions"
RATE = 16000
HOP = 160  # 10 ms
AUTOMATIC_ORDER = 7
BETWEEN_EACH_CHARACTER = 1
MIN_ZONE = 1000  # najmniejszy Delay, czyli odstęp między odcinkami słów


class CaptionError(Exception):
    pass


# ---------------------------------------------------------------- narzędzia

def find_program(name):
    for folder in ("/opt/homebrew/bin", "/usr/local/bin"):
        path = os.path.join(folder, name)
        if os.path.exists(path):
            return path
    path = shutil.which(name)
    if not path:
        raise CaptionError("Nie znalazłem programu %s." % name)
    return path


def find_model():
    models = glob.glob(os.path.expanduser("~/models/ggml-*.bin"))
    models = [m for m in models if dtw_preset(m)]
    if not models:
        raise CaptionError("Brak modelu Whisper w folderze ~/models.")
    order = ["large.v3.turbo", "large.v3", "large.v2", "medium", "small", "base", "tiny"]
    return min(models, key=lambda m: order.index(dtw_preset(m)) if dtw_preset(m) in order else 99)


def dtw_preset(model):
    m = re.match(r"ggml-(tiny|base|small|medium|large-v[123](?:-turbo)?)(?:-q\w+)?\.bin$",
                 os.path.basename(model))
    return m.group(1).replace("-", ".") if m else None


def run(cmd):
    p = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    if p.returncode != 0:
        tail = p.stderr.decode("utf-8", "replace")[-400:]
        raise CaptionError("%s: błąd\n%s" % (os.path.basename(cmd[0]), tail))
    return p.stdout


def timeline_fps(timeline):
    fps = float(timeline.GetSetting("timelineFrameRate"))
    nominal = int(round(fps))
    return nominal * 1000.0 / 1001.0 if abs(fps - nominal) > 0.001 else float(nominal)


def frame_to_timecode(frame, timeline):
    n = int(round(timeline_fps(timeline)))
    drop = str(timeline.GetSetting("timelineDropFrameTimecode")) == "1" and n in (30, 60)
    if drop:
        d = n // 15
        per_min, per_10 = n * 60 - d, n * 600 - 9 * d
        tens, rest = divmod(frame, per_10)
        frame += 9 * d * tens + (d * ((rest - d) // per_min) if rest >= n * 60 else 0)
    s, f = divmod(int(frame), n)
    return "%02d:%02d:%02d%s%02d" % (s // 3600, s // 60 % 60, s % 60, ";" if drop else ":", f)


# ------------------------------------------------------------------- dźwięk

def read_samples(path, start, length):
    """Fragment pierwszej ścieżki audio pliku jako próbki mono 16 kHz."""
    data = run([find_program("ffmpeg"), "-v", "error", "-i", path, "-filter_complex",
                "[0:a:0]atrim=%.6f:%.6f,asetpts=PTS-STARTPTS[o]" % (start, start + length),
                "-map", "[o]", "-ar", str(RATE), "-ac", "1", "-f", "s16le", "-"])
    samples = array.array("h")
    samples.frombytes(data[:len(data) // 2 * 2])
    return samples


def extract_audio(timeline, track, start, end, fps, wav):
    """Składa dźwięk ścieżki dokładnie tak, jak leży na osi, w jeden plik WAV."""
    mix = array.array("h", bytes(2 * int(round((end - start) / fps * RATE))))
    found = False
    for clip in timeline.GetItemListInTrack("audio", track) or []:
        a, b = max(clip.GetStart(), start), min(clip.GetEnd(), end)
        if a >= b or clip.GetClipEnabled() is False:
            continue
        item = clip.GetMediaPoolItem()
        path = item.GetClipProperty("File Path") if item else ""
        if not path or not os.path.exists(path):
            raise CaptionError("Klip audio „%s” nie ma pliku na dysku "
                               "(np. compound clip)." % clip.GetName())
        src_len = clip.GetSourceEndFrame() - clip.GetSourceStartFrame()
        try:
            src_fps = float(item.GetClipProperty("FPS")) or fps
        except (TypeError, ValueError):
            src_fps = fps
        if abs(src_fps - round(src_fps)) > 0.001:
            src_fps = round(src_fps) * 1000.0 / 1001.0
        if abs(src_len / src_fps - clip.GetDuration() / fps) > 0.15:
            raise CaptionError("Klip audio „%s” ma zmienioną prędkość. Wyrenderuj go "
                               "najpierw do zwykłego pliku." % clip.GetName())
        t0 = clip.GetSourceStartFrame() / src_fps + (a - clip.GetStart()) / fps
        piece = read_samples(path, t0, (b - a) / fps)
        at = int(round((a - start) / fps * RATE))
        piece = piece[:len(mix) - at]
        mix[at:at + len(piece)] = piece
        found = True
    if not found:
        raise CaptionError("Pod napisami nie ma dźwięku na ścieżce A%d." % track)
    with wave.open(wav, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(RATE)
        w.writeframes(mix.tobytes())


def loudness(wav):
    """Głośność w dB co 10 ms: (całe pasmo, wysokie tony czyli s, sz, ś, cz)."""
    with wave.open(wav) as w:
        data = array.array("h", w.readframes(w.getnframes()))
    full, high = [], []
    for i in range(0, len(data) - HOP, HOP):
        block = data[i:i + HOP + 1]
        full.append(sum(x * x for x in block) / float(HOP))
        high.append(sum((y - x) ** 2 for x, y in zip(block, block[1:])) / float(HOP))

    def decibels(raw):
        out = []
        for i in range(len(raw)):
            part = raw[max(0, i - 1):i + 2]
            out.append(10 * math.log10(sum(part) / len(part) + 1))
        return out

    return decibels(full), decibels(high)


# ------------------------------------------------------------------ Whisper

def whisper_words(wav, language, folder):
    """[(słowo, koniec DTW pierwszego tokenu, koniec DTW ostatniego tokenu)] w sekundach."""
    model = find_model()
    base = os.path.join(folder, "whisper")
    run([find_program("whisper-cli"), "-m", model, "-l", language, "-f", wav, "-ojf",
         "-of", base, "-dtw", dtw_preset(model), "-nfa", "-ml", "1", "-sow", "-np"])
    with open(base + ".json", encoding="utf-8", errors="replace") as f:
        data = json.load(f)
    words = []
    for seg in data["transcription"]:
        if not normalize(seg["text"]):
            continue
        times = [t["t_dtw"] / 100.0 for t in seg["tokens"]
                 if t.get("t_dtw", -1) >= 0 and not t["text"].startswith("[_")
                 and t["text"].strip(" .,!?;:…\"'„”()-–—")]
        if not times:
            times = [seg["offsets"]["to"] / 1000.0]
        words.append((seg["text"].strip(), times[0], times[-1]))
    if not words:
        raise CaptionError("Whisper nie rozpoznał żadnych słów.")
    return words


def find_onsets(words, levels):
    """Początki słów w sekundach.

    DTW Whispera mówi mniej więcej, kiedy słowo trwa. Dokładny początek to miejsce,
    w którym dźwięk narasta albo zmienia barwę. Wszystkie początki wybieramy razem
    (programowanie dynamiczne), żeby żadne słowo nie wyszło nierealnie krótkie.
    Do długości słowa liczy się tylko dźwięk, bez pauz.
    """
    full, high = levels
    size = len(full)
    loud = sorted(full)[int(size * 0.9)] - 25
    voiced = [0]
    for v in full:
        voiced.append(voiced[-1] + (v > loud))

    def change(track, i):
        before, after = track[max(0, i - 4):i], track[i:i + 4]
        return sum(after) / len(after) - sum(before) / len(before) if before and after else 0

    def strength(i):
        silent = max(0, loud - max(full[i:i + 4]))  # początek słowa nie leży w ciszy
        return min(35, max(0, change(full, i)) + 0.7 * abs(change(high, i))) - 2 * silent

    best, back, previous_end = {}, [], None
    for n, (_, first, last) in enumerate(words):
        hi = min(size - 1, max(0, int((first - 0.02) * 100)))
        if previous_end is None:
            lo, expected = hi - 60, hi
        else:
            expected = int(previous_end * 100)
            lo = max(min(expected - 30, hi - 10), hi - 150)
        lo = max(0, lo)
        hi = max(lo, hi)
        wanted = max(5, 4 * len(normalize(words[n - 1][0]))) if n else 0

        def link_cost(j, i):
            if i <= j:
                return best[j] + 1000 + j - i
            return best[j] + 2.0 * max(0, wanted - (voiced[i] - voiced[j]))

        current, links = {}, {}
        for i in range(lo, hi + 1):
            # Pauza po poprzednim słowie nie jest odstępstwem od oczekiwanego miejsca.
            a, b = sorted((i, min(hi, max(lo, expected))))
            cost = 0.5 * (voiced[b] - voiced[a]) - strength(i)
            if n:
                links[i] = min(best, key=lambda j: link_cost(j, i))
                cost += link_cost(links[i], i)
            current[i] = cost
        best = current
        back.append(links)
        previous_end = last

    i = min(best, key=best.get)
    found = [i]
    for links in reversed(back[1:]):
        i = links[i]
        found.append(i)
    onsets = []
    for i in reversed(found):
        onsets.append(max(i / 100.0, onsets[-1] + 0.03) if onsets else i / 100.0)
    return onsets


# ------------------------------------------- dopasowanie napisów do Whispera

def normalize(word):
    return "".join(c for c in word.lower() if c.isalnum())


def match_words(caption_words, heard):
    """Numer usłyszanego słowa dla każdego słowa z napisów albo None."""
    a = [normalize(w) for w in caption_words]
    b = [normalize(w[0]) for w in heard]
    found = [None] * len(a)
    for op, i1, i2, j1, j2 in difflib.SequenceMatcher(None, a, b, autojunk=False).get_opcodes():
        if op == "equal" or (op == "replace" and i2 - i1 == j2 - j1):
            found[i1:i2] = range(j1, j2)
    return found


def align(caption_words, heard, onsets, total):
    """Czas każdego słowa z napisów. Zwraca (czasy, liczba słów oszacowanych)."""
    a = [normalize(w) for w in caption_words]
    times = [None if j is None else onsets[j] for j in match_words(caption_words, heard)]
    known = sum(t is not None for t in times)
    if known < 0.5 * len(a):
        raise CaptionError("Napisy nie zgadzają się z dźwiękiem (pasuje %d z %d słów). "
                           "Sprawdź wybraną ścieżkę audio i język." % (known, len(a)))
    i = 0
    while i < len(a):
        if times[i] is not None:
            i += 1
            continue
        j = i
        while j < len(a) and times[j] is None:
            j += 1
        right = times[j] if j < len(a) else total
        first = i - 1 if i else 0
        left = times[i - 1] if i else max(0.0, right - 0.35 * (j - i))
        weights = [len(a[k]) + 1 for k in range(first, j)]
        position = weights[0] if i else 0
        for k in range(i, j):
            times[k] = left + (right - left) * position / float(sum(weights))
            position += weights[k - first]
        i = j
    return times, len(a) - known


# ------------------------------------------------------------ krzywe Fusion

NUM = r"-?\d+(?:\.\d+)?(?:[eE][-+]?\d+)?"


def block_end(text, start):
    """Indeks za klamrą zamykającą blok, który otwiera się w text[start]."""
    depth, quoted, i = 0, False, start
    while i < len(text):
        c = text[i]
        if quoted:
            if c == "\\":
                i += 1
            elif c == '"':
                quoted = False
        elif c == '"':
            quoted = True
        elif c == "{":
            depth += 1
        elif c == "}":
            depth -= 1
            if depth == 0:
                return i + 1
        i += 1
    raise CaptionError("Nie umiem odczytać animacji tego tytułu.")


def read_keys(block):
    keys, pos = [], 0
    pattern = re.compile(r"\[(%s)\]\s*=\s*\{" % NUM)
    while True:
        m = pattern.search(block, pos)
        if not m:
            return sorted(keys)
        end = block_end(block, m.end() - 1)
        body = block[m.end():end - 1].strip()
        value = re.match(NUM, body)
        if not value:
            raise CaptionError("Nieobsługiwany rodzaj klatki kluczowej w tytule.")
        keys.append((float(m.group(1)), value.group(0), body))
        pos = end


def key_span(comp_text, splines):
    keys = [k[0] for s in splines for k in read_keys(spline_block(comp_text, s)[2])]
    return max(keys) - min(min(keys), 0) if keys else 0


def spline_block(text, name):
    m = re.search(r"(?m)^\s*(?:%s|\[\"%s\"\]) = BezierSpline \{" % (re.escape(name), re.escape(name)), text)
    if not m:
        raise CaptionError("Nie znalazłem krzywej %s." % name)
    start = text.index("KeyFrames = {", m.end()) + len("KeyFrames = ")
    end = block_end(text, start)
    return start, end, text[start:end]


def retime(comp_text, splines, words, zone, length):
    """Kopiuje każdą krzywą do odcinka każdego słowa. words = [(nr znaku, klatka wejścia)]."""
    for name in splines:
        start, end, block = spline_block(comp_text, name)
        keys = read_keys(block)
        if not keys:
            continue
        lines = []
        for char, entry in sorted(words, reverse=True):
            offset = entry - zone * char

            def shift(m):
                return "%s = { %.10g" % (m.group(1), float(m.group(2)) + offset)

            hold = "\t\t\t\t[%.10g] = { %s, Flags = { Linear = true } }"
            lines.append(hold % (min(keys[0][0] + offset, -zone * char) - 2, keys[0][1]))
            for t, _, body in keys:
                body = re.sub(r"\b([LR]H) = \{ (%s)" % NUM, shift, body)
                lines.append("\t\t\t\t[%.10g] = { %s }" % (t + offset, body))
            lines.append(hold % (max(keys[-1][0] + offset, -zone * char + length) + 2, keys[-1][1]))
        comp_text = comp_text[:start] + "{\n" + ",\n".join(lines) + "\n\t\t\t}" + comp_text[end:]
    return comp_text


def find_follower(comp):
    for tool in (comp.GetToolList(False, "StyledTextFollower") or {}).values():
        return tool
    return None


def follower_splines(follower):
    """Nazwy krzywych, które animują Follower, także pośrednio (np. przez ścieżkę)."""
    found, seen, queue = [], set(), [follower]
    while queue:
        tool = queue.pop()
        for inp in tool.GetInputList().values():
            attrs = inp.GetAttrs()
            if tool.Name == follower.Name and attrs.get("INPS_ID") in ("Text", "Delay", "Order", "DelayType"):
                continue
            output = inp.GetConnectedOutput()
            source = output.GetTool() if output else None
            if not source or source.Name in seen:
                continue
            seen.add(source.Name)
            if source.ID == "BezierSpline":
                found.append(source.Name)
            else:
                queue.append(source)
    return found


# ------------------------------------------------------------------ Resolve

def subtitle_groups(timeline, track):
    groups = []
    for clip in timeline.GetItemListInTrack("subtitle", track) or []:
        text = clip.GetName().replace("\u2028", "\n").replace("\r", "").strip()
        words = [(m.start(), m.group(0)) for m in re.finditer(r"\S+", text)]
        words = [w for w in words if normalize(w[1])]
        if words:
            groups.append({"text": text, "words": words,
                           "start": clip.GetStart(), "end": clip.GetEnd()})
    if not groups:
        raise CaptionError("Na tej ścieżce nie ma napisów.")
    return sorted(groups, key=lambda g: g["start"])


def list_styles(timeline):
    """Tytuły Text+ z Followerem, z pominięciem napisów utworzonych przez ten skrypt."""
    styles = []
    for track in range(1, timeline.GetTrackCount("video") + 1):
        for item in timeline.GetItemListInTrack("video", track) or []:
            if not item.GetFusionCompCount():
                continue
            follower = find_follower(item.GetFusionCompByIndex(1))
            # Tak duży Delay mają tylko gotowe napisy, a te nie nadają się na wzór.
            if follower and (follower.GetInput("Delay") or 0) < MIN_ZONE:
                text = str(follower.GetInput("Text") or "").replace("\n", " ")
                styles.append(("%s  (V%d, %s)" % (text[:40], track, frame_to_timecode(item.GetStart(), timeline)), item))
    return styles


def plan_titles(groups, times, base, fps, lead, floor=0):
    """Wylicza początek i koniec każdego tytułu oraz klatkę wejścia każdego słowa.

    floor to początek dźwięku: tytuły nie wystają przed niego mimo wyprzedzenia.
    """
    i = 0
    for g in groups:
        g["frames"] = [int(math.floor(base + t * fps + 0.5)) - lead for t in times[i:i + len(g["words"])]]
        i += len(g["words"])
    previous = None
    for g in groups:
        g["in"] = max(g["frames"][0], floor, 0 if previous is None else previous["in"] + 1)
        previous = g
    for n, g in enumerate(groups):
        g["out"] = max(g["end"], g["in"] + 1)
        if n + 1 < len(groups):
            following = groups[n + 1]
            # Napisy stykające się na osi mają się stykać także po korekcie.
            if following["start"] - g["end"] <= 2 or g["out"] > following["in"]:
                g["out"] = following["in"]


def listen(timeline, subtitle_track, audio_track, language, log):
    """Napisy z osi i czas każdego ich słowa (w sekundach od klatki base)."""
    fps = timeline_fps(timeline)
    groups = subtitle_groups(timeline, subtitle_track)
    # Zapas po bokach, bo napisy bywają przesunięte względem mowy.
    pad = int(round(fps * 0.5))
    base = max(timeline.GetStartFrame(), groups[0]["start"] - pad)
    end = groups[-1]["end"] + pad
    folder = tempfile.mkdtemp(prefix="lepsze-snap-captions-")
    try:
        wav = os.path.join(folder, "audio.wav")
        log("Wyciągam dźwięk z osi…")
        extract_audio(timeline, audio_track, base, end, fps, wav)
        log("Whisper słucha nagrania…")
        heard = whisper_words(wav, language, folder)
        onsets = find_onsets(heard, loudness(wav))
    finally:
        shutil.rmtree(folder, ignore_errors=True)
    words = [w[1] for g in groups for w in g["words"]]
    times, guessed = align(words, heard, onsets, (end - base) / fps)
    return {"groups": groups, "heard": heard, "times": times, "guessed": guessed,
            "base": base, "end": end, "fps": fps}


def analyse(timeline, subtitle_track, audio_track, language, lead, log):
    speech = listen(timeline, subtitle_track, audio_track, language, log)
    base, end, groups = speech["base"], speech["end"], speech["groups"]
    sound = min(c.GetStart() for c in timeline.GetItemListInTrack("audio", audio_track)
                if c.GetEnd() > base and c.GetStart() < end)
    plan_titles(groups, speech["times"], base, speech["fps"], lead, max(sound, timeline.GetStartFrame()))
    return groups, speech["guessed"]


def free_track(timeline):
    """Najniższa pusta ścieżka wideo, nad którą też nic nie leży, albo None."""
    free = None
    for track in range(timeline.GetTrackCount("video"), 0, -1):
        if timeline.GetItemListInTrack("video", track) or timeline.GetIsTrackLocked("video", track):
            break
        free = track
    return free


def build(project, timeline, style, groups, log):
    source = style.GetFusionCompByIndex(1)
    splines = follower_splines(find_follower(source))
    if not splines:
        raise CaptionError("Wybrany tytuł nie ma animacji w modyfikatorze Follower.")
    folder = tempfile.mkdtemp(prefix="lepsze-snap-captions-")
    playhead = timeline.GetCurrentTimecode()
    made, track, old_name = [], free_track(timeline), None
    try:
        path = os.path.join(folder, "styl.comp")
        if not style.ExportFusionComp(path, 1):
            raise CaptionError("Nie udało się odczytać stylu tytułu.")
        with open(path, encoding="utf-8") as f:
            template = f.read()
        span = key_span(template, splines)
        if track:
            old_name = timeline.GetTrackName("video", track)
        else:
            if not timeline.AddTrack("video"):
                raise CaptionError("Nie udało się dodać ścieżki wideo.")
            track = timeline.GetTrackCount("video")
        timeline.SetTrackName("video", track, NAME)
        for n, g in enumerate(groups):
            log("Tworzę napis %d z %d…" % (n + 1, len(groups)))
            length = g["out"] - g["in"]
            zone = int(max(MIN_ZONE, 3 * (length + span)))
            words = [(char, max(0, frame - g["in"])) for (char, _), frame in zip(g["words"], g["frames"])]
            path = os.path.join(folder, "napis.comp")
            with open(path, "w", encoding="utf-8") as f:
                f.write(retime(template, splines, words, zone, length))
            # Wstawianie rozsuwa oś, dlatego tytuł powstaje za jej końcem
            # i dopiero gotowy trafia na swoje miejsce.
            timeline.SetCurrentTimecode(frame_to_timecode(timeline.GetEndFrame() + 50, timeline))
            item = timeline.InsertFusionTitleIntoTimeline("Text+")
            if not item:
                raise CaptionError("Resolve nie wstawił tytułu. Sprawdź, czy ścieżka V1 nie jest zablokowana.")
            made.append(item)
            ok = item.SetEnd(item.GetStart() + length)
            ok = ok and item.SetPosition({"trackIndex": track, "startFrame": g["in"]})
            if not ok or (item.GetStart(), item.GetEnd()) != (g["in"], g["out"]):
                raise CaptionError("Resolve nie ustawił napisu „%s” we właściwym miejscu." % g["text"])
            if not item.ImportFusionComp(path):
                raise CaptionError("Resolve nie wczytał animacji napisu „%s”." % g["text"])
            follower = find_follower(item.GetFusionCompByIndex(item.GetFusionCompCount()))
            follower.SetInput("Order", AUTOMATIC_ORDER)
            follower.SetInput("DelayType", BETWEEN_EACH_CHARACTER)
            follower.SetInput("Delay", float(zone))
            follower.SetInput("Text", g["text"])
            item.SetClipColor("Green")
    except Exception:
        if made:
            timeline.DeleteClips(made, False)
        if old_name is not None:
            timeline.SetTrackName("video", track, old_name)
        elif track and not timeline.GetItemListInTrack("video", track):
            timeline.DeleteTrack("video", track)
        raise
    finally:
        timeline.SetCurrentTimecode(playhead)
        shutil.rmtree(folder, ignore_errors=True)
    return track


def generate(project, timeline, style, subtitle_track=1, audio_track=1, language="pl", lead=4, log=print):
    started = time.time()
    groups, guessed = analyse(timeline, subtitle_track, audio_track, language, lead, log)
    build(project, timeline, style, groups, log)
    timeline.SetTrackEnable("subtitle", subtitle_track, False)
    message = "Gotowe: %d napisów w %d s." % (len(groups), time.time() - started)
    if guessed:
        message += " Czas %d słów oszacowałem, bo Whisper usłyszał je inaczej." % guessed
    log(message)
    return groups


# --------------------------------------------------------------------- okno

def show_window(resolve, fusion, bmd):
    project = resolve.GetProjectManager().GetCurrentProject()
    timeline = project.GetCurrentTimeline() if project else None
    ui = fusion.UIManager
    disp = bmd.UIDispatcher(ui)

    def row(label, widget):
        return ui.HGroup({"Weight": 0}, [ui.Label({"Text": label, "Weight": 0.35}), widget])

    win = disp.AddWindow({"ID": "LSC", "WindowTitle": NAME, "Geometry": [500, 300, 520, 300]}, [
        ui.VGroup({"Spacing": 8}, [
            row("Napisy", ui.ComboBox({"ID": "Subs", "Weight": 0.65})),
            row("Głos", ui.ComboBox({"ID": "Audio", "Weight": 0.65})),
            row("Styl animacji", ui.ComboBox({"ID": "Style", "Weight": 0.65})),
            row("Język", ui.ComboBox({"ID": "Lang", "Weight": 0.65})),
            row("Wyprzedzenie (klatki)", ui.SpinBox({"ID": "Lead", "Minimum": 0, "Maximum": 30, "Value": 4, "Weight": 0.65})),
            ui.Label({"ID": "Status", "Text": "", "WordWrap": True, "Weight": 1}),
            ui.HGroup({"Weight": 0}, [
                ui.Button({"ID": "Close", "Text": "Zamknij"}),
                ui.Button({"ID": "Go", "Text": "Generuj napisy", "Default": True}),
            ]),
        ])
    ])
    items = win.GetItems()
    languages = [("Polski", "pl"), ("Angielski", "en"), ("Wykryj sam", "auto")]
    styles = []

    def log(text):
        items["Status"].Text = text
        win.Update()
        win.Repaint()
        disp.StepLoop() if hasattr(disp, "StepLoop") else None

    if timeline:
        styles = list_styles(timeline)
        for k in range(1, timeline.GetTrackCount("subtitle") + 1):
            items["Subs"].AddItem("%d: %s" % (k, timeline.GetTrackName("subtitle", k)))
        for k in range(1, timeline.GetTrackCount("audio") + 1):
            items["Audio"].AddItem("A%d: %s" % (k, timeline.GetTrackName("audio", k)))
        for label, _ in styles:
            items["Style"].AddItem(label)
    for label, _ in languages:
        items["Lang"].AddItem(label)

    problem = None
    if not timeline:
        problem = "Najpierw otwórz timeline."
    elif not timeline.GetTrackCount("subtitle"):
        problem = "Ten timeline nie ma ścieżki napisów. Zrób najpierw transkrypcję."
    elif not styles:
        problem = "Połóż na osi tytuł Text+ z animacją Follower. Posłuży za wzór stylu."
    items["Go"].Enabled = problem is None
    items["Status"].Text = problem or "Oś: %s" % timeline.GetName()

    def on_close(ev):
        disp.ExitLoop()

    def on_go(ev):
        items["Go"].Enabled = False
        try:
            generate(project, timeline, styles[items["Style"].CurrentIndex][1],
                     items["Subs"].CurrentIndex + 1, items["Audio"].CurrentIndex + 1,
                     languages[items["Lang"].CurrentIndex][1], int(items["Lead"].Value), log)
        except CaptionError as e:
            log("Nie wyszło: %s" % e)
        except Exception as e:
            log("Nieoczekiwany błąd: %r" % e)
            raise
        finally:
            items["Go"].Enabled = True

    win.On.LSC.Close = on_close
    win.On.Close.Clicked = on_close
    win.On.Go.Clicked = on_go
    win.Show()
    disp.RunLoop()
    win.Hide()


if __name__ == "__main__":
    show_window(resolve, fusion, bmd)  # noqa: F821 - zmienne podaje Resolve
