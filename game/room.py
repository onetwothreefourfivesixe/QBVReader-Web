"""The room engine.

A Room owns everything a game needs to agree on: who is in it, who hosts, the
settings, the scores, and the round being played. It knows nothing about HTTP
or WebSockets. The server injects:

    source    async question provider (see QuestionSource below)
    check(answer_line, given)            'accept'|'reject'|'prompt', or {directive, directedPrompt}
    emit(event, payload, to=None)        pushes a message to every player, or to one

Single-player is simply a room with one person in it, so there is one code
path for both.

The room's own states are

    init        nobody has pressed Next yet
    generating  the next question is being fetched and synthesized
    gameOver    a scrimmage has read its whole packet

and otherwise the state is the current round's (see game/tossup.py and
game/bonus.py). The game mode (game/modes.py) decides what the next round is.
"""

import logging
import random
import string
import time
from typing import Awaitable, Callable, Dict, Optional, Protocol

from game.base import Player, RoomError, Round
from util.questions import clean_subjects
from game.bonus import BonusRound
from game.modes import MODES, Mode, Scrimmage, build_mode
from game.tossup import TossupRound

logger = logging.getLogger(__name__)

ROOM_STATES = ['init', 'generating', 'gameOver']

# Seconds players get to buzz after a tossup's audio finishes, and seconds a
# buzzer gets to type an answer.
GRACE_SECONDS = 8
ANSWER_SECONDS = 10
# Seconds to answer a bonus part once it has been read, and the pause between
# one part's answer appearing and the next part starting.
BONUS_ANSWER_SECONDS = 10
BONUS_PART_PAUSE_SECONDS = 1.5

# How far ahead of "now" the server schedules the first word, so that every
# browser has received the audio message and preloaded the file by then.
START_LEAD_SECONDS = 1.0

DEFAULT_SETTINGS = {
    'mode': 'tossups',
    'difficulties': [],
    # qbreader categories; `subcategories` narrows any of them to some of
    # its parts, and a category with none listed is played whole
    'subjects': [],
    'subcategories': [],
    'readingSpeed': 1.0,
    'allowRebuzz': False,
    # Scrimmage only: the set, and the packet (None picks one at random)
    'setName': '',
    'packetNumber': None,
}
MODE_SETTINGS = ('mode', 'setName', 'packetNumber')


class QuestionSource(Protocol):
    """Where questions come from. Synthesized questions carry audio:

    tossup: {id, text, answer, setName, audioPath, syncMap, expiredIds}
    bonus:  {id, setName, leadin, expiredIds,
             parts: [{text, answer, value, audioPath, syncMap}]}

    `packet` returns unsynthesized questions (util/questions.py's shape),
    which `synth_tossup` and `synth_bonus` turn into the above.
    """

    async def random_tossup(self, settings: dict) -> dict: ...
    async def random_bonus(self, settings: dict) -> dict: ...
    async def synth_tossup(self, question: dict, settings: dict) -> dict: ...
    async def synth_bonus(self, question: dict, settings: dict) -> dict: ...
    async def packet(self, set_name: str, number: int) -> dict: ...
    async def num_packets(self, set_name: str) -> int: ...


# Returns 'accept', 'reject' or 'prompt', or a dict with 'directive' and an
# optional 'directedPrompt' (the moderator's question, e.g. "which Reform Act?")
CheckFn = Callable[[str, str], Awaitable[object]]
EmitFn = Callable[..., Awaitable[None]]


