"""A bonus: a lead-in and three parts, each read and then answered.

There is no buzzer. Every connected player may type an answer to the part
being read at any moment, and each is scored on their own. A part ends when
every connected player has answered or the answer window after the reading
runs out; its answer is then shown, and the next part starts a few seconds
later.

States, for each part in turn:

    readingPart    the part is being read; answers are open
    answeringPart  the reading has finished; the answer window is running
    partRevealed   the part's answer is showing; the next part starts soon

and once the last part is revealed:

    revealed       the whole bonus is over

Verdicts reach only the player who answered until the part is revealed, so
nobody can read another player's answer off the screen. Bonus points are
added to the scoreboard at that moment for the same reason.
"""

import logging
from dataclasses import dataclass, field
from typing import Optional

from game.base import RoomError, Round, timer_snapshot
from game.text import audio_duration, clean_text
from timer import PausableTimer

logger = logging.getLogger(__name__)

# Answer time restored after a prompt, when less than this is left
PROMPT_SECONDS = 5


@dataclass
class BonusPart:
    text: str             # what is read for this part (the lead-in is in part one)
    answer: str
    value: int
    audio_path: str
    sync_map: dict
    duration: Optional[float]
    # {player_id: {'given', 'correct', 'points'}}
    results: dict = field(default_factory=dict)
    revealed: bool = False

    def public(self, with_results: bool = True) -> dict:
        data = {'value': self.value, 'revealed': self.revealed}
        if self.revealed:
            data['text'] = clean_text(self.text)
            data['answer'] = self.answer
            if with_results:
                data['results'] = {pid: dict(r) for pid, r in self.results.items()}
        return data


