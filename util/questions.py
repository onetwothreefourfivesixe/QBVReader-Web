"""Questions from the qbreader.org API, normalized for the game engine.

Every function here is blocking (requests), so the server calls them from a
worker thread. They return plain dicts with the same keys whichever endpoint
the question came from:

    tossup: {text, answer, setName, number}
    bonus:  {leadin, parts, answers, values, setName, number}

`text`, `leadin` and `parts` are the sanitized question text, which still
carries pronunciation guides and the power mark; synthesis strips them.
`answer` and `answers` keep the packet's <b>/<u> markup, which the answer
checker uses to tell required words from optional ones.
"""

import logging
import re
from typing import Optional

import requests

logger = logging.getLogger(__name__)

API = 'https://www.qbreader.org/api'
TIMEOUT_SECONDS = 15

# A tossup and its bonus are matched by number in standard packets
TOSSUPS_PER_GAME = 20


class QuestionError(RuntimeError):
    """qbreader could not be reached or had nothing matching the filters."""


def _get(path: str, params: Optional[dict] = None) -> dict:
    try:
        response = requests.get(f'{API}/{path}', params=params or {}, timeout=TIMEOUT_SECONDS)
        response.raise_for_status()
        return response.json()
    except (requests.RequestException, ValueError) as e:
        raise QuestionError(f'qbreader request to /{path} failed: {e}') from e


def _filters(difficulties: str = '', categories: str = '') -> dict:
    """Shared random-question filters. Both arguments are comma-separated."""
    params = {
        'difficulties': str(difficulties or ''),
        'categories': re.sub(r'[;:!*[\]"\']', '', categories or '').replace(', ', ','),
        'number': 1,
        'minYear': 2014,
        'standardOnly': 'true',
    }
    return {k: v for k, v in params.items() if v not in ('', None)}


def _set_name(question: dict) -> str:
    s = question.get('set')
    return s.get('name', '') if isinstance(s, dict) else str(s or '')


def normalize_tossup(raw: dict) -> dict:
    return {
        'text': raw.get('question_sanitized') or raw.get('question') or '',
        'answer': raw.get('answer') or raw.get('answer_sanitized') or '',
        'setName': _set_name(raw),
        'number': raw.get('number'),
    }


def normalize_bonus(raw: dict) -> dict:
    parts = list(raw.get('parts_sanitized') or raw.get('parts') or [])
    answers = list(raw.get('answers') or raw.get('answers_sanitized') or [])
    values = list(raw.get('values') or [])
    # Most packets leave values out; every part is then worth ten
    values = [int(v) if isinstance(v, (int, float)) else 10 for v in values]
    values += [10] * (len(parts) - len(values))
    return {
        'leadin': raw.get('leadin_sanitized') or raw.get('leadin') or '',
        'parts': parts,
        'answers': answers[:len(parts)] + [''] * (len(parts) - len(answers)),
        'values': values[:len(parts)],
        'setName': _set_name(raw),
        'number': raw.get('number'),
    }


# ----------------------------------------------------------------------
# Random questions
# ----------------------------------------------------------------------

def random_tossup(difficulties: str = '', categories: str = '') -> dict:
    params = _filters(difficulties, categories)
    params['powermarkOnly'] = 'true'
    tossups = _get('random-tossup', params).get('tossups') or []
    if not tossups:
        raise QuestionError('No tossups match these settings.')
    return normalize_tossup(tossups[0])


def random_bonus(difficulties: str = '', categories: str = '') -> dict:
    params = _filters(difficulties, categories)
    params['threePartBonuses'] = 'true'
    bonuses = _get('random-bonus', params).get('bonuses') or []
    if not bonuses:
        raise QuestionError('No bonuses match these settings.')
    return normalize_bonus(bonuses[0])


# ----------------------------------------------------------------------
# Packets and sets
# ----------------------------------------------------------------------

def packet(set_name: str, number: int) -> dict:
    """One packet's tossups and bonuses, each list sorted by question number."""
    data = _get('packet', {'setName': set_name, 'packetNumber': int(number)})
    tossups = sorted(data.get('tossups') or [], key=lambda q: q.get('number') or 0)
    bonuses = sorted(data.get('bonuses') or [], key=lambda q: q.get('number') or 0)
    if not tossups:
        raise QuestionError(f'Packet {number} of {set_name} has no tossups.')
    return {
        'tossups': [normalize_tossup(t) for t in tossups],
        'bonuses': [normalize_bonus(b) for b in bonuses],
    }


def num_packets(set_name: str) -> int:
    return int(_get('num-packets', {'setName': set_name}).get('numPackets') or 0)


def set_list() -> list:
    return list(_get('set-list').get('setList') or [])


# ----------------------------------------------------------------------
# Answer checking
# ----------------------------------------------------------------------

def check_answer(answer_line: str = '', given: str = '') -> dict:
    """{'directive': 'accept'|'reject'|'prompt', 'directedPrompt': str|None}.

    `directedPrompt` is the moderator's question from the answer line, e.g.
    "which Reform Act?" for [prompt on Reform by asking "which Reform Act?"].
    Rejects when qbreader is unreachable.
    """
    try:
        data = _get('check-answer', {'answerline': answer_line, 'givenAnswer': given})
    except QuestionError as e:
        logger.error('Answer check failed: %s', e)
        return {'directive': 'reject', 'directedPrompt': None}
    return {'directive': data.get('directive', 'reject'), 'directedPrompt': data.get('directedPrompt') or None}
