"""A tossup: read aloud, first buzz answers, powers and negs.

States, in the order a tossup moves through them:

    playTossup  the audio is being read
    grace       the audio has finished; players may still buzz for a few seconds
    buzzed      one player holds the buzz and is typing or speaking an answer
    revealed    the tossup is over and the answer is showing

A spoken answer arrives as a recording rather than text. While it is being
transcribed the answer timer is paused and `answer_pending` is set, so the
buzzer is not timed out for the round trip to the speech service.
"""

import logging
from dataclasses import dataclass, field
from typing import Callable, Awaitable, Optional

from game.base import Player, RoomError, Round, timer_snapshot
from game.text import audio_duration, is_power, mark_text, power_mark_offset
from timer import PausableTimer

logger = logging.getLogger(__name__)

# The single-player page negs a wrong answer even after the audio has finished.
# Rooms keep that rule for parity; set this to False for tournament rules.
NEG_AFTER_AUDIO = True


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
    # Older questions whose audio the server aged out when this one was made
    expired_ids: list = field(default_factory=list)
    # Final verdict on each player's answer, in buzz order, so it can be
    # overridden after the reveal: {player_id: {'correct', 'power', 'neg_counts'}}
    results: dict = field(default_factory=dict)

    @classmethod
    def from_data(cls, data: dict) -> 'Tossup':
        sync_map = data.get('syncMap') or {}
        text = data.get('text') or ''
        return cls(
            id=data['id'],
            text=text,
            answer=data.get('answer') or '',
            set_name=data.get('setName') or '',
            audio_path=data['audioPath'],
            sync_map=sync_map,
            power_pos=power_mark_offset(text),
            duration=audio_duration(sync_map),
            expired_ids=list(data.get('expiredIds') or []),
        )


