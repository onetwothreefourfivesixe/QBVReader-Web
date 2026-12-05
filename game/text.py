"""Pure text and timing helpers shared by every kind of round.

The spoken text of a question is its sanitized text with pronunciation
guides and the power mark removed; these helpers convert between positions in
the audio (from the word-level sync map) and positions in that spoken text.
"""

import re
from typing import Optional

_PAREN_RE = re.compile(r'\([^)]*\)|\[[^]]*\]|\{[^}]*\}|<[^>]*>')


def clean_text(text: str) -> str:
    """The text that is actually spoken: pronunciation guides and the power
    mark removed, whitespace collapsed. Mirrors util/audio.py."""
    return ' '.join(_PAREN_RE.sub('', text or '').split())


def power_mark_offset(text: str) -> Optional[int]:
    """Character offset of the power mark within the *spoken* text.

    The single-player page measures the offset in the raw question, which
    still contains pronunciation guides that are stripped before synthesis,
    so its power detection drifts late in guide-heavy questions. Measuring
    against the cleaned prefix keeps the mark where the reader hears it.
    """
    if not text:
        return None
    idx = text.find('(*)')
    if idx == -1:
        return None
    return len(clean_text(text[:idx]))


def _fragments(sync_map) -> list:
    frags = (sync_map or {}).get('fragments') or []
    return [f for f in frags if f.get('lines') and f['lines'][0] and f['lines'][0].strip()]


def audio_duration(sync_map) -> Optional[float]:
    """The audio length, taken from the end of the last aligned word."""
    frags = _fragments(sync_map)
    if not frags:
        return None
    try:
        return float(frags[-1]['end'])
    except (KeyError, TypeError, ValueError):
        return None


def fragment_index_at(sync_map, position: float) -> int:
    """Index of the word being spoken at `position` seconds, or -1 if the
    position falls before the first word. Positions past the end map to the
    last word."""
    frags = _fragments(sync_map)
    if not frags:
        return -1
    last = -1
    for i, f in enumerate(frags):
        if float(f['begin']) <= position:
            last = i
        else:
            break
    return last


def is_power(sync_map, power_pos: Optional[int], position: float) -> bool:
    """True if a buzz at `position` seconds landed before the power mark."""
    if power_pos is None:
        return False
    frags = _fragments(sync_map)
    idx = fragment_index_at(sync_map, position)
    if idx < 0:
        return True
    # Characters spoken before the buzzed word began
    spoken = sum(len(f['lines'][0]) for f in frags[:idx]) + idx
    return spoken <= power_pos


def mark_text(text: str, sync_map, power_pos: Optional[int], position: Optional[float]) -> str:
    """The question text with (*) at the power mark and (#) where the buzz
    fell, rebuilt from the aligned words so the marks line up with what was
    heard. Falls back to the cleaned text when there is no alignment."""
    frags = _fragments(sync_map)
    if not frags:
        return clean_text(text)

    buzz_idx = fragment_index_at(sync_map, position) if position is not None else -2
    parts = []
    spoken = 0  # characters of spoken text so far, ignoring inserted marks
    for i, f in enumerate(frags):
        word = f['lines'][0]
        start, end = spoken, spoken + len(word)
        if power_pos is not None and start <= power_pos <= end:
            cut = power_pos - start
            if cut == len(word):
                word = word + ' (*)'
            else:
                word = word[:cut] + '(*)' + word[cut:]
        parts.append(word)
        if i == buzz_idx:
            parts.append('(#)')
        spoken = end + 1
    return ' '.join(parts)
