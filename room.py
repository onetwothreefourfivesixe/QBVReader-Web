"""The multiplayer room engine.

A Room owns everything a game needs to agree on: whose turn it is to buzz, how
far into the audio everyone should be, the timers, and the scores. It knows
nothing about HTTP or WebSockets. The server injects three async callables:

    generate(settings) -> tossup dict    fetches a question and synthesizes audio
    check(answer_line, given) -> str     returns 'accept', 'reject', or 'prompt'
    emit(event, payload, to=None)        pushes a message to every player, or to one

Single-player is simply a room with one person in it, so there is one code
path for both modes.

States, in the order a tossup moves through them:

    init        nobody has pressed Next yet
    generating  a tossup is being fetched and synthesized
    playTossup  the audio is being read
    grace       the audio has finished; players may still buzz for a few seconds
    buzzed      one player holds the buzz and is typing or speaking an answer
    revealed    the tossup is over and the answer is showing

A spoken answer arrives as a recording rather than text. While it is being
transcribed the answer timer is paused and `answer_pending` is set, so the
buzzer is not timed out for the round trip to the speech service.
"""

import logging
import random
import re
import string
import time
from dataclasses import dataclass
from typing import Awaitable, Callable, Dict, Optional

from timer import AudioTracker, PausableTimer

logger = logging.getLogger(__name__)

STATES = ['init', 'generating', 'playTossup', 'grace', 'buzzed', 'revealed']

# Seconds players get to buzz after the audio finishes, and seconds a buzzer
# gets to type an answer. These match the single-player page.
GRACE_SECONDS = 8
ANSWER_SECONDS = 10

# How far ahead of "now" the server schedules the first word, so that every
# browser has received the audio message and preloaded the file by then.
START_LEAD_SECONDS = 1.0

# The single-player page negs a wrong answer even after the audio has finished.
# Rooms keep that rule for parity; set this to False for tournament rules.
NEG_AFTER_AUDIO = True

DEFAULT_SETTINGS = {
    'difficulties': [],
    'subjects': [],
    'readingSpeed': 1.0,
    'allowRebuzz': False,
}


# ----------------------------------------------------------------------
# Pure helpers
# ----------------------------------------------------------------------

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


# ----------------------------------------------------------------------
# Data
# ----------------------------------------------------------------------

@dataclass
class Player:
    id: str
    name: str
    powers: int = 0
    tens: int = 0
    negs: int = 0
    connected: bool = True
    locked_out: bool = False

    @property
    def total(self) -> int:
        return self.powers * 15 + self.tens * 10 - self.negs * 5

    def to_dict(self) -> dict:
        return {
            'id': self.id,
            'name': self.name,
            'powers': self.powers,
            'tens': self.tens,
            'negs': self.negs,
            'total': self.total,
            'connected': self.connected,
            'lockedOut': self.locked_out,
        }


@dataclass
class Tossup:
    id: str
    text: str
    answer: str
    set_name: str
    audio_path: str
    sync_map: dict
    power_pos: Optional[int]
    duration: Optional[float]
    buzz_position: Optional[float] = None
    marked_text: str = ''
    # Older tossups whose audio the server aged out when this one was made
    expired_ids: list = None
    # Final verdict on each player's answer, so it can be overridden after
    # the reveal: {player_id: {'correct', 'power', 'neg_counts'}}
    results: dict = None

    def __post_init__(self):
        if self.results is None:
            self.results = {}

    def public(self) -> dict:
        """What every player may know while the tossup is live."""
        return {
            'id': self.id,
            'setName': self.set_name,
            'audioPath': self.audio_path,
            'syncMap': self.sync_map,
            'powerMarkPos': self.power_pos,
            'duration': self.duration,
            'expiredTossupIds': list(self.expired_ids or []),
        }


class RoomError(Exception):
    """A player asked for something the rules do not allow right now."""


# ----------------------------------------------------------------------
# Room
# ----------------------------------------------------------------------

