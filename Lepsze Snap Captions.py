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
DEFAULTS = {"language": "pl", "lead": 4, "case": "none", "punctuation": "none",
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
            lines.append(hold % (max(keys[-1][0] + offset, -zone * char + length) + 2, keys[-1][1]))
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
    allowed = {"language": LANGUAGES, "case": CASES, "punctuation": PUNCTUATION}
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
    groups, guessed = analyse(timeline, subtitle_track, audio_track, options, hold, log)
    track, titles = build(timeline, template, splines, groups, log)
    editable = make_editable(project, timeline, track, titles, log)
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


def copy_look(project, timeline, log=print):
    """Przenosi wygląd i efekty Fusion z napisu pod głowicą na resztę napisów z tej ścieżki."""
    track, source = caption_at_playhead(timeline)
    if timeline.GetIsTrackLocked("video", track):
        raise CaptionError("Ścieżka V%d jest zablokowana." % track)
    others = [i for i in timeline.GetItemListInTrack("video", track)
              if i.GetUniqueId() != source.GetUniqueId() and generated(i)]
    if not others:
        raise CaptionError("Na tej ścieżce nie ma innych napisów.")
    playhead = timeline.GetCurrentTimecode()
    folder = tempfile.mkdtemp(prefix="lepsze-snap-captions-")

    def read(item):
        path = os.path.join(folder, "napis.comp")
        if not item.ExportFusionComp(path, 1):
            raise CaptionError("Nie udało się odczytać napisu.")
        with open(path, encoding="utf-8") as f:
            return f.read()

    try:
        follower = find_follower(source.GetFusionCompByIndex(1))
        splines, look = follower_splines(follower), read(source)
        # Najpierw wszystkie zapisy, żeby błąd nie zostawił połowy napisów zmienionej.
        paths = []
        for n, item in enumerate(others):
            paths.append(os.path.join(folder, "nowy%d.comp" % n))
            with open(paths[-1], "w", encoding="utf-8") as f:
                f.write(dress(look, read(item), follower.Name, splines))
        for n, (item, path) in enumerate(zip(others, paths)):
            log("Zmieniam napis %d z %d…" % (n + 1, len(others)))
            before = item.GetFusionCompNameList()
            if not item.ImportFusionComp(path):
                raise CaptionError("Resolve przerwał na napisie %d z %d. Cofnij zmiany (Cmd+Z)." % (n + 1, len(others)))
            if item.GetFusionCompCount() > 1:
                for name in before:
                    item.DeleteFusionCompByName(name)
        editable = make_editable(project, timeline, track, [source] + others, log)
    finally:
        shutil.rmtree(folder, ignore_errors=True)
        timeline.SetCurrentTimecode(playhead)
    log("Gotowe: przeniosłem wygląd i efekty na %d napisów.%s" % (
        len(others), "" if editable else " Inspector pokaże ich ustawienia po ponownym otwarciu projektu."))
    return len(others)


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

    win = disp.AddWindow({"ID": loop.window, "WindowTitle": NAME, "Geometry": [500, 160, 500, 620]}, [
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
            line(),
            ui.Label({"ID": "Status", "Text": "", "WordWrap": True, "Weight": 1}),
            ui.Button({"ID": "Go", "Text": "GENERUJ NAPISY", "StyleSheet": MAIN_BUTTON,
                       "MinimumSize": [100, 40], "Default": True, "Weight": 0}),
            ui.Button({"ID": "Look", "Text": "Przenieś wygląd i efekty na wszystkie napisy", "StyleSheet": BUTTON,
                       "ToolTip": "Czcionka, kolor i efekty Fusion z napisu pod głowicą", "Weight": 0}),
        ])
    ])
    items = win.GetItems()
    state = {"timeline": None, "styles": []}
    presets = load_presets()
    choices = {"language": ("Lang", LANGUAGES), "case": ("Case", CASES), "punctuation": ("Punctuation", PUNCTUATION)}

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

    def on_look(ev):
        def action():
            project = resolve.GetProjectManager().GetCurrentProject()
            timeline = project.GetCurrentTimeline() if project else None
            if not timeline:
                raise CaptionError("Najpierw otwórz timeline.")
            open_edit_page(resolve, timeline)
            copy_look(project, timeline, log)
        work("Look", action)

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
    win.On.Look.Clicked = on_look
    win.Show()
    loop.run()
    win.Hide()


if __name__ == "__main__":
    show_window(resolve, fusion, bmd)  # noqa: F821 - zmienne podaje Resolve
