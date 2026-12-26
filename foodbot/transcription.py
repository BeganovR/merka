import asyncio
import io
import math
import re
import subprocess
import wave
from decimal import Decimal
from difflib import SequenceMatcher

_SAMPLE_RATE = 16000
_SHORT_REVIEW_SECONDS = 12
_SHORT_REVIEW_LIMIT = 2
_SHORT_REVIEW_TIMEOUT = 8
_WORDS = re.compile(r"\d+(?:[.,]\d+)?|[^\W\d_]+", re.U)
_SPOKEN = {
    "ноль": 0, "нуль": 0, "один": 1, "одна": 1, "одну": 1, "два": 2, "две": 2, "три": 3,
    "четыре": 4, "пять": 5, "шесть": 6, "семь": 7, "восемь": 8, "девять": 9, "десять": 10,
    "сто": 100, "двести": 200, "триста": 300, "четыреста": 400, "пятьсот": 500,
    "половина": Decimal("0.5"), "половину": Decimal("0.5"), "полтора": Decimal("1.5"),
}
_FIELD_WORDS = {
    "grams": r"г|грамм(?:а|ов|ами)?",
    "kilograms": r"кг|килограмм(?:а|ов)?",
    "milliliters": r"мл|миллилитр(?:а|ов)?",
    "liters": r"л|литр(?:а|ов)?",
    "pieces": r"шт|штук[аиу]?",
    "energy": r"ккал|калорийность|(?:кило)?калори(?:я|и|й)",
    "protein": r"бел(?:ок|к[аи]|ков)",
    "fat": r"жир(?:а|ы|ов)?",
    "carbs": r"углевод(?:а|ы|ов)?",
}
_MACROS = ("protein", "fat", "carbs")
_MEASURES = ("grams", "kilograms", "milliliters", "liters", "pieces")
_PORTION_VERB = re.compile(r"\b(?:выпил[аи]?|отпил[аи]?|съел[аи]?|доел[аи]?|взвесил[аи]?)\b", re.I)


def uncertain_segment(segment):
    avg, silence, compression = (segment.get(key) for key in ("avg_logprob", "no_speech_prob", "compression_ratio"))
    return (isinstance(avg, (float, int)) and avg < -.5
            or isinstance(silence, (float, int)) and silence > .6
            or isinstance(compression, (float, int)) and compression > 2.4)


def _number(word):
    return Decimal(word.replace(",", ".")) if word[0].isdecimal() else _SPOKEN.get(word.casefold())


def _field(word):
    return next((field for field, pattern in _FIELD_WORDS.items() if re.fullmatch(pattern, word, re.I)), None)


def _numeric_tokens(text):
    words = list(_WORDS.finditer(text))
    numbers = []
    for index, word in enumerate(words):
        amount = _number(word[0])
        if amount is None:
            continue
        following = words[index + 1] if index + 1 < len(words) else None
        before = words[index - 1] if index else None
        follows = following and not re.search(r"[.!?;\n]", text[word.end():following.start()])
        follows_field = _field(following[0]) if follows else None
        if follows_field == "grams" and index + 2 < len(words):
            nutrient = words[index + 2]
            if text[following.end():nutrient.start()].isspace() and (macro := _field(nutrient[0])) in _MACROS:
                follows_field = macro
        before_field = (_field(before[0]) if before and
                        re.fullmatch(r"[\s:=—–-]+", text[before.end():word.start()]) else None)
        leading_label = before_field in (*_MACROS, "energy") and (
            before[0].casefold() in {"белки", "белок", "жиры", "жир", "углеводы", "калорийность"}
            or re.search(r"[:=]", text[before.end():word.start()])
        )
        if leading_label:
            field = before_field
        else:
            field = follows_field or (before_field if before_field in (*_MACROS, "energy") else None)
        numbers.append((amount, field, following if follows and not field else None))
    return numbers


def same_nutrition_numbers(first, second):
    return ([(amount, field) for amount, field, _ in _numeric_tokens(first)]
            == [(amount, field) for amount, field, _ in _numeric_tokens(second)])


def _near_macro(word):
    if len(word) < 4 or _field(word):
        return frozenset()
    return frozenset(field for field, labels in (
        ("protein", ("белка", "белков")), ("fat", ("жира", "жиров")), ("carbs", ("углеводов", "углевода")))
        if max(SequenceMatcher(None, word.casefold(), label, autojunk=False).ratio() for label in labels) >= .66)