class BonusRound(Round):

    kind = 'bonus'

    def __init__(self, room, data: dict, number: int, packet_index: Optional[int] = None):
        super().__init__(room, number, packet_index)
        self.id = data['id']
        self.set_name = data.get('setName') or ''
        self.leadin = data.get('leadin') or ''
        self.expired_ids = list(data.get('expiredIds') or [])
        self.parts = []
        for part in data.get('parts') or []:
            sync_map = part.get('syncMap') or {}
            self.parts.append(BonusPart(
                text=part.get('text') or '',
                answer=part.get('answer') or '',
                value=int(part.get('value') or 10),
                audio_path=part['audioPath'],
                sync_map=sync_map,
                duration=audio_duration(sync_map),
            ))
        if not self.parts:
            raise ValueError('A bonus needs at least one part')
        self.part_index = 0
        self.answer_timer = PausableTimer()
        self.advance_timer = PausableTimer()
        # Players whose answer to the current part is out at the checker
        self.judging: set = set()
        # Players prompted on the current part: {player_id: {'given', 'directedPrompt'}}.
        # Only ever sent to that player.
        self.prompts: dict = {}
        self._close_when_judged = False
        # Players already counted as having heard this bonus, for PPB
        self._heard: set = set()

    @property
    def part(self) -> BonusPart:
        return self.parts[self.part_index]

    @property
    def total_value(self) -> int:
        return sum(p.value for p in self.parts)

    def points_for(self, player_id: str) -> int:
        return sum(p.results.get(player_id, {}).get('points', 0) for p in self.parts if p.revealed)

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------

    async def start(self):
        for p in self.room.players.values():
            p.locked_out = False
        await self._start_part(0)

    def close(self):
        super().close()
        self.answer_timer.stop()
        self.advance_timer.stop()
        self.reading.tracker.pauseAudio()

    async def _start_part(self, index: int):
        if not self.current:
            return
        self.part_index = index
        self.judging = set()
        self.prompts = {}
        self._close_when_judged = False
        self.state = 'readingPart'
        self.reading.stop()
        self.reading.start(self.part.duration, self.room.start_lead, self._on_audio_ended)
        self.room._touch()
        await self.room._emit('audio', self.audio_payload())
        await self.room._broadcast_state()

    async def _next_part(self):
        if self.current and self.state == 'partRevealed' and self.part_index + 1 < len(self.parts):
            await self._start_part(self.part_index + 1)

    # ------------------------------------------------------------------
    # Host controls
    # ------------------------------------------------------------------

    @property
    def can_pause(self) -> bool:
        return self.state == 'readingPart'

    async def audio_ended(self):
        if self.state == 'readingPart' and self.part.duration is None:
            await self._on_audio_ended()

    # ------------------------------------------------------------------
    # Answers
    # ------------------------------------------------------------------

    def _eligible(self) -> list:
        return [p.id for p in self.room.players.values() if p.connected]

    def _everyone_answered(self) -> bool:
        eligible = self._eligible()
        return bool(eligible) and all(pid in self.part.results for pid in eligible)

    async def answer(self, player_id: str, given: str):
        room = self.room
        room._require_player(player_id)
        if self.state not in ('readingPart', 'answeringPart'):
            raise RoomError('You cannot answer right now.')
        part, index = self.part, self.part_index
        if player_id in part.results:
            raise RoomError('You already answered this part.')
        if player_id in self.judging:
            raise RoomError('Your answer is being checked.')

        given = (given or '').strip()
        self.judging.add(player_id)
        room._touch()
        await room._broadcast_state()
        try:
            directive, directed_prompt = await room._judge(part.answer, given) if given else ('reject', None)
        finally:
            self.judging.discard(player_id)

        # The host may have moved on, or the part ended, during the check
        if not self.current or self.part_index != index or self.state not in ('readingPart', 'answeringPart'):
            return

        if directive == 'prompt' and not self._close_when_judged:
            self.prompts[player_id] = {'given': given, 'directedPrompt': directed_prompt}
            if self.state == 'answeringPart' and self.answer_timer.remaining < PROMPT_SECONDS:
                self.answer_timer.start(PROMPT_SECONDS, self._close_part)
            await room._emit('result', {
                'playerId': player_id, 'given': given, 'verdict': 'prompt', 'points': 0,
                'kind': 'bonus', 'part': index, 'directedPrompt': directed_prompt,
            }, to=player_id)
            await room._broadcast_state()
            return

        correct = directive == 'accept'
        prompted = self.prompts.pop(player_id, None)
        part.results[player_id] = {
            'given': given, 'correct': correct, 'points': part.value if correct else 0,
        }
        if prompted:
            # Kept with the result so the reveal can show what was prompted
            part.results[player_id]['prompted'] = prompted['given']
        await room._emit('result', {
            'playerId': player_id, 'given': given, 'verdict': 'accept' if correct else 'reject',
            'points': part.value if correct else 0, 'kind': 'bonus', 'part': index,
        }, to=player_id)

        if self._close_when_judged and not self.judging:
            await self._close_part()
        elif self._everyone_answered():
            await self._close_part()
        else:
            await room._broadcast_state()

    async def on_player_left(self, player_id: str):
        # Nobody waits on a player who is gone
        if self.state in ('readingPart', 'answeringPart') and self._everyone_answered():
            await self._close_part()

    # ------------------------------------------------------------------
    # Internal transitions
    # ------------------------------------------------------------------

    async def _on_audio_ended(self):
        if not self.current or self.state != 'readingPart':
            return
        self.state = 'answeringPart'
        self.room._touch()
        self.answer_timer.start(self.room.bonus_answer_seconds, self._close_part)
        await self.room._broadcast_state()

    async def _close_part(self):
        """Stop taking answers to this part, score it, and show its answer."""
        if not self.current or self.state not in ('readingPart', 'answeringPart'):
            return
        if self.judging:
            # Answers sent in time are still judged; the last one closes the part
            self._close_when_judged = True
            return
        self._close_when_judged = False
        room = self.room
        self.reading.stop()
        self.answer_timer.stop()

        part = self.part
        part.revealed = True
        for pid, result in part.results.items():
            player = room.players.get(pid)
            if player is not None:
                player.bonus_points += result['points']
        for pid in set(self._eligible()) | set(part.results):
            if pid not in self._heard and pid in room.players:
                self._heard.add(pid)
                room.players[pid].bonuses_heard += 1

        self.state = 'partRevealed'
        room._touch()
        await room._emit('bonusPart', {
            'roundId': self.id, 'part': self.part_index, **part.public(),
        })
        if self.part_index + 1 >= len(self.parts):
            await self._finish()
            return
        self.advance_timer.start(room.bonus_part_pause, self._next_part)
        await room._broadcast_state()

    async def _finish(self):
        self.close()
        self.state = 'revealed'
        self.room._touch()
        await self.room._emit('reveal', self.reveal_payload())
        await self.room._broadcast_state()

    async def toggle_result(self, player_id: str, part: Optional[int] = None):
        """Flip a player's own verdict on a part whose answer is showing."""
        room = self.room
        player = room._require_player(player_id)
        index = self.part_index if part is None else part
        if not isinstance(index, int) or not 0 <= index < len(self.parts):
            raise RoomError('There is no such part.')
        target = self.parts[index]
        if not target.revealed:
            raise RoomError('You can only change a result once the answer is shown.')
        result = target.results.get(player_id)
        if result is None:
            raise RoomError('You did not answer this part.')

        player.bonus_points -= result['points']
        result['correct'] = not result['correct']
        result['points'] = target.value if result['correct'] else 0
        player.bonus_points += result['points']
        room._touch()

        await room._emit('result', {
            'playerId': player_id, 'given': None, 'override': True, 'kind': 'bonus', 'part': index,
            'verdict': 'accept' if result['correct'] else 'reject', 'points': result['points'],
        })
        await room._broadcast_state()

    # ------------------------------------------------------------------
    # Snapshots
    # ------------------------------------------------------------------

    def snapshot(self) -> dict:
        timer = None
        if self.state == 'answeringPart':
            timer = timer_snapshot('answer', self.answer_timer)
        elif self.state == 'partRevealed' and self.advance_timer.running:
            timer = timer_snapshot('nextPart', self.advance_timer)
        answered = set(self.judging)
        if self.state in ('readingPart', 'answeringPart'):
            answered |= set(self.part.results)
        return {
            'bonus': {
                'id': self.id,
                'setName': self.set_name,
                'number': self.number,
                'partIndex': self.part_index,
                'partCount': len(self.parts),
                'totalValue': self.total_value,
                'parts': [p.public() for p in self.parts],
                'answered': sorted(answered),
                'judging': sorted(self.judging),
                'points': {pid: self.points_for(pid) for pid in self.room.players},
            },
            'playback': self.reading.snapshot(self.state == 'readingPart'),
            'timer': timer,
        }

    def audio_payload(self) -> dict:
        part = self.part
        return {
            'kind': 'bonus',
            'roundId': self.id,
            'id': f'{self.id}-{self.part_index}',
            'part': self.part_index,
            'setName': self.set_name,
            'audioPath': part.audio_path,
            'syncMap': part.sync_map,
            'powerMarkPos': None,
            'duration': part.duration,
            'expiredIds': list(self.expired_ids) if self.part_index == 0 else [],
        }

    def reveal_payload(self) -> Optional[dict]:
        if self.state != 'revealed':
            return None
        return {
            'kind': 'bonus',
            'roundId': self.id,
            'setName': self.set_name,
            'leadin': clean_text(self.leadin),
            'parts': [dict(p.public(), audioPath=p.audio_path) for p in self.parts],
            'totalValue': self.total_value,
            'points': {pid: self.points_for(pid) for pid in self.room.players},
        }