class Room:

    def __init__(self, code: str, source: QuestionSource, check: CheckFn, emit: EmitFn,
                 grace_seconds: float = GRACE_SECONDS, answer_seconds: float = ANSWER_SECONDS,
                 start_lead: float = START_LEAD_SECONDS,
                 bonus_answer_seconds: float = BONUS_ANSWER_SECONDS,
                 bonus_part_pause: float = BONUS_PART_PAUSE_SECONDS):
        self.code = code
        self.source = source
        self._check = check
        self._emit = emit

        self.grace_seconds = grace_seconds
        self.answer_seconds = answer_seconds
        self.start_lead = start_lead
        self.bonus_answer_seconds = bonus_answer_seconds
        self.bonus_part_pause = bonus_part_pause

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

        self.phase = 'init'      # init, generating, round, gameOver
        self.round: Optional[Round] = None
        self.mode: Mode = build_mode(self)
        self.tossups_read = 0
        self.bonuses_read = 0
        self.created_at = time.time()
        self.last_activity = time.time()

    # ------------------------------------------------------------------
    # State
    # ------------------------------------------------------------------

    @property
    def state(self) -> str:
        if self.phase == 'round' and self.round is not None:
            return self.round.state
        return self.phase

    @property
    def tossup(self):
        """The tossup being played, if the current round is one."""
        return self.round.tossup if isinstance(self.round, TossupRound) else None

    @property
    def bonus(self) -> Optional[BonusRound]:
        return self.round if isinstance(self.round, BonusRound) else None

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
                for attr, key in (('powers', 'powers'), ('tens', 'tens'), ('negs', 'negs'),
                                  ('bonus_points', 'bonusPoints'), ('bonuses_heard', 'bonusesHeard')):
                    try:
                        setattr(player, attr, int(saved.get(key, 0) or 0))
                    except (TypeError, ValueError):
                        pass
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
        if self.round is not None and self.phase == 'round':
            await self.round.on_player_left(player_id)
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
        if 'mode' in settings and settings['mode'] in MODES:
            new['mode'] = settings['mode']
        if 'difficulties' in settings:
            new['difficulties'] = [str(d) for d in settings['difficulties'] or []]
        if 'subjects' in settings or 'subcategories' in settings:
            new['subjects'], new['subcategories'] = clean_subjects(
                settings.get('subjects', new['subjects']),
                settings.get('subcategories', new['subcategories']))
        if 'readingSpeed' in settings:
            try:
                new['readingSpeed'] = min(2.0, max(0.5, float(settings['readingSpeed'])))
            except (TypeError, ValueError):
                pass
        if 'allowRebuzz' in settings:
            new['allowRebuzz'] = bool(settings['allowRebuzz'])
        if 'setName' in settings:
            new['setName'] = str(settings['setName'] or '').strip()[:120]
        if 'packetNumber' in settings:
            try:
                number = int(settings['packetNumber']) if settings['packetNumber'] not in (None, '') else None
                new['packetNumber'] = number if number is None or number >= 1 else None
            except (TypeError, ValueError):
                new['packetNumber'] = None

        mode_changed = any(new[k] != self.settings[k] for k in MODE_SETTINGS)
        self.settings = new
        if mode_changed:
            # The round being read carries on; the new mode starts on Next
            self.mode.close()
            self.mode = build_mode(self)
            if self.phase == 'gameOver':
                self.phase = 'init'
        self._touch()
        await self._broadcast_state()

    async def reset_scores(self, player_id: str):
        """Zero everyone's score. Host only, like the other room-wide controls."""
        self._require_host(player_id)
        for p in self.players.values():
            p.reset_scores()
        self._touch()
        await self._broadcast_state()

    async def next_round(self, player_id: str):
        """Abandon whatever is in progress and play the next question."""
        self._require_host(player_id)
        if self.phase == 'generating':
            raise RoomError('A question is already being generated.')

        if self.mode.finished:
            self._start_new_game()
        self.mode.validate()

        previous = self.round
        # Decided before the round is cleared, so the room can say "bonus next"
        self.mode.preparing = self.mode.upcoming()
        if previous is not None:
            previous.close()
        self.round = None
        self.phase = 'generating'
        self._touch()
        await self._broadcast_state()

        mode = self.mode
        try:
            try:
                new_round = await mode.next_round(previous)
            finally:
                mode.preparing = None
        except RoomError as e:
            self.phase = 'init'
            await self._emit('error', {'message': str(e)})
            await self._broadcast_state()
            return
        except Exception as e:
            logger.exception('Question generation failed in room %s', self.code)
            self.phase = 'init'
            await self._emit('error', {'message': f'Could not generate a question: {e}'})
            await self._broadcast_state()
            return

        # The host may have changed the mode while we waited on synthesis
        if self.phase != 'generating' or self.mode is not mode:
            if new_round is not None:
                new_round.close()
            if self.phase == 'generating':
                self.phase = 'init'
                await self._broadcast_state()
            return

        if new_round is None:
            self.phase = 'gameOver'
            await self._emit('gameOver', self._game_over_payload())
            await self._broadcast_state()
            return

        self.round = new_round
        self.phase = 'round'
        await new_round.start()

    # The tossup-only name, kept for callers that predate bonuses
    next_tossup = next_round

    def _start_new_game(self):
        """Next after a scrimmage ends: the following packet of the same set,
        or another random one."""
        old = self.mode
        if isinstance(old, Scrimmage) and self.settings.get('packetNumber') and old.packet_count:
            self.settings['packetNumber'] = old.packet_number % old.packet_count + 1
        old.close()
        self.mode = build_mode(self)

    async def pause(self, player_id: str):
        self._require_host(player_id)
        if self.round is None or self.phase != 'round':
            raise RoomError('There is nothing to pause.')
        await self.round.pause()
        self._touch()

    async def resume(self, player_id: str):
        self._require_host(player_id)
        if self.round is None or self.phase != 'round':
            raise RoomError('The audio is not paused.')
        await self.round.resume()
        self._touch()

    async def audio_ended(self, player_id: str):
        """Fallback for clips with no alignment, where the server cannot
        know the audio length: the host's browser reports the end."""
        self._require_host(player_id)
        if self.round is not None and self.phase == 'round':
            await self.round.audio_ended()

    # ------------------------------------------------------------------
    # Player actions, passed to the round
    # ------------------------------------------------------------------

    def _require_round(self) -> Round:
        if self.round is None or self.phase != 'round':
            raise RoomError('There is no question being played.')
        return self.round

    async def buzz(self, player_id: str):
        self._require_player(player_id)
        if self.round is None or self.phase != 'round':
            raise RoomError('You cannot buzz right now.')
        await self.round.buzz(player_id)

    async def answer(self, player_id: str, given: str):
        self._require_player(player_id)
        if self.round is None or self.phase != 'round':
            raise RoomError('It is not your turn to answer.')
        await self.round.answer(player_id, given)

    async def answer_voice(self, player_id: str, transcribe) -> Optional[str]:
        self._require_player(player_id)
        if self.round is None or self.phase != 'round':
            raise RoomError('It is not your turn to answer.')
        return await self.round.answer_voice(player_id, transcribe)

    async def toggle_result(self, player_id: str, part: Optional[int] = None):
        self._require_player(player_id)
        if self.round is None or self.phase != 'round':
            raise RoomError('You can only change a result once the answer is shown.')
        await self.round.toggle_result(player_id, part)

    async def _judge(self, answer_line: str, given: str):
        """(directive, directed_prompt) for an answer; rejects if the checker fails."""
        try:
            verdict = await self._check(answer_line, given)
        except Exception:
            logger.exception('Answer check failed in room %s', self.code)
            return 'reject', None
        if isinstance(verdict, dict):
            directive = verdict.get('directive') or 'reject'
            prompt = verdict.get('directedPrompt') if directive == 'prompt' else None
            return directive, prompt or None
        return verdict or 'reject', None

    # ------------------------------------------------------------------
    # Snapshots
    # ------------------------------------------------------------------

    def snapshot(self) -> dict:
        """Everything a browser needs to draw the room. Sent whole after every
        transition so a reconnecting client needs no history."""
        data = {
            'code': self.code,
            'state': self.state,
            'serverTime': time.time(),
            'hostId': self.host_id,
            'players': [p.to_dict() for p in self.players.values()],
            'settings': dict(self.settings),
            'mode': self.mode.kind,
            'progress': self.mode.progress(),
            'roundKind': self.round.kind if self.round is not None else None,
            'tossup': None,
            'bonus': None,
            'playback': None,
            'buzzerId': None,
            'answerPending': False,
            'timer': None,
        }
        if self.round is not None:
            data.update(self.round.snapshot())
        return data

    def _game_over_payload(self) -> dict:
        progress = self.mode.progress() or {}
        return {
            'setName': progress.get('setName'),
            'packet': progress.get('packet'),
            'players': sorted((p.to_dict() for p in self.players.values()),
                              key=lambda p: p['total'], reverse=True),
        }

    async def send_catch_up(self, player_id: str):
        """Bring one browser up to date after it joins or reconnects."""
        await self._emit('state', self.snapshot(), to=player_id)
        if self.round is not None:
            await self._emit('audio', self.round.audio_payload(), to=player_id)
            reveal = self.round.reveal_payload()
            if reveal is not None:
                await self._emit('reveal', reveal, to=player_id)

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------

    async def _broadcast_state(self):
        await self._emit('state', self.snapshot())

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
        if self.round is not None:
            self.round.close()
        self.mode.close()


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