def _nutrition_review(segment, nearby):
    spoken = str(segment.get("text", ""))
    numeric = _numeric_tokens(spoken)
    fields = {field for _, field, _ in numeric if field}
    errors = {}
    if any(field in _MACROS for _, field, _ in _numeric_tokens(nearby)):
        for i, (_, field, word) in enumerate(numeric):
            if not field and word and (likely := _near_macro(word[0])):
                errors[i] = likely
    mass = [n for n, field, _ in numeric if field == "grams"]
    energy = [n for n, field, _ in numeric if field == "energy"]
    if len(mass) == len(energy) == 1 and mass[0] > 0 and (
            energy[0] > mass[0] * 9 or (mass[0] >= 500 and 0 < energy[0] < mass[0]
                                      and re.search(r"\b(?:пакетик|порци|пачк|упаковк)", nearby, re.I))):
        return numeric, errors, {"grams", "energy"}
    uncertain = uncertain_segment(segment)
    if uncertain and numeric and not fields and _PORTION_VERB.search(spoken):
        fields.add("portion")
    if errors or (uncertain and fields):
        return numeric, errors, fields if uncertain else set()
    return None


def _reconcile_fragment(original, alternative, tokens, errors, review_fields):
    other = _numeric_tokens(alternative)
    malformed = {field for likely in errors.values() for field in likely}
    if len(tokens) != len(other):
        return original, review_fields | malformed
    changes = []
    unresolved = set()
    number_mismatch = False
    for index, ((amount, old_field, old_word), (new_amount, new_field, _)) in enumerate(zip(tokens, other, strict=True)):
        if amount != new_amount:
            number_mismatch = True
            unresolved.update({old_field} if old_field else errors.get(index, review_fields))
        elif old_field and old_field != new_field:
            unresolved.add(old_field)
        elif index in errors:
            if new_field in errors[index]:
                # Edit only the damaged token. Keep other numbers, units and surrounding words verbatim.
                label = {"protein": "белка", "fat": "жиров", "carbs": "углеводов"}[new_field]
                changes.append((old_word.start(), old_word.end(), label))
            else:
                unresolved.update(errors[index])
    if number_mismatch or unresolved or "portion" in review_fields:
        # The first result did not identify a unit, so this has only been heard once.
        return original, unresolved | malformed | ({"portion"} & review_fields)
    for begin, end, label in reversed(changes):
        original = original[:begin] + label + original[end:]
    return original, set()


async def review_nutrition_fragments(audio, text, segments, request, *, conflicts=None):
    candidates = {}
    for index, segment in enumerate(segments):
        start, end = segment.get("start"), segment.get("end")
        if (not all(isinstance(value, (float, int)) and math.isfinite(value) for value in (start, end))
                or not 0 <= start < end <= 600 or end - start > _SHORT_REVIEW_SECONDS):
            continue
        nearby = " ".join(str(other.get("text", "")) for other in segments[max(0, index - 1):index + 2])
        if review := _nutrition_review(segment, nearby):
            candidates[index] = review
    if not candidates:
        return text, segments, False, []

    indices = sorted(candidates, key=lambda i: not candidates[i][1])[:_SHORT_REVIEW_LIMIT]
    ranges = [(i, i + 1, segments[i]["start"], segments[i]["end"]) for i in indices]
    unresolved = {i: fields | {field for likely in errors.values() for field in likely}
                  for i, (_, errors, fields) in candidates.items()}

    async def recognize(chunk):
        _, data = chunk[0]
        try:
            alternative, parts = parse_transcription(await request(data, "part.wav", "audio/wav"))
            if alternative and not any(uncertain_segment(s) for s in parts):
                return alternative
        except (OSError, ValueError):
            pass
        return None

    try:
        async with asyncio.timeout(_SHORT_REVIEW_TIMEOUT):
            chunks = await asyncio.to_thread(_voice_chunks, audio, ranges)
            alternatives = await asyncio.gather(*(recognize(chunk) for chunk in chunks))
    except (OSError, ValueError, TimeoutError, subprocess.SubprocessError):
        alternatives = [None] * len(indices)

    checked = list(segments)
    for i, alternative in zip(indices, alternatives, strict=True):
        if alternative:
            original = str(checked[i].get("text", ""))
            revised, unresolved[i] = _reconcile_fragment(original, alternative, *candidates[i])
            if unresolved[i] and conflicts is not None:
                first = candidates[i][0]
                second = _numeric_tokens(alternative)
                if len(first) == len(second):
                    for (n, field, _), (other, unit, _) in zip(first, second, strict=True):
                        if field and field == unit and n != other:
                            conflicts.append({"field": field, "heard": str(n), "alternative": str(other),
                                              "fragment": original.strip()[:180]})
            if revised != original and original.strip() and text.count(original.strip()) == 1:
                text = text.replace(original.strip(), revised.strip(), 1)
                checked[i] = {**checked[i], "text": revised}
            elif revised != original:
                _, errors, _ = candidates[i]
                unresolved[i].update(field for likely in errors.values() for field in likely)
    fields = {field for pending in unresolved.values() for field in pending}
    if fields.intersection(_MEASURES):
        fields = (fields - set(_MEASURES)) | {"portion"}
    return text, checked, True, sorted(fields)


