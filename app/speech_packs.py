"""Split English into ~tens-of-words packs for listening shadow practice."""

from __future__ import annotations

import re

TARGET_WORDS = 32
MIN_WORDS = 16
MAX_WORDS = 48

_SENTENCE = re.compile(r"(?<=[.!?])\s+")
_SOFT = re.compile(r"(?<=[,;:])\s+")


def word_count(text: str) -> int:
    return len(str(text or "").split())


def _soft_split(text: str) -> list[str]:
    parts = [piece.strip() for piece in _SOFT.split(text) if piece and piece.strip()]
    if len(parts) <= 1:
        return [text.strip()] if text.strip() else []
    return parts


def _split_long(text: str, maximum: int) -> list[str]:
    words = text.split()
    if len(words) <= maximum:
        return [text] if text else []
    soft = _soft_split(text)
    if len(soft) <= 1:
        out: list[str] = []
        for i in range(0, len(words), maximum):
            chunk = " ".join(words[i : i + maximum]).strip()
            if chunk:
                out.append(chunk)
        return out
    packed: list[str] = []
    buf: list[str] = []
    count = 0
    for piece in soft:
        size = word_count(piece)
        if size > maximum:
            if buf:
                packed.append(" ".join(buf))
                buf = []
                count = 0
            packed.extend(_split_long(piece, maximum))
            continue
        if count and count + size > maximum:
            packed.append(" ".join(buf))
            buf = [piece]
            count = size
            continue
        buf.append(piece)
        count += size
    if buf:
        packed.append(" ".join(buf))
    return packed


def pack_speech(
    text: str,
    *,
    target: int = TARGET_WORDS,
    minimum: int = MIN_WORDS,
    maximum: int = MAX_WORDS,
) -> list[str]:
    """Pack a passage into units of roughly tens of words.

    Short neighbouring sentences merge until they reach the target band.
    A single long sentence soft-splits on commas / conjunctions when needed.
    """
    cleaned = " ".join(str(text or "").split())
    if not cleaned:
        return []
    total = word_count(cleaned)
    if total <= maximum:
        return [cleaned]

    sentences = [piece.strip() for piece in _SENTENCE.split(cleaned) if piece and piece.strip()]
    if not sentences:
        return [cleaned]

    units: list[str] = []
    for sentence in sentences:
        if word_count(sentence) > maximum:
            units.extend(_split_long(sentence, maximum))
        else:
            units.append(sentence)

    packs: list[str] = []
    buf: list[str] = []
    count = 0
    for unit in units:
        size = word_count(unit)
        if count and count + size > target and count >= minimum:
            packs.append(" ".join(buf))
            buf = [unit]
            count = size
            continue
        if count and count + size > maximum:
            packs.append(" ".join(buf))
            buf = [unit]
            count = size
            continue
        buf.append(unit)
        count += size
    if buf:
        packs.append(" ".join(buf))

    if len(packs) >= 2 and word_count(packs[-1]) < minimum:
        tail = packs.pop()
        merged = f"{packs[-1]} {tail}".strip()
        if word_count(merged) <= maximum + 8:
            packs[-1] = merged
        else:
            packs.append(tail)
    return packs