GenerateFn = Callable[[dict], Awaitable[dict]]
CheckFn = Callable[[str, str], Awaitable[str]]
EmitFn = Callable[..., Awaitable[None]]


class Room:

    def __init__(self, code: str, generate: GenerateFn, check: CheckFn, emit: EmitFn,
                 grace_seconds: float = GRACE_SECONDS, answer_seconds: float = ANSWER_SECONDS,
                 start_lead: float = START_LEAD_SECONDS):
        self.code = code
        self.possibleStates = STATES
        self.state = 'init'

        self._generate = generate
        self._check = check
        self._emit = emit

        self.timeoutTimer = PausableTimer(grace_seconds)
        self.buzzInAnswerTimer = PausableTimer(answer_seconds)
        self.audioTimer = PausableTimer()
        self.playBackAudioTimer = AudioTracker()
        self.start_lead = start_lead

        self.players: Dict[str, Player] = {}
        self.host_id: Optional[str] = None
        self.settings = dict(DEFAULT_SETTINGS)

        # A solo room belongs to one person and nobody else may join it. The
        # single-player page is exactly this: a room with one player in it.
        self.solo = False
        self.owner_id: Optional[str] = None
        # Scores to restore when a player first joins, e.g. from a previous
        # solo session that was saved in the browser session cookie.
        self.preset_scores: Dict[str, dict] = {}

        self.tossup: Optional[Tossup] = None
        self.buzzer_id: Optional[str] = None
        # True while the buzzer's recording is out being transcribed
        self.answer_pending = False
        self._resume_state = "playTossup"
        self.tossups_read = 0
        self.created_at = time.time()
        self.last_activity = time.time()

    # ------------------------------------------------------------------
    # Membership
    # ------------------------------------------------------------------

    async def add_player(self, player_id: str, name: str):
        name = (name or '').strip()[:24] or 'Player'
        player = self.players.get(player_id)
        if player is None:
            player = Player(id=player_id, name=name)
            saved = self.preset_scores.pop(player_id, None)
            if saved:
                player.powers = int(saved.get('powers', 0) or 0)
                player.tens = int(saved.get('tens', 0) or 0)
                player.negs = int(saved.get('negs', 0) or 0)
            self.players[player_id] = player
        else:
            player.connected = True
            player.name = name
        if self.host_id is None or not self.players[self.host_id].connected:
            self.host_id = player_id
        self._touch()
        await self._broadcast_state()

    async def remove_player(self, player_id: str):
        player = self.players.get(player_id)
        if player is None:
            return
        player.connected = False
        if self.host_id == player_id:
            self.host_id = next((p.id for p in self.players.values() if p.connected), None)
        # A buzzer who walks away should not hold the room hostage
        if self.state == 'buzzed' and self.buzzer_id == player_id:
            await self._resolve_answer(player_id, '', 'reject')
            return
        await self._broadcast_state()

    @property
    def is_empty(self) -> bool:
        return not any(p.connected for p in self.players.values())

    def is_host(self, player_id: str) -> bool:
        return player_id == self.host_id

    # ------------------------------------------------------------------
    # Host controls
    # ------------------------------------------------------------------

    async def update_settings(self, player_id: str, settings: dict):
        self._require_host(player_id)
        new = dict(self.settings)
        if 'difficulties' in settings:
            new['difficulties'] = [str(d) for d in settings['difficulties'] or []]
        if 'subjects' in settings:
            new['subjects'] = [str(s) for s in settings['subjects'] or []]
        if 'readingSpeed' in settings:
            try:
                new['readingSpeed'] = min(2.0, max(0.5, float(settings['readingSpeed'])))
            except (TypeError, ValueError):
                pass
        if 'allowRebuzz' in settings:
            new['allowRebuzz'] = bool(settings['allowRebuzz'])
        self.settings = new
        self._touch()
        await self._broadcast_state()

    async def reset_scores(self, player_id: str):
        """Zero everyone's score. Host only, like the other room-wide controls."""
        self._require_host(player_id)
        for p in self.players.values():
            p.powers = p.tens = p.negs = 0
        self._touch()
        await self._broadcast_state()

    async def next_tossup(self, player_id: str):
        """Abandon whatever is in progress and read a new tossup."""
        self._require_host(player_id)
        if self.state == 'generating':
            raise RoomError('A tossup is already being generated.')

        self._stop_all_timers()
        self.playBackAudioTimer.reset()
        self.buzzer_id = None
        self.answer_pending = False
        for p in self.players.values():
            p.locked_out = False
        self.tossup = None
        self._touch()

        self.state = 'generating'
        await self._broadcast_state()

        try:
            data = await self._generate(dict(self.settings))
        except Exception as e:
            logger.exception('Tossup generation failed in room %s', self.code)
            self.state = 'init'
            await self._emit('error', {'message': f'Could not generate a tossup: {e}'})
            await self._broadcast_state()
            return

        # The host may have pressed Next again, or everyone may have left,
        # while we were waiting on synthesis.
        if self.state != 'generating':
            return

        sync_map = data.get('syncMap') or {}
        self.tossup = Tossup(
            id=data['tossupId'],
            text=data.get('text') or '',
            answer=data.get('answer') or '',
            set_name=data.get('setName') or '',
            audio_path=data['audioPath'],
            sync_map=sync_map,
            power_pos=power_mark_offset(data.get('text') or ''),
            duration=audio_duration(sync_map),
            expired_ids=list(data.get('expiredTossupIds') or []),
        )
        self.tossups_read += 1

        self.state = 'playTossup'
        self.playBackAudioTimer.playAudio(lead=self.start_lead)
        if self.tossup.duration is not None:
            self.audioTimer.start(self.tossup.duration + self.start_lead, self._on_audio_ended)
        await self._emit('audio', self.tossup.public())
        await self._broadcast_state()

    async def pause(self, player_id: str):
        self._require_host(player_id)
        if self.state != 'playTossup' or self.playBackAudioTimer.is_paused:
            raise RoomError('There is nothing to pause.')
        self.playBackAudioTimer.pauseAudio()
        self.audioTimer.pause()
        self._touch()
        await self._broadcast_state()

    async def resume(self, player_id: str):
        self._require_host(player_id)
        if self.state != 'playTossup' or not self.playBackAudioTimer.is_paused:
            raise RoomError('The audio is not paused.')
        self.playBackAudioTimer.resumeAudio()
        self.audioTimer.resume()
        self._touch()
        await self._broadcast_state()

    async def audio_ended(self, player_id: str):
        """Fallback for tossups with no alignment, where the server cannot
        know the audio length: the host's browser reports the end."""
        self._require_host(player_id)
        if self.state == 'playTossup' and self.tossup and self.tossup.duration is None:
            await self._on_audio_ended()

    # ------------------------------------------------------------------
    # Player actions
    # ------------------------------------------------------------------

    async def buzz(self, player_id: str):
        """First buzz to arrive wins; everything is decided before the first
        await, so arrival order on the event loop is the tie-break."""
        player = self._require_player(player_id)
        if self.state not in ('playTossup', 'grace'):
            raise RoomError('You cannot buzz right now.')
        if player.locked_out:
            raise RoomError('You already answered this tossup.')
        if self.state == 'playTossup' and self.playBackAudioTimer.is_paused:
            raise RoomError('The audio is paused.')

        position = self.playBackAudioTimer.getPlaybackPosition()
        if self.tossup.duration is not None:
            position = min(position, self.tossup.duration)
        position = max(0.0, position)

        if self.state == 'playTossup':
            self.playBackAudioTimer.pauseAudio()
            self.audioTimer.pause()
        else:
            self.timeoutTimer.pause()

        self.tossup.buzz_position = position
        self._resume_state = self.state
        self.state = 'buzzed'
        self.buzzer_id = player_id
        self._touch()
        self.buzzInAnswerTimer.start(on_finish=self._on_answer_timeout)
        await self._broadcast_state()

    async def answer(self, player_id: str, given: str):
        """The buzzer typed an answer."""
        self._require_answering(player_id)
        self.buzzInAnswerTimer.stop()
        await self._judge(player_id, (given or '').strip())

    async def answer_voice(self, player_id: str, transcribe: Callable[[], Awaitable[str]]) -> Optional[str]:
        """The buzzer spoke an answer. `transcribe` turns their recording
        into text; the answer timer is paused while it runs so that the
        speech service's latency does not count against the player.

        Returns the transcript that was judged. Raises RoomError, with the
        timer resumed, if nothing was heard or the service failed, so the
        player can type instead with whatever time they had left.
        """
        self._require_answering(player_id)
        self.buzzInAnswerTimer.pause()
        self.answer_pending = True
        self._touch()
        await self._broadcast_state()

        given = None
        try:
            given = (await transcribe() or '').strip()
        except Exception:
            logger.exception('Transcription failed in room %s', self.code)

        # The room may have moved on (host pressed Next, buzzer left) meanwhile
        if self.state != 'buzzed' or self.buzzer_id != player_id or not self.answer_pending:
            return None
        self.answer_pending = False

        if not given:
            self.buzzInAnswerTimer.resume()
            await self._broadcast_state()
            if given is None:
                raise RoomError('Could not transcribe your answer. Type it instead.')
            raise RoomError('Nothing was heard. Type your answer instead.')

        self.buzzInAnswerTimer.stop()
        await self._judge(player_id, given)
        return given

    def _require_answering(self, player_id: str):
        if self.state != 'buzzed' or player_id != self.buzzer_id:
            raise RoomError('It is not your turn to answer.')
        if self.answer_pending:
            raise RoomError('Your spoken answer is still being transcribed.')

    async def _judge(self, player_id: str, given: str):
        try:
            directive = await self._check(self.tossup.answer, given)
        except Exception:
            logger.exception('Answer check failed in room %s', self.code)
            directive = 'reject'
        # The room may have moved on (host pressed Next) during the check
        if self.state != 'buzzed' or self.buzzer_id != player_id:
            return
        await self._resolve_answer(player_id, given, directive)

    # ------------------------------------------------------------------
    # Internal transitions
    # ------------------------------------------------------------------

    async def _resolve_answer(self, player_id: str, given: str, directive: str):
        player = self.players[player_id]
        self.answer_pending = False
        power = is_power(self.tossup.sync_map, self.tossup.power_pos, self.tossup.buzz_position)

        if directive == 'prompt':
            self.buzzInAnswerTimer.start(on_finish=self._on_answer_timeout)
            await self._emit('result', {
                'playerId': player_id, 'given': given, 'verdict': 'prompt', 'points': 0,
            })
            await self._broadcast_state()
            return

        if directive == 'accept':
            self.tossup.results[player_id] = {
                'correct': True, 'power': power, 'neg_counts': self._neg_counts(),
            }
            if power:
                player.powers += 1
                points = 15
            else:
                player.tens += 1
                points = 10
            await self._emit('result', {
                'playerId': player_id, 'given': given, 'verdict': 'accept',
                'power': power, 'points': points,
            })
            await self._reveal()
            return

        # Rejected, or the answer timer ran out. In a room the buzzer is out
        # for the rest of the tossup and rebuzzing is for everyone else. Solo
        # has nobody else, so there rebuzzing means the player may buzz again,
        # as the single-player page always allowed.
        player.locked_out = not (self.solo and self.settings['allowRebuzz'])
        neg_counts = self._neg_counts()
        self.tossup.results[player_id] = {
            'correct': False, 'power': power, 'neg_counts': neg_counts,
        }
        points = 0
        if neg_counts:
            player.negs += 1
            points = -5
        await self._emit('result', {
            'playerId': player_id, 'given': given, 'verdict': 'reject', 'points': points,
        })

        can_continue = self.settings['allowRebuzz'] and any(
            p.connected and not p.locked_out for p in self.players.values()
        )
        if not can_continue:
            await self._reveal()
            return

        # Everyone else picks up from where the audio stopped
        self.buzzer_id = None
        self.state = self._resume_state
        if self.state == 'playTossup':
            self.playBackAudioTimer.resumeAudio()
            self.audioTimer.resume()
        else:
            self.timeoutTimer.resume()
        await self._broadcast_state()

    def _neg_counts(self) -> bool:
        """Whether a wrong answer on the current buzz costs points."""
        return NEG_AFTER_AUDIO or self._resume_state != 'grace'

    @staticmethod
    def _apply_result(player: Player, result: dict, sign: int) -> int:
        """Add (sign=1) or take back (sign=-1) what a verdict scored, and
        return its points."""
        if result['correct']:
            if result['power']:
                player.powers = max(0, player.powers + sign)
                return 15
            player.tens = max(0, player.tens + sign)
            return 10
        if result['neg_counts']:
            player.negs = max(0, player.negs + sign)
            return -5
        return 0

    async def toggle_result(self, player_id: str):
        """Flip a player's own verdict once the answer is showing, for when
        the checker got it wrong. Scores move as if the other verdict had
        been given at the time of the buzz.

        Only one buzz can win a tossup. With rebuzzing on, a neg that is
        overturned to correct means every later buzz on this tossup should
        never have happened, so those are voided and their points taken
        back. Flipping the same answer back to wrong restores them.
        """
        player = self._require_player(player_id)
        if self.state != 'revealed' or self.tossup is None:
            raise RoomError('You can only change a result once the answer is shown.')
        results = self.tossup.results
        result = results.get(player_id)
        if result is None:
            raise RoomError('You did not answer this tossup.')
        if result.get('voided_by'):
            raise RoomError('An earlier answer on this tossup was marked correct.')

        self._apply_result(player, result, -1)
        result['correct'] = not result['correct']
        points = self._apply_result(player, result, 1)

        # Results are kept in buzz order; everything after this buzz is later
        order = list(results)
        later = order[order.index(player_id) + 1:]
        voided, restored = [], []
        for pid in later:
            other, other_player = results[pid], self.players.get(pid)
            if other_player is None:
                continue
            if result['correct'] and not other.get('voided_by'):
                self._apply_result(other_player, other, -1)
                other['voided_by'] = player_id
                voided.append(pid)
            elif not result['correct'] and other.get('voided_by') == player_id:
                other['voided_by'] = None
                self._apply_result(other_player, other, 1)
                restored.append(pid)
        self._touch()

        await self._emit('result', {
            'playerId': player_id, 'given': None, 'override': True,
            'verdict': 'accept' if result['correct'] else 'reject',
            'power': result['power'], 'points': points,
            'voided': voided, 'restored': restored,
        })
        await self._broadcast_state()

    async def _on_audio_ended(self):
        if self.state != 'playTossup':
            return
        self.state = 'grace'
        self._touch()
        self.timeoutTimer.start(on_finish=self._reveal)
        await self._broadcast_state()

    async def _on_answer_timeout(self):
        if self.state == 'buzzed' and self.buzzer_id:
            await self._resolve_answer(self.buzzer_id, '', 'reject')

    async def _reveal(self):
        if self.state == 'revealed' or self.tossup is None:
            return
        self._stop_all_timers()
        self.playBackAudioTimer.pauseAudio()
        self.state = 'revealed'
        self.buzzer_id = None
        self.answer_pending = False
        t = self.tossup
        t.marked_text = mark_text(t.text, t.sync_map, t.power_pos, t.buzz_position)
        self._touch()
        await self._emit('reveal', self._reveal_payload())
        await self._broadcast_state()

    # ------------------------------------------------------------------
    # Snapshots
    # ------------------------------------------------------------------

    def snapshot(self) -> dict:
        """Everything a browser needs to draw the room. Sent whole after every
        transition so a reconnecting client needs no history."""
        now = time.time()
        playback = None
        if self.tossup is not None and self.playBackAudioTimer.started:
            playback = {
                'position': self.playBackAudioTimer.getPlaybackPosition(),
                'playing': self.state == 'playTossup' and not self.playBackAudioTimer.is_paused,
                'duration': self.tossup.duration,
            }

        timer_kind = None
        timer = None
        if self.state == 'grace':
            timer_kind, timer = 'grace', self.timeoutTimer
        elif self.state == 'buzzed' and not self.answer_pending:
            timer_kind, timer = 'answer', self.buzzInAnswerTimer

        return {
            'code': self.code,
            'state': self.state,
            'serverTime': now,
            'hostId': self.host_id,
            'players': [p.to_dict() for p in self.players.values()],
            'settings': dict(self.settings),
            'tossup': {
                'id': self.tossup.id,
                'setName': self.tossup.set_name,
                'audioPath': self.tossup.audio_path,
                'number': self.tossups_read,
                'results': {
                    pid: {'correct': r['correct'], 'power': r['power'],
                          'voided': bool(r.get('voided_by'))}
                    for pid, r in self.tossup.results.items()
                },
            } if self.tossup else None,
            'playback': playback,
            'buzzerId': self.buzzer_id,
            'answerPending': self.answer_pending,
            'timer': {
                'kind': timer_kind,
                'remaining': timer.remaining,
                'deadline': timer.deadline,
            } if timer is not None else None,
        }

    def _reveal_payload(self) -> dict:
        t = self.tossup
        return {
            'tossupId': t.id,
            'text': t.marked_text,
            'answer': t.answer,
            'setName': t.set_name,
            'buzzPosition': t.buzz_position,
        }

    async def send_catch_up(self, player_id: str):
        """Bring one browser up to date after it joins or reconnects."""
        await self._emit('state', self.snapshot(), to=player_id)
        if self.tossup is not None:
            await self._emit('audio', self.tossup.public(), to=player_id)
            if self.state == 'revealed':
                await self._emit('reveal', self._reveal_payload(), to=player_id)

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------

    async def _broadcast_state(self):
        await self._emit('state', self.snapshot())

    def _stop_all_timers(self):
        self.timeoutTimer.stop()
        self.buzzInAnswerTimer.stop()
        self.audioTimer.stop()

    def _touch(self):
        self.last_activity = time.time()

    def _require_player(self, player_id: str) -> Player:
        player = self.players.get(player_id)
        if player is None:
            raise RoomError('You are not in this room.')
        return player

    def _require_host(self, player_id: str):
        self._require_player(player_id)
        if not self.is_host(player_id):
            raise RoomError('Only the host can do that.')

    def close(self):
        self._stop_all_timers()


# ----------------------------------------------------------------------
# Registry
# ----------------------------------------------------------------------

class RoomManager:
    """Holds the live rooms for this process. On a single always-on instance
    this dictionary is the whole database; a Redis-backed version would
    replace it if the service ever runs more than one instance."""

    CODE_ALPHABET = string.ascii_uppercase.replace('O', '').replace('I', '')
    IDLE_SECONDS = 2 * 60 * 60

    def __init__(self):
        self.rooms: Dict[str, Room] = {}

    def create(self, factory: Callable[[str], Room]) -> Room:
        self.sweep()
        for _ in range(100):
            code = ''.join(random.choices(self.CODE_ALPHABET, k=4))
            if code not in self.rooms:
                break
        room = factory(code)
        self.rooms[code] = room
        return room

    def get(self, code: str) -> Optional[Room]:
        return self.rooms.get((code or '').strip().upper())

    def remove(self, code: str):
        room = self.rooms.pop(code, None)
        if room is not None:
            room.close()

    def sweep(self):
        """Drop rooms that everyone has left and that have sat idle."""
        cutoff = time.time() - self.IDLE_SECONDS
        for code, room in list(self.rooms.items()):
            if room.is_empty and room.last_activity < cutoff:
                self.remove(code)