def _suspect(segment):
    start, end = segment.get("start"), segment.get("end")
    if not isinstance(start, (int, float)) or not isinstance(end, (int, float)):
        return False
    words = re.findall(r"\w+", str(segment.get("text", "")).lower())
    if end - start >= 9 and len(words) >= 3 and all(w.isdigit() for w in words):
        return True
    duration = end - start
    if duration < 18 or not words:
        return False
    return (len(set(words)) <= len(words) / 2 or len(words) <= 5
            or duration >= 24 and len(words) < duration * .75
            or any(words[i:i+3] == words[i+3:i+6] for i in range(len(words)-5)))


def needs_shorter_chunks(segments):
    return any(_suspect(s) for s in segments)


def _repair_ranges(segments):
    ranges = []
    i = 0
    while i < len(segments):
        if not _suspect(segments[i]):
            i += 1
            continue
        first = i
        i += 1
        while i < len(segments) and _suspect(segments[i]):
            i += 1
        start, end = segments[first]["start"], segments[i-1]["end"]
        previous_end = segments[first-1].get("end", start) if first else 0.
        next_start = segments[i].get("start", end) if i < len(segments) else end + .8
        if isinstance(previous_end, (int, float)):
            start -= min(.4, max(0., (start - previous_end) / 2))
        if isinstance(next_start, (int, float)):
            end += min(.4, max(0., (next_start - end) / 2))
        ranges.append((first, i, max(0., start), end))
    return ranges


