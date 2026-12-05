"""What every round shares: players, the error type, audio playback, and the
interface the room drives a round through."""

from dataclasses import dataclass
from typing import TYPE_CHECKING, Optional

from timer import AudioTracker, PausableTimer

if TYPE_CHECKING:  # pragma: no cover
    from game.room import Room


class RoomError(Exception):
    """A player asked for something the rules do not allow right now."""


@dataclass
class Player:
    id: str
    name: str
    powers: int = 0
    tens: int = 0
    negs: int = 0
    bonus_points: int = 0
    bonuses_heard: int = 0
    connected: bool = True
    locked_out: bool = False

    @property
    def total(self) -> int:
        return self.powers * 15 + self.tens * 10 - self.negs * 5 + self.bonus_points

    @property
    def ppb(self) -> Optional[float]:
        if not self.bonuses_heard:
            return None
        return round(self.bonus_points / self.bonuses_heard, 2)

    def reset_scores(self):
        self.powers = self.tens = self.negs = 0
        self.bonus_points = self.bonuses_heard = 0

    def to_dict(self) -> dict:
        return {
            'id': self.id,
            'name': self.name,
            'powers': self.powers,
            'tens': self.tens,
            'negs': self.negs,
            'bonusPoints': self.bonus_points,
            'bonusesHeard': self.bonuses_heard,
            'ppb': self.ppb,
            'total': self.total,
            'connected': self.connected,
            'lockedOut': self.locked_out,
        }


class Reading:
    """One clip being read aloud, on the server's clock.

    The tracker says where in the audio every browser should be; the end
    timer fires when the last aligned word has been spoken. Clips without an
    alignment have no known duration, and the host's browser reports the end.
    """

    def __init__(self):
        self.tracker = AudioTracker()
        self.end_timer = PausableTimer()
        self.duration: Optional[float] = None

    def start(self, duration: Optional[float], lead: float, on_end):
        self.duration = duration
        self.tracker.playAudio(lead=lead)
        if duration is not None:
            self.end_timer.start(duration + lead, on_end)
        else:
            self.end_timer.stop()

    def pause(self):
        self.tracker.pauseAudio()
        self.end_timer.pause()

    def resume(self):
        self.tracker.resumeAudio()
        self.end_timer.resume()

    def stop(self):
        """Stop where it is; the position stays readable."""
        self.end_timer.stop()
        self.tracker.pauseAudio()

    @property
    def paused(self) -> bool:
        return self.tracker.is_paused

    @property
    def started(self) -> bool:
        return self.tracker.started

    def position(self) -> float:
        position = self.tracker.getPlaybackPosition()
        if self.duration is not None:
            position = min(position, self.duration)
        return max(0.0, position)

    def snapshot(self, playing: bool) -> Optional[dict]:
        if not self.started:
            return None
        return {
            'position': self.tracker.getPlaybackPosition(),
            'playing': playing and not self.paused,
            'duration': self.duration,
        }


def timer_snapshot(kind: str, timer: PausableTimer) -> dict:
    """A countdown as browsers draw it. `deadline` is None while paused;
    `duration` is the full length, for drawing how much is left."""
    return {
        'kind': kind,
        'remaining': timer.remaining,
        'deadline': timer.deadline,
        'duration': timer.duration,
    }


class Round:
    """One question being played. Subclasses: TossupRound, BonusRound.

    A round never outlives its place in the room: after every await it checks
    `self.current` before touching state, because the host may have moved on.
    """

    kind = ''

    def __init__(self, room: 'Room', number: int, packet_index: Optional[int] = None):
        self.room = room
        self.number = number
        # Position in a scrimmage packet, or None for a random question
        self.packet_index = packet_index
        self.state = ''
        self.reading = Reading()

    @property
    def current(self) -> bool:
        return self.room.round is self

    @property
    def revealed(self) -> bool:
        return self.state == 'revealed'

    # Lifecycle ----------------------------------------------------------
    async def start(self):
        raise NotImplementedError

    def close(self):
        """Stop every timer. Called when the room moves on or shuts down."""
        self.reading.end_timer.stop()

    # Host controls --------------------------------------------------------
    @property
    def can_pause(self) -> bool:
        return False

    async def pause(self):
        if not self.can_pause or self.reading.paused:
            raise RoomError('There is nothing to pause.')
        self.reading.pause()
        await self.room._broadcast_state()

    async def resume(self):
        if not self.can_pause or not self.reading.paused:
            raise RoomError('The audio is not paused.')
        self.reading.resume()
        await self.room._broadcast_state()

    async def audio_ended(self):
        """The host's browser says the clip finished (unaligned audio only)."""

    # Player actions ---------------------------------------------------------
    async def buzz(self, player_id: str):
        raise RoomError('There is no buzzing on a bonus.')

    async def answer(self, player_id: str, given: str):
        raise RoomError('You cannot answer right now.')

    async def answer_voice(self, player_id: str, transcribe):
        raise RoomError('Voice answers are only for tossups. Type your answer.')

    async def toggle_result(self, player_id: str, part: Optional[int] = None):
        raise RoomError('There is nothing to change.')

    async def on_player_left(self, player_id: str):
        """A player's last tab closed. The room broadcasts afterwards."""

    # Snapshots ---------------------------------------------------------------
    def snapshot(self) -> dict:
        """Fields merged into the room snapshot."""
        return {}

    def audio_payload(self) -> Optional[dict]:
        """The clip being read, for the 'audio' message."""
        return None

    def reveal_payload(self) -> Optional[dict]:
        return None