class TossupRound(Round):

    kind = 'tossup'

    def __init__(self, room, data: dict, number: int, packet_index: Optional[int] = None):
        super().__init__(room, number, packet_index)
        self.tossup = Tossup.from_data(data)
        self.grace_timer = PausableTimer(room.grace_seconds)
        self.answer_timer = PausableTimer(room.answer_seconds)
        self.buzzer_id: Optional[str] = None
        # True while the buzzer's recording is out being transcribed
        self.answer_pending = False
        self._resume_state = 'playTossup'

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------

    async def start(self):
        for p in self.room.players.values():
            p.locked_out = False
        self.state = 'playTossup'
        self.reading.start(self.tossup.duration, self.room.start_lead, self._on_audio_ended)
        await self.room._emit('audio', self.audio_payload())
        await self.room._broadcast_state()

    def close(self):
        super().close()
        self.grace_timer.stop()
        self.answer_timer.stop()
        self.reading.tracker.pauseAudio()

    @property
    def converted(self) -> bool:
        """Someone holds a correct answer on this tossup."""
        return any(r['correct'] and not r.get('voided_by') for r in self.tossup.results.values())

    # ------------------------------------------------------------------
    # Host controls
    # ------------------------------------------------------------------

    @property
    def can_pause(self) -> bool:
        return self.state == 'playTossup'

    async def audio_ended(self):
        if self.state == 'playTossup' and self.tossup.duration is None:
            await self._on_audio_ended()

    # ------------------------------------------------------------------
    # Player actions
    # ------------------------------------------------------------------

    async def buzz(self, player_id: str):
        """First buzz to arrive wins; everything is decided before the first
        await, so arrival order on the event loop is the tie-break."""
        player = self.room._require_player(player_id)
        if self.state not in ('playTossup', 'grace'):
            raise RoomError('You cannot buzz right now.')
        if player.locked_out:
            raise RoomError('You already answered this tossup.')
        if self.state == 'playTossup' and self.reading.paused:
            raise RoomError('The audio is paused.')

        position = self.reading.position()
        if self.state == 'playTossup':
            self.reading.pause()
        else:
            self.grace_timer.pause()

        self.tossup.buzz_position = position
        self._resume_state = self.state
        self.state = 'buzzed'
        self.buzzer_id = player_id
        self.room._touch()
        self.answer_timer.start(on_finish=self._on_answer_timeout)
        await self.room._broadcast_state()

    async def answer(self, player_id: str, given: str):
        """The buzzer typed an answer."""
        self._require_answering(player_id)
        self.answer_timer.stop()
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
        self.answer_timer.pause()
        self.answer_pending = True
        self.room._touch()
        await self.room._broadcast_state()

        given = None
        try:
            given = (await transcribe() or '').strip()
        except Exception:
            logger.exception('Transcription failed in room %s', self.room.code)

        # The room may have moved on (host pressed Next, buzzer left) meanwhile
        if not self.current or self.state != 'buzzed' or self.buzzer_id != player_id or not self.answer_pending:
            return None
        self.answer_pending = False

        if not given:
            self.answer_timer.resume()
            await self.room._broadcast_state()
            if given is None:
                raise RoomError('Could not transcribe your answer. Type it instead.')
            raise RoomError('Nothing was heard. Type your answer instead.')

        self.answer_timer.stop()
        await self._judge(player_id, given)
        return given

    def _require_answering(self, player_id: str):
        if self.state != 'buzzed' or player_id != self.buzzer_id:
            raise RoomError('It is not your turn to answer.')
        if self.answer_pending:
            raise RoomError('Your spoken answer is still being transcribed.')

    async def _judge(self, player_id: str, given: str):
        directive, directed_prompt = await self.room._judge(self.tossup.answer, given)
        # The room may have moved on (host pressed Next) during the check
        if not self.current or self.state != 'buzzed' or self.buzzer_id != player_id:
            return
        await self._resolve_answer(player_id, given, directive, directed_prompt)

    async def on_player_left(self, player_id: str):
        # A buzzer who walks away should not hold the room hostage
        if self.state == 'buzzed' and self.buzzer_id == player_id:
            await self._resolve_answer(player_id, '', 'reject')

    # ------------------------------------------------------------------
    # Internal transitions
    # ------------------------------------------------------------------

    async def _resolve_answer(self, player_id: str, given: str, directive: str,
                              directed_prompt: Optional[str] = None):
        room = self.room
        player = room.players[player_id]
        self.answer_pending = False
        power = is_power(self.tossup.sync_map, self.tossup.power_pos, self.tossup.buzz_position)

        if directive == 'prompt':
            self.answer_timer.start(on_finish=self._on_answer_timeout)
            await room._emit('result', {
                'playerId': player_id, 'given': given, 'verdict': 'prompt', 'points': 0,
                'directedPrompt': directed_prompt,
            })
            await room._broadcast_state()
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
            await room._emit('result', {
                'playerId': player_id, 'given': given, 'verdict': 'accept',
                'power': power, 'points': points,
            })
            await self._reveal()
            return

        # Rejected, or the answer timer ran out. In a room the buzzer is out
        # for the rest of the tossup and rebuzzing is for everyone else. Solo
        # has nobody else, so there rebuzzing means the player may buzz again,
        # as the single-player page always allowed.
        player.locked_out = not (room.solo and room.settings['allowRebuzz'])
        neg_counts = self._neg_counts()
        self.tossup.results[player_id] = {
            'correct': False, 'power': power, 'neg_counts': neg_counts,
        }
        points = 0
        if neg_counts:
            player.negs += 1
            points = -5
        await room._emit('result', {
            'playerId': player_id, 'given': given, 'verdict': 'reject', 'points': points,
        })

        can_continue = room.settings['allowRebuzz'] and any(
            p.connected and not p.locked_out for p in room.players.values()
        )
        if not can_continue:
            await self._reveal()
            return

        # Everyone else picks up from where the audio stopped
        self.buzzer_id = None
        self.state = self._resume_state
        if self.state == 'playTossup':
            self.reading.resume()
        else:
            self.grace_timer.resume()
        await room._broadcast_state()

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

    async def toggle_result(self, player_id: str, part: Optional[int] = None):
        """Flip a player's own verdict once the answer is showing, for when
        the checker got it wrong. Scores move as if the other verdict had
        been given at the time of the buzz.

        Only one buzz can win a tossup. With rebuzzing on, a neg that is
        overturned to correct means every later buzz on this tossup should
        never have happened, so those are voided and their points taken
        back. Flipping the same answer back to wrong restores them.
        """
        room = self.room
        player = room._require_player(player_id)
        if self.state != 'revealed':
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
            other, other_player = results[pid], room.players.get(pid)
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
        room._touch()

        await room._emit('result', {
            'playerId': player_id, 'given': None, 'override': True,
            'verdict': 'accept' if result['correct'] else 'reject',
            'power': result['power'], 'points': points,
            'voided': voided, 'restored': restored,
        })
        await room._broadcast_state()

    async def _on_audio_ended(self):
        if not self.current or self.state != 'playTossup':
            return
        self.state = 'grace'
        self.room._touch()
        self.grace_timer.start(on_finish=self._reveal)
        await self.room._broadcast_state()

    async def _on_answer_timeout(self):
        if self.current and self.state == 'buzzed' and self.buzzer_id:
            await self._resolve_answer(self.buzzer_id, '', 'reject')

    async def _reveal(self):
        if not self.current or self.state == 'revealed':
            return
        self.close()
        self.state = 'revealed'
        self.buzzer_id = None
        self.answer_pending = False
        t = self.tossup
        t.marked_text = mark_text(t.text, t.sync_map, t.power_pos, t.buzz_position)
        self.room._touch()
        await self.room._emit('reveal', self.reveal_payload())
        await self.room._broadcast_state()

    # ------------------------------------------------------------------
    # Snapshots
    # ------------------------------------------------------------------

    def snapshot(self) -> dict:
        timer = None
        if self.state == 'grace':
            timer = timer_snapshot('grace', self.grace_timer)
        elif self.state == 'buzzed' and not self.answer_pending:
            timer = timer_snapshot('answer', self.answer_timer)
        t = self.tossup
        return {
            'tossup': {
                'id': t.id,
                'setName': t.set_name,
                'audioPath': t.audio_path,
                'number': self.number,
                'results': {
                    pid: {'correct': r['correct'], 'power': r['power'],
                          'voided': bool(r.get('voided_by'))}
                    for pid, r in t.results.items()
                },
            },
            'playback': self.reading.snapshot(self.state == 'playTossup'),
            'buzzerId': self.buzzer_id,
            'answerPending': self.answer_pending,
            'timer': timer,
        }

    def audio_payload(self) -> dict:
        t = self.tossup
        return {
            'kind': 'tossup',
            'roundId': t.id,
            'id': t.id,
            'setName': t.set_name,
            'audioPath': t.audio_path,
            'syncMap': t.sync_map,
            'powerMarkPos': t.power_pos,
            'duration': t.duration,
            'expiredIds': list(t.expired_ids),
        }

    def reveal_payload(self) -> Optional[dict]:
        if self.state != 'revealed':
            return None
        t = self.tossup
        return {
            'kind': 'tossup',
            'roundId': t.id,
            'tossupId': t.id,
            'text': t.marked_text,
            'answer': t.answer,
            'setName': t.set_name,
            'buzzPosition': t.buzz_position,
        }