def _voice_chunks(audio, ranges):
    decoded = subprocess.run(
        ["ffmpeg", "-nostdin", "-v", "error", "-protocol_whitelist", "pipe", "-i", "pipe:0",
         "-t", "601", "-vn", "-ac", "1", "-ar", str(_SAMPLE_RATE), "-af", "highpass=f=110,afftdn=nf=-28",
         "-f", "s16le", "pipe:1"],
        input=audio, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=20, check=True,
    ).stdout
    frames = memoryview(decoded).cast("h")
    if len(frames) > 600 * _SAMPLE_RATE + _SAMPLE_RATE // 2:
        raise ValueError("Голосовое длиннее 10 минут")
    groups = []
    for _, _, begin, finish in ranges:
        start = round(begin * _SAMPLE_RATE)
        stop = min(len(frames), round(finish * _SAMPLE_RATE))
        if start >= stop:
            raise ValueError("Некорректные границы фрагмента")
        chunks = []
        while start < stop:
            end = stop
            overlap = 0
            if end - start > 27 * _SAMPLE_RATE:
                step = _SAMPLE_RATE // 10
                positions = range(start + 20 * _SAMPLE_RATE, start + 25 * _SAMPLE_RATE, step)
                def energy(position):
                    samples = frames[position-step//2:position+step//2:8]
                    return sum(v*v for v in samples) / len(samples)
                end = min(positions, key=energy)
                if energy(end) > 250**2:
                    overlap = _SAMPLE_RATE // 2
            data = io.BytesIO()
            with wave.open(data, "wb") as stream:
                stream.setnchannels(1)
                stream.setsampwidth(2)
                stream.setframerate(_SAMPLE_RATE)
                stream.writeframes(decoded[2 * start:2 * end])
            chunks.append((start / _SAMPLE_RATE, data.getvalue()))
            start = end - overlap
        groups.append(chunks)
    return groups


def parse_transcription(payload):
    if not isinstance(payload, dict):
        raise ValueError("Некорректный ответ распознавания")
    raw = payload.get("text", "")
    text = raw.strip() if isinstance(raw, str) else ""
    if len(text) > 14000:
        raise ValueError("Расшифровка длиннее 14000 символов")
    segments = payload.get("segments")
    segments = [s for s in segments if isinstance(s, dict)] if isinstance(segments, list) else []
    if segments and all(isinstance(s.get("no_speech_prob"), (float, int)) and s["no_speech_prob"] > .9 for s in segments):
        return "", []
    if not text:
        raise ValueError("Пустой результат распознавания")
    return text, segments


async def check_gaps(audio, segments, duration):
    if not segments or not isinstance(duration, (int, float)) or not 5 <= duration <= 600:
        return []
    gaps = []
    end = 0.
    for segment in [*segments, {"start": duration, "end": duration}]:
        start, stop = segment.get("start"), segment.get("end")
        if not all(isinstance(t, (int, float)) and 0 <= t <= 601 for t in (start, stop)):
            return []
        if start - end >= 5:
            gaps.append((0, 0, end + .25, start - .25))
        end = max(end, stop)
    if not gaps:
        return []
    try:
        groups = await asyncio.to_thread(_voice_chunks, audio, gaps)
    except (ValueError, OSError, subprocess.SubprocessError):
        return []
    flagged = []
    for (_, _, begin, finish), chunks in zip(gaps, groups, strict=True):
        active = 0
        for _, chunk in chunks:
            with wave.open(io.BytesIO(chunk)) as stream:
                while block := stream.readframes(_SAMPLE_RATE // 10):
                    samples = memoryview(block).cast("h")[::8]
                    active += sum(v*v for v in samples) > len(samples) * 300**2
        if active >= 10:
            flagged.append([round(begin, 1), round(finish, 1)])
    return flagged


def _trim_overlap(left, right):
    previous = _WORDS.findall(left.casefold())
    words = list(_WORDS.finditer(right))
    for size in range(min(5, len(words), len(previous)), 0, -1):
        if previous[-size:] != [word[0].casefold() for word in words[:size]]:
            continue
        if size == 1 and not words[0][0].isdecimal():
            break
        return right[words[size-1].end():].lstrip(" ,.;:!?")
    return right


async def retranscribe_chunks(audio, original, request):
    ranges = _repair_ranges(original)
    groups = await asyncio.to_thread(_voice_chunks, audio, ranges)
    slots = asyncio.Semaphore(2)

    async def recognize(offset, data):
        async with slots:
            text, part = parse_transcription(await request(data, "part.wav", "audio/wav"))
        if not text or needs_shorter_chunks(part):
            raise ValueError("Не удалось разобрать фрагмент с числами")
        return offset, text, part

    jobs = [asyncio.create_task(recognize(offset, data)) for chunks in groups for offset, data in chunks]
    try:
        repaired = iter(await asyncio.gather(*jobs))
    finally:
        for job in jobs:
            if not job.done():
                job.cancel()
        await asyncio.gather(*jobs, return_exceptions=True)

    combined = []
    cursor = 0
    for (first, past, _, _), chunks in zip(ranges, groups, strict=True):
        combined.extend(original[cursor:first])
        previous_end = None
        for _, data in chunks:
            offset, text, part = next(repaired)
            if not part:
                part = [{"start": 0., "text": text}]
            if previous_end is not None and previous_end > offset + .05 and combined:
                first_text = part[0].get("text", "")
                trimmed = _trim_overlap(combined[-1].get("text", ""), first_text)
                part = [{**part[0], "text": trimmed}, *part[1:]] if trimmed else part[1:]
            previous_end = offset + max(0, len(data) - 44) / (2 * _SAMPLE_RATE)
            for s in part:
                combined.append({**s, **{k: s[k] + offset for k in ("start", "end")
                                         if isinstance(s.get(k), (int, float))}})
        cursor = past
    combined.extend(original[cursor:])
    text = " ".join(s["text"].strip() for s in combined if isinstance(s.get("text"), str) and s["text"].strip())
    if not text or len(text) > 14000:
        raise ValueError("Некорректная длина расшифровки")
    return text, combined


async def local_whisper(audio, *, directory=None):
    import fcntl
    from pathlib import Path

    directory = directory or Path(__file__).resolve().parent.parent / 'offline-asr'
    model, executable = directory / 'base.bin', directory / 'whisper-cli'
    if not model.is_file() or not executable.is_file():
        return None

    async def pipe(command, data, timeout):
        proc = await asyncio.create_subprocess_exec(*command, stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL, env={'PATH': '/usr/bin:/bin',
            'OMP_NUM_THREADS': '2', 'LANG': 'C.UTF-8'})
        try:
            async with asyncio.timeout(timeout):
                out, _ = await proc.communicate(data)
                return out if proc.returncode == 0 else b''
        finally:
            if proc.returncode is None:
                try:
                    proc.kill()
                except ProcessLookupError:
                    pass
                await proc.wait()

    try:
        with model.open('rb') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            pcm = await pipe(['ffmpeg', '-nostdin', '-v', 'error', '-protocol_whitelist', 'pipe',
                              '-i', 'pipe:0', '-t', '31', '-vn', '-ac', '1', '-ar', '16000',
                              '-f', 's16le', 'pipe:1'], audio, 15)
            if not 6400 <= len(pcm) <= 30 * 32000:
                return None
            buf = io.BytesIO()
            with wave.open(buf, 'wb') as wav:
                wav.setparams((1, 2, 16000, 0, 'NONE', ''))
                wav.writeframes(pcm)
            del pcm
            raw = await pipe([str(executable), '-m', str(model), '-t', '2', '-l', 'ru', '-nt', '-np',
                              '-bs', '1', '-bo', '1', '-nf', '-otxt', '-f', '-'], buf.getvalue(), 95)
            text = ' '.join(raw.decode().split())
            if 1 <= len(text) <= 14000 and re.search('[а-яё]', text, re.I):
                return text
    except (OSError, TimeoutError, ValueError):
        return None
    return None
