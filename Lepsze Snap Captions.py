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
MAX_HOLD = 8  # klatki; najdłuższe czekanie, aż nowe słowo będzie widoczne
PRESETS = os.path.expanduser("~/Library/Application Support/Lepsze Snap Captions/presety.json")

LANGUAGES = [("Polski", "pl"), ("Angielski", "en"), ("Wykryj sam", "auto")]
CASES = [("Bez zmian", "none"), ("WIELKIE LITERY", "upper"), ("małe litery", "lower"),
         ("Każde Słowo Wielką", "title")]
PUNCTUATION = [("Zostaw", "none"), ("Kropki i przecinki", "basic"), ("Cała", "all")]
IMPORTANT = [("Bez wyróżniania", "none"), ("Tylko pierwsze zdanie", "first"),
             ("Pierwsze i końce zdań", "auto")]
STOP_MOTION = [("Bez efektu", "none"), ("Delikatny", "soft"), ("Klasyczny", "classic"), ("Mocny", "strong")]
DEFAULTS = {"language": "pl", "lead": 4, "case": "none", "punctuation": "none", "important": "none",
            "stop_motion": "none",
            "fill_gaps": True, "max_fill": 60}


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
            lines.append(hold % (max(keys[-1][0] + offset, -zone * char + max(length, 0.4 * zone)) + 2, keys[-1][1]))
        comp_text = comp_text[:start] + "{\n" + ",\n".join(lines) + "\n\t\t\t}" + comp_text[end:]
    return comp_text


def frames_until_visible(comp_text, splines):
    """Po ilu klatkach od wejścia słowo jest w połowie widoczne."""
    slowest = 0
    for name in [s for s in splines if "opacity" in s.lower()] or splines:
        keys = read_keys(spline_block(comp_text, name)[2])
        points = []
        for (t0, v0, left), (t1, v1, right) in zip(keys, keys[1:]):
            v0, v1 = float(v0), float(v1)
            handles = [re.search(r"\b%s = \{ (%s), (%s) \}" % (side, NUM, NUM), body)
                       for side, body in (("RH", left), ("LH", right))]
            x1, y1 = map(float, handles[0].groups()) if handles[0] else (t0 + (t1 - t0) / 3.0, v0 + (v1 - v0) / 3.0)
            x2, y2 = map(float, handles[1].groups()) if handles[1] else (t1 - (t1 - t0) / 3.0, v1 - (v1 - v0) / 3.0)
            for step in range(101):
                b = step / 100.0
                a = 1 - b
                points.append(tuple(a ** 3 * p + 3 * a * a * b * q + 3 * a * b * b * r + b ** 3 * s
                                    for p, q, r, s in ((t0, x1, x2, t1), (v0, y1, y2, v1))))
        if not points:
            continue
        first = points[0][1]
        half = max(abs(v - first) for _, v in points) / 2.0
        if half:
            slowest = max(slowest, next(t for t, v in points if abs(v - first) >= half))
    return min(MAX_HOLD, int(math.ceil(slowest - 1e-6)))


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
        words = split_words(text)
        if words:
            groups.append({"text": text, "words": words,
                           "start": clip.GetStart(), "end": clip.GetEnd()})
    if not groups:
        raise CaptionError("Na tej ścieżce nie ma napisów.")
    return sorted(groups, key=lambda g: g["start"])


def split_words(text):
    """[(nr znaku, słowo)] bez samodzielnych znaków takich jak „–”."""
    return [(m.start(), m.group(0)) for m in re.finditer(r"\S+", text) if normalize(m.group(0))]


def restyle_text(text, case="none", punctuation="none"):
    marks = {"none": "", "basic": ".,;:…", "all": ".,;:…!?\"'„”“’‘«»()[]–—-"}[punctuation]
    if marks:
        # Znak wewnątrz słowa zostaje (3,5, biało-czerwony), minus przed liczbą też.
        kept = "".join(c for i, c in enumerate(text) if c not in marks
                       or (0 < i < len(text) - 1 and text[i - 1].isalnum() and text[i + 1].isalnum())
                       or (c == "-" and text[i + 1:i + 2].isdigit()))
        text = "\n".join(" ".join(line.split()) for line in kept.split("\n")).strip()
    if case == "upper":
        return text.upper()
    if case == "lower":
        return text.lower()
    if case == "title":
        return re.sub(r"\S+", lambda m: re.sub(r"[^\W_]", lambda c: c.group(0).upper(), m.group(0), count=1), text)
    return text


def restyle(groups, case, punctuation):
    """Zmienia wygląd tekstu. Liczba słów zostaje, więc ich czasy nadal pasują."""
    for g in groups:
        g["raw"] = g["text"]  # interpunkcja mówi, gdzie kończą się zdania
        text = restyle_text(g["text"], case, punctuation)
        words = split_words(text)
        if len(words) == len(g["words"]):
            g["text"], g["words"] = text, words


def load_presets(path=PRESETS):
    """Presety z pliku. Uszkodzone wpisy są pomijane, żeby okno zawsze się otworzyło."""
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        return {str(name): clean_options(p) for name, p in data.items() if isinstance(p, dict)}
    except (OSError, ValueError, AttributeError):
        return {}


def save_presets(presets, path=PRESETS):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path + ".tmp", "w", encoding="utf-8") as f:
        json.dump(presets, f, ensure_ascii=False, indent=2)
    os.replace(path + ".tmp", path)


def clean_options(options):
    """Uzupełnia brakujące ustawienia i zamienia błędne na domyślne."""
    allowed = {"language": LANGUAGES, "case": CASES, "punctuation": PUNCTUATION, "important": IMPORTANT,
               "stop_motion": STOP_MOTION}
    limits = {"lead": 30, "max_fill": 600}
    clean = dict(DEFAULTS)
    for key, value in options.items():
        if key in allowed and value in [v for _, v in allowed[key]]:
            clean[key] = value
        elif key in limits and type(value) is int and 0 <= value <= limits[key]:
            clean[key] = value
        elif key == "fill_gaps" and type(value) is bool:
            clean[key] = value
    return clean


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


def plan_titles(groups, times, base, fps, lead, floor=0, hold=0, max_fill=0):
    """Wylicza początek i koniec każdego tytułu oraz klatkę wejścia każdego słowa.

    floor to początek dźwięku: tytuły nie wystają przed niego mimo wyprzedzenia.
    hold to liczba klatek, po których nowe słowo jest widoczne. O tyle później
    następuje zamiana napisów, żeby między nimi ekran nie był pusty. Pierwsze
    słowo ma wtedy animację już w toku (klatka wejścia leży przed tytułem).
    max_fill to najdłuższa przerwa między napisami (w klatkach), przez którą
    poprzedni napis zostaje na ekranie.
    """
    i = 0
    for g in groups:
        g["frames"] = [int(math.floor(base + t * fps + 0.5)) - lead for t in times[i:i + len(g["words"])]]
        i += len(g["words"])
    previous = None
    for n, g in enumerate(groups):
        first = g["frames"][0]
        # Napisy stykające się na osi mają się stykać zawsze, także po korekcie.
        joined = previous is not None and (
            g["start"] - previous["end"] <= max(2, max_fill) or first <= previous["end"])
        g["in"] = max(first, floor)
        if joined:
            following = groups[n + 1]["frames"][0] if n + 1 < len(groups) else g["end"]
            g["in"] = max(g["in"] + min(hold, max(0, following - first) // 2), previous["in"] + 1)
        else:
            g["frames"] = [max(f, g["in"]) for f in g["frames"]]
        if previous is not None:
            previous["out"] = g["in"] if joined else max(previous["end"], previous["in"] + 1)
        previous = g
    previous["out"] = max(previous["end"], previous["in"] + 1)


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


def analyse(timeline, subtitle_track, audio_track, options, hold, log):
    speech = listen(timeline, subtitle_track, audio_track, options["language"], log)
    base, end, groups = speech["base"], speech["end"], speech["groups"]
    sound = min(c.GetStart() for c in timeline.GetItemListInTrack("audio", audio_track)
                if c.GetEnd() > base and c.GetStart() < end)
    split_important(groups, options["important"])
    plan_titles(groups, speech["times"], base, speech["fps"], options["lead"],
                max(sound, timeline.GetStartFrame()), hold,
                options["max_fill"] if options["fill_gaps"] else 0)
    restyle(groups, options["case"], options["punctuation"])
    return groups, speech["guessed"]


def free_track(timeline):
    """Najniższa pusta ścieżka wideo, nad którą też nic nie leży, albo None."""
    free = None
    for track in range(timeline.GetTrackCount("video"), 0, -1):
        if timeline.GetItemListInTrack("video", track) or timeline.GetIsTrackLocked("video", track):
            break
        free = track
    return free


def read_style(style):
    """Zapis kompozycji tytułu-wzoru i nazwy krzywych, które animują jego słowa."""
    splines = follower_splines(find_follower(style.GetFusionCompByIndex(1)))
    if not splines:
        raise CaptionError("Wybrany tytuł nie ma animacji w modyfikatorze Follower.")
    folder = tempfile.mkdtemp(prefix="lepsze-snap-captions-")
    try:
        path = os.path.join(folder, "styl.comp")
        if not style.ExportFusionComp(path, 1):
            raise CaptionError("Nie udało się odczytać stylu tytułu.")
        with open(path, encoding="utf-8") as f:
            return f.read(), splines
    finally:
        shutil.rmtree(folder, ignore_errors=True)


def build(timeline, template, splines, groups, log):
    folder = tempfile.mkdtemp(prefix="lepsze-snap-captions-")
    playhead = timeline.GetCurrentTimecode()
    made, track, old_name = [], free_track(timeline), None
    try:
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
            words = [(char, frame - g["in"]) for (char, _), frame in zip(g["words"], g["frames"])]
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
    return track, made


def make_editable(project, timeline, track, titles, log):
    """Przywraca edycję tytułów w Inspectorze.

    Po ImportFusionComp Resolve gubi powiązanie tytułu z Inspectorem i pokazuje pusty
    panel. Spakowanie tytułów do klipu złożonego i rozpakowanie go w miejscu tworzy
    je od nowa z tych samych danych.
    """
    def state():
        return [(i.GetStart(), i.GetEnd()) for i in timeline.GetItemListInTrack("video", track) or []]

    before = state()
    wanted = {t.GetUniqueId() for t in titles}
    # Klip złożony zajmuje całe miejsce od pierwszego do ostatniego tytułu. Gdyby leżało
    # tam coś jeszcze, Resolve odłożyłby go na inną ścieżkę, stąd osobne grupy.
    runs = [[]]
    for item in sorted(timeline.GetItemListInTrack("video", track) or [], key=lambda i: i.GetStart()):
        if item.GetUniqueId() in wanted:
            runs[-1].append(item)
        elif runs[-1]:
            runs.append([])
    log("Odświeżam napisy w Inspectorze…")
    for run in filter(None, runs):
        pack = timeline.CreateCompoundClip(run, {"name": NAME + " (tymczasowe)"})
        if not pack:
            return False
        source = pack.GetMediaPoolItem()
        if not pack.DecomposeInPlace():
            raise CaptionError("Resolve nie rozpakował napisów. Kliknij klip „%s (tymczasowe)” prawym "
                               "przyciskiem i wybierz Decompose in Place." % NAME)
        if source:
            project.GetMediaPool().DeleteClips([source])
    if state() != before:
        raise CaptionError("Resolve odłożył napisy w inne miejsce. Cofnij zmiany (Cmd+Z).")
    return True


def generate(project, timeline, style, subtitle_track=1, audio_track=1, options=None, log=print):
    options = clean_options(options or {})
    started = time.time()
    template, splines = read_style(style)
    hold = frames_until_visible(template, splines)
    if options["stop_motion"] != "none":
        template = add_stop_motion(template, *stop_motion_settings(options["stop_motion"], timeline_fps(timeline)))
    groups, guessed = analyse(timeline, subtitle_track, audio_track, options, hold, log)
    track, titles = build(timeline, template, splines, groups, log)
    captions = [{"item": i, "track": track, "text": g["raw"], "pair": g.get("pair")} for i, g in zip(titles, groups)]
    arrange(timeline, captions, options["important"], log)
    editable = refresh_titles(project, timeline, captions, log)
    timeline.SetTrackEnable("subtitle", subtitle_track, False)
    message = "Gotowe: %d napisów w %d s." % (len(groups), time.time() - started)
    if guessed:
        message += " Czas %d słów oszacowałem, bo Whisper usłyszał je inaczej." % guessed
    if not editable:
        message += " Inspector pokaże ich ustawienia dopiero po ponownym otwarciu projektu."
    log(message)
    return groups


# ------------------------------------------------------ wygląd wielu napisów

def entries(block, pattern):
    """{nazwa: (początek, koniec)} wpisów pasujących do wzorca na najwyższym poziomie bloku."""
    found, at = {}, 1
    for m in re.finditer(r'(?:\["([^"]+)"\]|(\w+)) = %s \{' % pattern, block):
        if m.start() >= at:
            at = block_end(block, m.end() - 1)
            found[m.group(1) or m.group(2)] = (m.start(), at)
    return found


def tools_block(comp_text):
    m = re.search(r"(?m)^\s*Tools = (?:ordered\(\) )?\{", comp_text)
    if not m:
        raise CaptionError("Nie udało się odczytać budowy napisu.")
    return m.end() - 1, block_end(comp_text, m.end() - 1)


def replace_entries(block, pattern, names, other):
    """Podmienia w bloku wpisy o podanych nazwach na wpisy z drugiego bloku."""
    mine, theirs = entries(block, pattern), entries(other, pattern)
    if any(n not in mine or n not in theirs for n in names):
        raise CaptionError("Ten napis ma inną animację niż pozostałe. Przenoszenie działa "
                           "między napisami wygenerowanymi z tego samego stylu.")
    for name in sorted(names, key=lambda n: mine[n], reverse=True):
        (a, b), (c, d) = mine[name], theirs[name]
        block = block[:a] + other[c:d] + block[b:]
    return block


def dress(look, own, follower, splines):
    """Kompozycja napisu look (wygląd i efekty) z tekstem i czasem słów napisu own."""
    a, b = tools_block(look)
    c, d = tools_block(own)
    theirs = own[c:d]
    tools = replace_entries(look[a:b], r"BezierSpline", splines, theirs)
    kind = "StyledTextFollower"
    mine, other = entries(tools, kind), entries(theirs, kind)
    if follower not in mine or follower not in other:
        raise CaptionError("Nie znalazłem animacji słów w jednym z napisów.")
    (e, f), (g, h) = mine[follower], other[follower]

    def inputs(block):
        m = re.search(r"Inputs = \{", block)
        return m.end() - 1, block_end(block, m.end() - 1)

    old, new = tools[e:f], theirs[g:h]
    (i, j), (k, l) = inputs(old), inputs(new)
    old = old[:i] + replace_entries(old[i:j], "Input", ["Text", "Delay"], new[k:l]) + old[j:]
    result = look[:a] + tools[:e] + old + tools[f:] + look[b:]
    for name in ("RenderRange", "GlobalRange"):
        line = re.search(r"(?m)^\s*%s = \{[^}]*\}" % name, own)
        if line:
            result = re.sub(r"(?m)^\s*%s = \{[^}]*\}" % name, lambda m: line.group(0), result, count=1)
    return result


def generated(item):
    if not item.GetFusionCompCount():
        return False
    follower = find_follower(item.GetFusionCompByIndex(1))
    return bool(follower and (follower.GetInput("Delay") or 0) >= MIN_ZONE)


def caption_at_playhead(timeline):
    now = timeline.GetCurrentTimecode()
    for track in range(timeline.GetTrackCount("video"), 0, -1):
        for item in timeline.GetItemListInTrack("video", track) or []:
            inside = frame_to_timecode(item.GetStart(), timeline) <= now < frame_to_timecode(item.GetEnd(), timeline)
            if inside and generated(item):
                return track, item
    raise CaptionError("Ustaw głowicę na napisie, którego wygląd chcesz przenieść na pozostałe.")


def refresh_titles(project, timeline, captions, log):
    """make_editable dla napisów leżących na różnych ścieżkach."""
    done = True
    for track in sorted({c["track"] for c in captions}):
        done = make_editable(project, timeline, track, [c["item"] for c in captions if c["track"] == track], log) and done
    return done


def generated_captions(timeline):
    """Napisy utworzone przez skrypt, ze wszystkich niezablokowanych ścieżek, w kolejności na osi."""
    found = []
    for track in range(1, timeline.GetTrackCount("video") + 1):
        if not timeline.GetIsTrackLocked("video", track):
            found += [{"item": i, "track": track} for i in timeline.GetItemListInTrack("video", track) or []
                      if generated(i)]
    return sorted(found, key=lambda c: c["item"].GetStart())


def export_comp(item, folder):
    path = os.path.join(folder, "napis.comp")
    if not item.ExportFusionComp(path, 1):
        raise CaptionError("Nie udało się odczytać napisu.")
    with open(path, encoding="utf-8") as f:
        return f.read()


def replace_comp(item, text, folder):
    """Podmienia kompozycję tytułu. Potem trzeba wywołać make_editable."""
    path = os.path.join(folder, "nowy.comp")
    with open(path, "w", encoding="utf-8") as f:
        f.write(text)
    before = item.GetFusionCompNameList()
    if not item.ImportFusionComp(path):
        raise CaptionError("Resolve przerwał zmianę napisów. Cofnij zmiany (Cmd+Z).")
    if item.GetFusionCompCount() > 1:
        for name in before:
            item.DeleteFusionCompByName(name)


def copy_look(project, timeline, log=print):
    """Przenosi wygląd i efekty Fusion z napisu pod głowicą na wszystkie inne napisy."""
    track, source = caption_at_playhead(timeline)
    if timeline.GetIsTrackLocked("video", track):
        raise CaptionError("Ścieżka V%d jest zablokowana." % track)
    captions = generated_captions(timeline)
    others = [c for c in captions if c["item"].GetUniqueId() != source.GetUniqueId()]
    if not others:
        raise CaptionError("Na osi nie ma innych napisów.")
    playhead = timeline.GetCurrentTimecode()
    folder = tempfile.mkdtemp(prefix="lepsze-snap-captions-")
    try:
        follower = find_follower(source.GetFusionCompByIndex(1))
        splines = follower_splines(follower)
        look = remove_moves(export_comp(source, folder), ours_only=True)
        # Najpierw wszystkie zapisy, żeby błąd nie zostawił połowy napisów zmienionej.
        texts = []
        for c in others:
            own = export_comp(c["item"], folder)
            text, move = dress(look, own, follower.Name, splines), read_move(own)
            texts.append(add_move(text, *move) if move else text)
        for n, (c, text) in enumerate(zip(others, texts)):
            log("Zmieniam napis %d z %d…" % (n + 1, len(others)))
            replace_comp(c["item"], text, folder)
        editable = refresh_titles(project, timeline, captions, log)
    finally:
        shutil.rmtree(folder, ignore_errors=True)
        timeline.SetCurrentTimecode(playhead)
    log("Gotowe: przeniosłem wygląd i efekty na %d napisów.%s" % (
        len(others), "" if editable else " Inspector pokaże ich ustawienia po ponownym otwarciu projektu."))
    return len(others)


# --------------------------------------------------- ważne zdania w dwóch liniach

MOVE, MOVE_PATH, MOVE_CURVE = "UkladRuch", "UkladSciezka", "UkladSciezkaDisplacement"
LINE_HEIGHT = 0.58  # odstęp linii w stosunku do Size * szerokość kadru
MOVE_TIME = 8 / 30.0  # sekundy
MOVE_AHEAD = 4  # klatki; górna linia robi miejsce, zanim pojawi się dolna


def ends_with(text, marks):
    return text.rstrip("\"'”’»)] \n").endswith(marks)


def ends_sentence(texts, i):
    if i + 1 == len(texts) or ends_with(texts[i], ("!", "?", "…")):
        return True
    # „np.” albo „ul.” nie kończą zdania, jeśli dalej jest mała litera.
    following = texts[i + 1].lstrip("„\"'( ")[:1]
    return ends_with(texts[i], (".",)) and not following.islower()


def ends_clause(texts, i):
    return ends_sentence(texts, i) or ends_with(texts[i], (",", ";", ":", "–", "—"))


def split_important(groups, mode):
    """Dzieli długi ważny napis na dwa, żeby każda linia mogła wjechać osobno."""
    if mode == "none":
        return
    texts = [g["text"] for g in groups]
    for i in range(len(groups) - 1, -1, -1):
        g = groups[i]
        opening = i == 0 and ends_clause(texts, 0) and len(g["words"]) >= 3
        closing = mode == "auto" and ends_sentence(texts, i)
        cuts = [k for k in range(1, len(g["words"])) if "\n" in g["text"][g["words"][k - 1][0]:g["words"][k][0]]]
        if not (opening or (cuts and (i == 0 or closing))) or len(cuts) > 1:
            continue
        # Bez podziału na linijki tniemy tam, gdzie obie połowy są najbardziej równe.
        cut = g["words"][cuts[0]][0] if cuts else min(
            (w[0] for w in g["words"][1:]), key=lambda at: abs(2 * at - len(g["text"])))
        middle = g["start"] + max(1, (g["end"] - g["start"]) * cut // len(g["text"]))
        parts = []
        for text, start, end in ((g["text"][:cut], g["start"], middle), (g["text"][cut:], middle, g["end"])):
            text = text.strip()
            parts.append({"text": text, "words": split_words(text), "start": start, "end": end})
        if sum(len(p["words"]) for p in parts) == len(g["words"]):
            parts[0]["pair"] = True
            groups[i:i + 1] = parts


def important_pairs(captions, mode):
    """Numery (i, i + 1) napisów, które mają stać razem na ekranie."""
    texts = [c["text"] for c in captions]
    wanted = [i for i, c in enumerate(captions) if c.get("pair")]
    if mode != "none" and len(texts) > 1 and not ends_clause(texts, 0):
        wanted.append(0)
    if mode == "auto":
        wanted += [i - 1 for i in range(1, len(texts)) if ends_sentence(texts, i) and not ends_clause(texts, i - 1)]
    pairs, used = [], set()
    for i in wanted:
        if i + 1 < len(texts) and not {i, i + 1} & used and "\n" not in texts[i] + texts[i + 1]:
            pairs.append((i, i + 1))
            used |= {i, i + 1}
    return sorted(pairs)


def tool_source(block, name):
    """Nazwa narzędzia podłączonego do wejścia o podanej nazwie."""
    m = re.search(r'\b%s = Input \{\s*SourceOp = "([^"]+)"' % name, block)
    return m.group(1) if m else None


def remove_moves(comp_text, ours_only=False):
    """Usuwa węzły Transform z animowaną pozycją i łączy ich sąsiadów. ours_only: tylko dodane przez skrypt."""
    for name in list(entries(comp_text[slice(*tools_block(comp_text))], "Transform")):
        if ours_only and name != MOVE:
            continue
        a, b = tools_block(comp_text)
        tools = comp_text[a:b]
        found = entries(tools, r"[\w.]+")
        block = tools[slice(*found[name])]
        path, source = tool_source(block, "Center"), tool_source(block, "Input")
        if path not in found or not source:
            continue
        doomed = [name, path] + re.findall(r'SourceOp = "([^"]+)"', tools[slice(*found[path])])
        for x in sorted({d for d in doomed if d in found}, key=lambda d: found[d], reverse=True):
            c, d = found[x]
            tools = tools[:c] + re.sub(r"^\s*,", "", tools[d:])
        tools = tools.replace('SourceOp = "%s"' % name, 'SourceOp = "%s"' % source)
        comp_text = comp_text[:a] + tools + comp_text[b:]
    return comp_text


def before_output(comp_text, last, tools_text):
    """Wpina węzły tuż przed MediaOut. tools_text(źródło) zwraca ich zapis, last to ostatni z nich."""
    a, b = tools_block(comp_text)
    tools = comp_text[a:b]
    outputs = [span for name, span in entries(tools, r"[\w.]+").items() if name.startswith("MediaOut")]
    source = tool_source(tools[slice(*outputs[0])], "Input") if outputs else None
    if not source:
        raise CaptionError("Nie znalazłem wyjścia MediaOut w jednym z napisów.")
    c, d = outputs[0]
    output = tools[c:d].replace('SourceOp = "%s"' % source, 'SourceOp = "%s"' % last, 1)
    return comp_text[:a] + "{" + tools_text(source) + tools[1:c] + output + tools[d:] + comp_text[b:]


def add_move(comp_text, shift, start, length):
    """Dodaje przed wyjściem Transform, który przesuwa napis w pionie o shift (część wysokości kadru)."""
    third = shift / 3.0
    stop = read_stop_motion(comp_text)  # poklatkowość ma obejmować także ten ruch, więc zostaje na końcu
    comp_text = before_output(remove_stop_motion(comp_text), MOVE, lambda source: """
		%s = Transform {
			Inputs = {
				Center = Input { SourceOp = "%s", Source = "Position", },
				Input = Input { SourceOp = "%s", Source = "Output", }
			},
			ViewInfo = OperatorInfo { Pos = { 275, 115.5 } },
		},
		%s = PolyPath {
			DrawMode = "InsertAndModify",
			Inputs = {
				Displacement = Input { SourceOp = "%s", Source = "Value", },
				PolyLine = Input {
					Value = Polyline {
						Points = {
							{ Linear = true, LockY = true, X = 0, Y = 0, RX = 0, RY = %.10g },
							{ Linear = true, LockY = true, X = 0, Y = %.10g, LX = 0, LY = %.10g }
						}
					},
				}
			},
		},
		%s = BezierSpline {
			SplineColor = { Red = 255, Green = 0, Blue = 255 },
			KeyFrames = {
				[%.10g] = { 0, RH = { %.10g, 0 }, Flags = { LockedY = true } },
				[%.10g] = { 1, LH = { %.10g, 1.004 }, Flags = { LockedY = true } }
			}
		},""" % (MOVE, MOVE_PATH, source, MOVE_PATH, MOVE_CURVE, third, shift, -third, MOVE_CURVE,
                start, start + 0.285 * length, start + length, start - 0.255 * length))
    return add_stop_motion(comp_text, *stop) if stop else comp_text


# ------------------------------------------------------------- stop motion

HOLD, JITTER = "StopKlatki", "StopDrganie"
# klatki obrazu na sekundę, drganie (część kadru), przechył (stopnie)
STOP_STRENGTH = {"soft": (15, 0.0008, 0.3), "classic": (10, 0.0012, 0.5), "strong": (7.5, 0.003, 1.5)}


def add_stop_motion(comp_text, step, shake, tilt):
    """Obraz stoi przez step klatek, a przy każdym przeskoku lekko drga i się przechyla."""
    # Pokazujemy środek każdego odcinka, żeby słowa średnio się nie spóźniały.
    held = "min(floor(time/%d)*%d+%d, comp.RenderEnd)" % (step, step, (step - 1) // 2)
    beat = "floor(time/%d)" % step
    center = "Point(0.5+%.10g*sin(%s*2.4), 0.5+%.10g*sin(%s*3.7+1))" % (shake, beat, shake, beat)
    return before_output(remove_stop_motion(comp_text), JITTER, lambda source: """
		%s = TimeStretcher {
			Inputs = {
				SourceTime = Input { Value = 0, Expression = "%s", },
				InterpolateBetweenFrames = Input { Value = 0, },
				Input = Input { SourceOp = "%s", Source = "Output", }
			},
			ViewInfo = OperatorInfo { Pos = { 275, 148.5 } },
		},
		%s = Transform {
			Inputs = {
				Center = Input { Value = { 0.5, 0.5 }, Expression = "%s", },
				Angle = Input { Value = 0, Expression = "%.10g*sin(%s*4.4+2)", },
				Input = Input { SourceOp = "%s", Source = "Output", }
			},
			ViewInfo = OperatorInfo { Pos = { 275, 181.5 } },
		},""" % (HOLD, held, source, JITTER, center, tilt, beat, HOLD))


def read_stop_motion(comp_text):
    """(step, shake, tilt) efektu dodanego przez skrypt albo None."""
    tools = comp_text[slice(*tools_block(comp_text))]
    found = entries(tools, r"[\w.]+")
    if HOLD not in found or JITTER not in found:
        return None
    step = re.search(r"floor\(time/(\d+)\)", tools[slice(*found[HOLD])])
    jitter = tools[slice(*found[JITTER])]
    shake = re.search(r"Point\(0\.5\+(%s)\*" % NUM, jitter)
    tilt = re.search(r'Expression = "(%s)\*sin' % NUM, jitter)
    if not (step and shake and tilt):
        return None
    return int(step.group(1)), float(shake.group(1)), float(tilt.group(1))


def remove_stop_motion(comp_text):
    for name in (JITTER, HOLD):
        a, b = tools_block(comp_text)
        tools = comp_text[a:b]
        found = entries(tools, r"[\w.]+")
        source = tool_source(tools[slice(*found[name])], "Input") if name in found else None
        if source:
            c, d = found[name]
            tools = tools[:c] + re.sub(r"^\s*,", "", tools[d:])
            comp_text = comp_text[:a] + tools.replace('SourceOp = "%s"' % name, 'SourceOp = "%s"' % source) + comp_text[b:]
    return comp_text


def stop_motion_settings(mode, fps):
    rate, shake, tilt = STOP_STRENGTH[mode]
    return max(2, int(round(fps / rate))), shake, tilt


def selected_titles(timeline):
    """Zaznaczone tytuły Text+, także wzorcowe."""
    found = []
    for item in timeline.GetSelectedClips() or []:
        kind, track = (item.GetTrackTypeAndIndex() or [None, 0])[:2]
        if kind == "video" and item.GetFusionCompCount() and item.GetFusionCompByIndex(1).GetToolList(False, "TextPlus"):
            found.append({"item": item, "track": track})
    return found


def stop_motion_existing(project, timeline, mode, log=print):
    """Ustawia stop motion w zaznaczonych tytułach, a bez zaznaczenia we wszystkich napisach."""
    captions = selected_titles(timeline) or generated_captions(timeline)
    if not captions:
        raise CaptionError("Zaznacz tytuł Text+ albo wygeneruj najpierw napisy.")
    if any(timeline.GetIsTrackLocked("video", c["track"]) for c in captions):
        raise CaptionError("Ścieżka z zaznaczonym tytułem jest zablokowana.")
    fps, playhead = timeline_fps(timeline), timeline.GetCurrentTimecode()
    folder = tempfile.mkdtemp(prefix="lepsze-snap-captions-")
    try:
        jobs = []
        for c in captions:
            old = export_comp(c["item"], folder)
            new = remove_stop_motion(old)
            if mode != "none":
                new = add_stop_motion(new, *stop_motion_settings(mode, fps))
            if new != old:
                jobs.append((c, new))
        for n, (c, text) in enumerate(jobs):
            log("Zmieniam napis %d z %d…" % (n + 1, len(jobs)))
            replace_comp(c["item"], text, folder)
        editable = refresh_titles(project, timeline, [c for c, _ in jobs], log)
    finally:
        shutil.rmtree(folder, ignore_errors=True)
        timeline.SetCurrentTimecode(playhead)
    what = "wyłączyłem stop motion w" if mode == "none" else "dodałem stop motion do"
    log("Gotowe: %s %d napisów.%s" % (
        what, len(jobs), "" if editable else " Inspector pokaże ich ustawienia po ponownym otwarciu projektu."))
    return len(jobs)


def read_move(comp_text):
    """(shift, start, length) ruchu dodanego przez add_move albo None."""
    found = entries(comp_text[slice(*tools_block(comp_text))], r"[\w.]+")
    tools = comp_text[slice(*tools_block(comp_text))]
    # Po połączeniach, bo Resolve sam zmienia nazwy ścieżek i krzywych.
    path = tool_source(tools[slice(*found[MOVE])], "Center") if MOVE in found else None
    curve = tool_source(tools[slice(*found[path])], "Displacement") if path in found else None
    if curve not in found:
        return None
    ys = re.findall(r"\bY = (%s)" % NUM, tools[slice(*found[path])])
    keys = read_keys(spline_block(comp_text, curve)[2])
    return float(ys[-1]), keys[0][0], keys[-1][0] - keys[0][0]


def line_height(comp_text, width, height):
    """Wysokość jednej linii tekstu jako część wysokości kadru."""
    a, b = tools_block(comp_text)
    tools = comp_text[a:b]
    for name, (c, d) in entries(tools, "TextPlus").items():
        if tool_source(tools[c:d], "StyledText") and not re.match(r"\w+ = TextPlus \{\s*SourceOp", tools[c:d]):
            m = re.search(r"\bSize = Input \{ Value = (%s)" % NUM, tools[c:d])
            return LINE_HEIGHT * float(m.group(1) if m else 0.08) * width / height
    return LINE_HEIGHT * 0.08 * width / height


def upper_track(timeline, above, start, end):
    """Najniższa ścieżka nad podaną, wolna między klatkami start i end. W razie potrzeby nowa."""
    for track in range(above + 1, timeline.GetTrackCount("video") + 1):
        busy = any(i.GetStart() < end and i.GetEnd() > start for i in timeline.GetItemListInTrack("video", track) or [])
        if not busy and not timeline.GetIsTrackLocked("video", track):
            return track
    if not timeline.AddTrack("video"):
        raise CaptionError("Nie udało się dodać ścieżki wideo.")
    track = timeline.GetTrackCount("video")
    timeline.SetTrackName("video", track, NAME)
    return track


def arrange(timeline, captions, mode, log):
    """Ustawia ważne pary napisów razem na ekranie: pierwszy odjeżdża w górę, drugi w dół.

    Zwraca zmienione napisy. Ich tekst, czas słów i wygląd się nie zmieniają.
    """
    fps = timeline_fps(timeline)
    width, height = (float(timeline.GetSetting("timelineResolution" + side)) for side in ("Width", "Height"))
    folder = tempfile.mkdtemp(prefix="lepsze-snap-captions-")
    changed = []
    try:
        jobs = []
        for i, j in important_pairs(captions, mode):
            top, bottom = captions[i], captions[j]
            a, b = top["item"], bottom["item"]
            # Para musi się stykać, chyba że już stoi razem na dwóch ścieżkach.
            together = top["track"] != bottom["track"] and a.GetStart() < b.GetStart() < a.GetEnd() <= b.GetEnd()
            if abs(b.GetStart() - a.GetEnd()) > 2 and not together:
                continue
            texts = [remove_moves(export_comp(x, folder)) for x in (a, b)]
            shift = line_height(texts[0], width, height) / 2
            start, length = b.GetStart() - a.GetStart() - MOVE_AHEAD, max(2, round(MOVE_TIME * fps))
            jobs.append((top, bottom, add_move(texts[0], shift, start, length), add_move(texts[1], -shift, -MOVE_AHEAD, length)))
        for n, (top, bottom, first, second) in enumerate(jobs):
            log("Układam ważne zdanie %d z %d…" % (n + 1, len(jobs)))
            a, b = top["item"], bottom["item"]
            start, end = b.GetStart(), b.GetEnd()
            if bottom["track"] == top["track"]:
                track = upper_track(timeline, top["track"], start, end)
                if not b.SetPosition({"trackIndex": track, "startFrame": start}):
                    raise CaptionError("Resolve nie przeniósł napisu na wyższą ścieżkę.")
                bottom["track"] = track
            if a.GetEnd() != end:
                a.SetEnd(end)
            if (a.GetEnd(), b.GetStart(), b.GetEnd()) != (end, start, end):
                raise CaptionError("Resolve nie ustawił pary napisów. Cofnij zmiany (Cmd+Z).")
            replace_comp(a, first, folder)
            replace_comp(b, second, folder)
            changed += [top, bottom]
    finally:
        shutil.rmtree(folder, ignore_errors=True)
    return changed


def arrange_existing(project, timeline, subtitle_track, mode, log=print):
    """Układa ważne zdania w napisach, które już są na osi."""
    if mode == "none":
        raise CaptionError("Wybierz najpierw, które zdania są ważne.")
    captions = generated_captions(timeline)
    if not captions:
        raise CaptionError("Na osi nie ma napisów wygenerowanych przez ten skrypt.")
    subtitles = timeline.GetItemListInTrack("subtitle", subtitle_track) or []
    for c in captions:
        # Interpunkcję, której brak w tytule, podpowiada transkrypcja z tego samego miejsca.
        start = c["item"].GetStart()
        text = str(find_follower(c["item"].GetFusionCompByIndex(1)).GetInput("Text") or "")
        near = min(subtitles, key=lambda x: abs(x.GetStart() - start)) if subtitles else None
        if near and abs(near.GetStart() - start) <= 15 and not ends_with(text, tuple(".,;:!?…–—")):
            tail = re.search(r"[^\w\s]*$", near.GetName().strip()).group(0)
            text += tail
            if near.GetName()[:1].isupper():
                text = text[:1].upper() + text[1:]
        c["text"] = text
    playhead = timeline.GetCurrentTimecode()
    try:
        changed = arrange(timeline, captions, mode, log)
        editable = refresh_titles(project, timeline, changed, log)
    finally:
        timeline.SetCurrentTimecode(playhead)
    log("Gotowe: ułożyłem %d ważnych zdań.%s" % (
        len(changed) // 2, "" if editable else " Inspector pokaże ich ustawienia po ponownym otwarciu projektu."))
    return len(changed) // 2


# --------------------------------------------------------------------- okno

ACCENT = "#4fd1a5"
HEADING = "font-size: 14px; color: #f0f0f0;"
LINE = "background-color: #17171a; border: none;"
BUTTON = "QPushButton { border: 1px solid #55555c; border-radius: 12px; padding: 5px 12px; }" \
         "QPushButton:hover { border-color: %s; }" % ACCENT
MAIN_BUTTON = "QPushButton { background-color: #1c1c1f; color: %s; border: 1px solid #101012;" \
              " border-radius: 16px; font-size: 15px; font-weight: bold; }" \
              "QPushButton:hover { border-color: %s; }" \
              "QPushButton:disabled { color: #66666c; }" % (ACCENT, ACCENT)
DEFAULT_PRESET = "Domyślny"


class EventLoop:
    """Pętla zdarzeń jednego okna.

    Pętla z Resolve (RunLoop) wywraca się na zdarzeniu z okna, którego nie zna, np.
    pozostawionego przez inny skrypt. Wtedy nowe okno znikało zaraz po otwarciu.
    """
    def __init__(self, ui, disp, window):
        self.ui, self.disp, self.window, self.done = ui, disp, window, False

    def step(self, wait=False):
        event = self.ui.GetEvent(wait)
        if event and "window" in event and event["window"] == self.window:
            self.disp.Dispatch(event)
        return bool(event)

    def flush(self):
        """Obsługuje zaległe zdarzenia w trakcie długiej pracy."""
        while self.step():
            pass

    def run(self):
        while not self.done:
            self.step(True)

    def stop(self, event=None):
        self.done = True


def window_id(prefix):
    """Inny identyfikator przy każdym otwarciu, żeby nie odbierać zdarzeń poprzedniego okna."""
    return "%s%d" % (prefix, time.time() * 1000)


def open_edit_page(resolve, timeline, wait=5.0):
    """Na stronie Fusion Resolve nie podaje pozycji głowicy, więc pracujemy na stronie Edit."""
    if resolve.GetCurrentPage() != "edit":
        resolve.OpenPage("edit")
    until = time.time() + wait
    while not timeline.GetCurrentTimecode():
        if time.time() > until:
            raise CaptionError("Przejdź na stronę Edit i spróbuj ponownie.")
        time.sleep(0.1)


def show_window(resolve, fusion, bmd):
    ui = fusion.UIManager
    disp = bmd.UIDispatcher(ui)
    loop = EventLoop(ui, disp, window_id("LSC"))

    def line():
        return ui.Label({"StyleSheet": LINE, "MinimumSize": [10, 2], "MaximumSize": [5000, 2], "Weight": 0})

    def heading(text):
        return ui.Label({"Text": text, "StyleSheet": HEADING, "Weight": 0})

    def row(label, *widgets):
        name = ui.Label({"Text": label, "Alignment": {"AlignRight": True, "AlignVCenter": True}, "Weight": 0.35})
        return ui.HGroup({"Weight": 0}, [name] + list(widgets))

    def source(combo, refresh):
        return ui.HGroup({"Weight": 0}, [
            ui.ComboBox({"ID": combo, "Weight": 0.92}),
            ui.Button({"ID": refresh, "Text": "↻", "ToolTip": "Odśwież", "MinimumSize": [34, 24], "Weight": 0.08})])

    win = disp.AddWindow({"ID": loop.window, "WindowTitle": NAME, "Geometry": [500, 100, 500, 760]}, [
        ui.VGroup({"Spacing": 9}, [
            ui.Label({"Text": "<span style='color:%s'>Lepsze</span> Snap Captions" % ACCENT,
                      "StyleSheet": "font-size: 24px; color: #ffffff;", "Weight": 0}),
            line(),
            heading("Ścieżka napisów"),
            source("Subs", "RefreshSubs"),
            heading("Styl tekstu (Text+)"),
            source("Style", "RefreshStyle"),
            heading("Głos"),
            ui.HGroup({"Weight": 0}, [ui.ComboBox({"ID": "Audio", "Weight": 0.6}),
                                      ui.ComboBox({"ID": "Lang", "Weight": 0.4})]),
            line(),
            heading("Dostosowanie"),
            row("Preset", ui.ComboBox({"ID": "Preset", "Editable": True, "Weight": 0.4}),
                ui.Button({"ID": "Save", "Text": "Zapisz", "StyleSheet": BUTTON, "Weight": 0.13}),
                ui.Button({"ID": "Delete", "Text": "Usuń", "StyleSheet": BUTTON, "Weight": 0.12})),
            row("Wielkość liter", ui.ComboBox({"ID": "Case", "Weight": 0.65})),
            row("Usuń interpunkcję", ui.ComboBox({"ID": "Punctuation", "Weight": 0.65})),
            row("Wypełniaj przerwy", ui.CheckBox({"ID": "Fill", "Text": "", "Checked": True, "Weight": 0.1}),
                ui.Label({"Text": "Maksymalnie", "Alignment": {"AlignRight": True, "AlignVCenter": True},
                          "Weight": 0.25}),
                ui.SpinBox({"ID": "MaxFill", "Minimum": 0, "Maximum": 600, "Suffix": " kl.", "Weight": 0.3})),
            row("Wyprzedzenie słów",
                ui.SpinBox({"ID": "Lead", "Minimum": 0, "Maximum": 30, "Suffix": " kl.", "Weight": 0.65})),
            row("Ważne zdania", ui.ComboBox({"ID": "Important", "Weight": 0.65,
                                             "ToolTip": "Dwa napisy razem na ekranie, jeden nad drugim"})),
            row("Stop motion", ui.ComboBox({"ID": "Stop", "Weight": 0.65,
                                            "ToolTip": "Ruch przeskakuje co kilka klatek i lekko drga"})),
            line(),
            ui.Label({"ID": "Status", "Text": "", "WordWrap": True, "Weight": 1}),
            ui.Button({"ID": "Go", "Text": "GENERUJ NAPISY", "StyleSheet": MAIN_BUTTON,
                       "MinimumSize": [100, 40], "Default": True, "Weight": 0}),
            ui.Button({"ID": "Arrange", "Text": "Ułóż ważne zdania w obecnych napisach", "StyleSheet": BUTTON,
                       "ToolTip": "Bez generowania od nowa", "Weight": 0}),
            ui.Button({"ID": "StopNow", "Text": "Ustaw stop motion (zaznaczone albo wszystkie)", "StyleSheet": BUTTON,
                       "ToolTip": "„Bez efektu” wyłącza stop motion", "Weight": 0}),
            ui.Button({"ID": "Look", "Text": "Przenieś wygląd i efekty na wszystkie napisy", "StyleSheet": BUTTON,
                       "ToolTip": "Czcionka, kolor i efekty Fusion z napisu pod głowicą", "Weight": 0}),
        ])
    ])
    items = win.GetItems()
    state = {"timeline": None, "styles": []}
    presets = load_presets()
    choices = {"language": ("Lang", LANGUAGES), "case": ("Case", CASES), "punctuation": ("Punctuation", PUNCTUATION),
               "important": ("Important", IMPORTANT), "stop_motion": ("Stop", STOP_MOTION)}

    def log(text):
        items["Status"].Text = text
        win.Update()
        win.Repaint()
        loop.flush()

    def fill_combo(name, labels):
        """Wypełnia listę od nowa i zachowuje wybór, jeśli nadal istnieje."""
        chosen = items[name].CurrentText
        items[name].Clear()
        for label in labels:
            items[name].AddItem(label)
        if chosen in labels:
            items[name].CurrentIndex = labels.index(chosen)

    def refresh(ev=None):
        project = resolve.GetProjectManager().GetCurrentProject()
        state["project"] = project
        timeline = state["timeline"] = project.GetCurrentTimeline() if project else None
        subs, voices, state["styles"] = [], [], []
        if timeline:
            subs = ["%d: %s" % (k, timeline.GetTrackName("subtitle", k))
                    for k in range(1, timeline.GetTrackCount("subtitle") + 1)]
            voices = ["A%d: %s" % (k, timeline.GetTrackName("audio", k))
                      for k in range(1, timeline.GetTrackCount("audio") + 1)]
            state["styles"] = list_styles(timeline)
        fill_combo("Subs", subs)
        fill_combo("Audio", voices)
        fill_combo("Style", [label for label, _ in state["styles"]])
        problem = None
        if not timeline:
            problem = "Najpierw otwórz timeline i kliknij ↻."
        elif not subs:
            problem = "Ten timeline nie ma ścieżki napisów. Zrób transkrypcję i kliknij ↻."
        elif not state["styles"]:
            problem = "Połóż na osi tytuł Text+ z animacją Follower i kliknij ↻. Posłuży za wzór stylu."
        items["Go"].Enabled = problem is None
        items["Status"].Text = problem or "Oś: %s" % timeline.GetName()

    def read_options():
        options = {key: values[items[name].CurrentIndex][1] for key, (name, values) in choices.items()}
        options.update(fill_gaps=bool(items["Fill"].Checked), max_fill=int(items["MaxFill"].Value),
                       lead=int(items["Lead"].Value))
        return options

    def show_options(options):
        for key, (name, values) in choices.items():
            items[name].CurrentIndex = [v for _, v in values].index(options[key])
        items["Fill"].Checked = options["fill_gaps"]
        items["MaxFill"].Value = options["max_fill"]
        items["MaxFill"].Enabled = options["fill_gaps"]
        items["Lead"].Value = options["lead"]

    def list_presets(chosen):
        names = [DEFAULT_PRESET] + sorted(presets)
        items["Preset"].Clear()
        for name in names:
            items["Preset"].AddItem(name)
        items["Preset"].CurrentIndex = names.index(chosen)

    def on_preset(ev):
        name = items["Preset"].CurrentText
        if name == DEFAULT_PRESET or name in presets:
            show_options(presets.get(name, DEFAULTS))

    def store(chosen, message):
        try:
            save_presets(presets)
        except OSError as e:
            message = "Nie udało się zapisać presetów: %s" % e
        list_presets(chosen)
        log(message)

    def on_save(ev):
        name = (items["Preset"].CurrentText or "").strip()
        if not name or name == DEFAULT_PRESET:
            return log("Wpisz w polu Preset własną nazwę i kliknij Zapisz.")
        presets[name] = read_options()
        store(name, "Zapisałem preset „%s”." % name)

    def on_delete(ev):
        name = (items["Preset"].CurrentText or "").strip()
        if name not in presets:
            return log("Wybierz z listy własny preset, który chcesz usunąć.")
        del presets[name]
        store(DEFAULT_PRESET, "Usunąłem preset „%s”." % name)

    def on_fill(ev):
        items["MaxFill"].Enabled = bool(items["Fill"].Checked)

    def work(button, action):
        items[button].Enabled = False
        try:
            action()
        except CaptionError as e:
            log("Nie wyszło: %s" % e)
        except Exception as e:
            log("Nieoczekiwany błąd: %r" % e)
            raise
        finally:
            items[button].Enabled = True

    def on_go(ev):
        def action():
            open_edit_page(resolve, state["timeline"])
            generate(state["project"], state["timeline"], state["styles"][items["Style"].CurrentIndex][1],
                     items["Subs"].CurrentIndex + 1, items["Audio"].CurrentIndex + 1, read_options(), log)
        work("Go", action)

    def on_existing(button, action):
        """Praca na napisach, które już są na bieżącej osi."""
        def run():
            project = resolve.GetProjectManager().GetCurrentProject()
            timeline = project.GetCurrentTimeline() if project else None
            if not timeline:
                raise CaptionError("Najpierw otwórz timeline.")
            open_edit_page(resolve, timeline)
            action(project, timeline)
        return lambda ev: work(button, run)

    for name, values in choices.values():
        fill_combo(name, [label for label, _ in values])
    list_presets(DEFAULT_PRESET)
    show_options(DEFAULTS)
    refresh()

    win.On[loop.window].Close = loop.stop
    win.On.RefreshSubs.Clicked = refresh
    win.On.RefreshStyle.Clicked = refresh
    win.On.Preset.CurrentIndexChanged = on_preset
    win.On.Save.Clicked = on_save
    win.On.Delete.Clicked = on_delete
    win.On.Fill.Clicked = on_fill
    win.On.Go.Clicked = on_go
    win.On.Look.Clicked = on_existing("Look", lambda project, timeline: copy_look(project, timeline, log))
    win.On.StopNow.Clicked = on_existing("StopNow", lambda project, timeline: stop_motion_existing(
        project, timeline, read_options()["stop_motion"], log))
    win.On.Arrange.Clicked = on_existing("Arrange", lambda project, timeline: arrange_existing(
        project, timeline, items["Subs"].CurrentIndex + 1, read_options()["important"], log))
    win.Show()
    loop.run()
    win.Hide()


if __name__ == "__main__":
    show_window(resolve, fusion, bmd)  # noqa: F821 - zmienne podaje Resolve
