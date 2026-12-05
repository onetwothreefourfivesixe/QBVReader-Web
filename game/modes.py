"""Game modes: what the room reads next when the host presses Next.

    tossups    random tossups matching the difficulty and subject filters
    bonuses    random bonuses matching the same filters
    scrimmage  one packet in order: its 20 tossups, each followed by its
               bonus when somebody got the tossup

A mode only chooses and prepares questions; the rounds it returns run the
game. It reaches qbreader and speech synthesis through the room's source.
"""

import asyncio
import logging
import random
from typing import Optional

from game.base import RoomError, Round
from game.bonus import BonusRound
from game.tossup import TossupRound

logger = logging.getLogger(__name__)

MODES = ('tossups', 'bonuses', 'scrimmage')
TOSSUPS_PER_GAME = 20


class Mode:
    kind = ''

    def __init__(self, room):
        self.room = room
        self.finished = False
        # What kind of round is being prepared while the room is generating
        self.preparing: Optional[str] = None

    def upcoming(self) -> Optional[str]:
        """What Next would play from here, when the mode can tell."""
        return None

    def validate(self):
        """Raise RoomError if the mode cannot start with these settings."""

    async def next_round(self, previous: Optional[Round]) -> Optional[Round]:
        """The next round to play, or None when the game is over."""
        raise NotImplementedError

    def progress(self) -> Optional[dict]:
        return None

    def close(self):
        """Drop any work prepared ahead of time."""


class RandomTossups(Mode):
    kind = 'tossups'

    async def next_round(self, previous):
        data = await self.room.source.random_tossup(dict(self.room.settings))
        self.room.tossups_read += 1
        return TossupRound(self.room, data, number=self.room.tossups_read)


class RandomBonuses(Mode):
    kind = 'bonuses'

    async def next_round(self, previous):
        data = await self.room.source.random_bonus(dict(self.room.settings))
        self.room.bonuses_read += 1
        return BonusRound(self.room, data, number=self.room.bonuses_read)


class Scrimmage(Mode):
    """One packet, read in order.

    While a tossup is read, the next tossup and this tossup's bonus are
    synthesized in the background so the room rarely waits on speech
    synthesis. A bonus prepared for a tossup that goes dead is thrown away.
    """

    kind = 'scrimmage'

    def __init__(self, room, set_name: str, packet_number: Optional[int]):
        super().__init__(room)
        self.set_name = set_name
        self.packet_number = packet_number
        self.packet_count: Optional[int] = None
        self.tossups: Optional[list] = None
        self.bonuses: list = []
        self.index = -1                 # packet position of the latest tossup started
        self.bonus_played: set = set()  # tossup positions whose bonus has been read
        self.used_bonuses: set = set()  # positions in self.bonuses already read
        self.current_kind: Optional[str] = None
        self._prepared: dict = {}       # key -> asyncio.Task of synthesized data
        self._load_lock = asyncio.Lock()

    def validate(self):
        if not self.set_name:
            raise RoomError('Choose a set for the scrimmage first.')

    # ------------------------------------------------------------------
    # The packet
    # ------------------------------------------------------------------

    async def _load(self):
        async with self._load_lock:
            if self.tossups is not None:
                return
            source = self.room.source
            count = await source.num_packets(self.set_name)
            if not count:
                raise RoomError(f'qbreader has no packets for “{self.set_name}”.')
            self.packet_count = count
            if self.packet_number is None:
                self.packet_number = random.randint(1, count)
            elif not 1 <= self.packet_number <= count:
                raise RoomError(f'{self.set_name} only has {count} packets.')
            data = await source.packet(self.set_name, self.packet_number)
            self.tossups = list(data.get('tossups') or [])[:TOSSUPS_PER_GAME]
            self.bonuses = list(data.get('bonuses') or [])
            if not self.tossups:
                raise RoomError(f'Packet {self.packet_number} of {self.set_name} has no tossups.')
            logger.info('Room %s scrimmaging %s packet %s (%d tossups, %d bonuses)',
                        self.room.code, self.set_name, self.packet_number,
                        len(self.tossups), len(self.bonuses))

    def _bonus_for(self, i: int) -> Optional[int]:
        """The bonus that goes with tossup i: the one with the same number,
        or else the first one not yet read."""
        number = self.tossups[i].get('number') or i + 1
        for j, bonus in enumerate(self.bonuses):
            if j not in self.used_bonuses and bonus.get('number') == number:
                return j
        for j in range(len(self.bonuses)):
            if j not in self.used_bonuses:
                return j
        return None

    def _plan(self, previous: Optional[Round]):
        if (isinstance(previous, TossupRound) and previous.packet_index == self.index
                and previous.converted and self.index not in self.bonus_played):
            j = self._bonus_for(self.index)
            if j is not None:
                return ('bonus', self.index, j)
        if self.index + 1 >= len(self.tossups):
            return None
        return ('tossup', self.index + 1, None)

    # ------------------------------------------------------------------
    # Rounds
    # ------------------------------------------------------------------

    async def next_round(self, previous):
        await self._load()
        plan = self._plan(previous)
        if plan is None:
            self.finished = True
            self.close()
            return None

        kind, i, j = plan
        self.preparing = kind
        if kind == 'tossup':
            data = await self._prepare(('tossup', i))
            self.index = i
            self.current_kind = 'tossup'
            self._prepare_ahead(i)
            return TossupRound(self.room, data, number=i + 1, packet_index=i)

        data = await self._prepare(('bonus', j))
        self.bonus_played.add(i)
        self.used_bonuses.add(j)
        self.current_kind = 'bonus'
        # The bonus is read now; get the next tossup ready behind it
        if i + 1 < len(self.tossups):
            self._task(('tossup', i + 1))
        return BonusRound(self.room, data, number=i + 1, packet_index=i)

    def _prepare_ahead(self, i: int):
        if i + 1 < len(self.tossups):
            self._task(('tossup', i + 1))
        j = self._bonus_for(i)
        if j is not None:
            self._task(('bonus', j))

    def _task(self, key) -> asyncio.Task:
        """Start synthesizing a question, or return the task already doing so.
        The reading speed is part of the key so a change takes effect."""
        settings = dict(self.room.settings)
        full_key = (*key, settings.get('readingSpeed'))
        task = self._prepared.get(full_key)
        if task is None or (task.done() and (task.cancelled() or task.exception() is not None)):
            kind, n = key
            source = self.room.source
            coro = (source.synth_tossup(self.tossups[n], settings) if kind == 'tossup'
                    else source.synth_bonus(self.bonuses[n], settings))
            task = asyncio.ensure_future(coro)
            # A prepared question nobody plays must not log a stray error
            task.add_done_callback(lambda t: t.cancelled() or t.exception())
            self._prepared[full_key] = task
        return task

    async def _prepare(self, key):
        task = self._task(key)
        full_key = (*key, self.room.settings.get('readingSpeed'))
        try:
            return await asyncio.shield(task)
        finally:
            if task.done():
                self._prepared.pop(full_key, None)

    def close(self):
        for task in self._prepared.values():
            task.cancel()
        self._prepared.clear()

    def upcoming(self) -> Optional[str]:
        """What Next would play from here: 'tossup', 'bonus', or 'end'.
        None until the packet is loaded."""
        if self.preparing:
            return self.preparing
        if self.tossups is None:
            return None
        plan = self._plan(self.room.round)
        return plan[0] if plan else 'end'

    def progress(self) -> dict:
        return {
            'next': self.upcoming(),
            'setName': self.set_name,
            'packet': self.packet_number,
            'packetCount': self.packet_count,
            'tossup': self.index + 1,
            'tossupCount': len(self.tossups) if self.tossups is not None else TOSSUPS_PER_GAME,
            'kind': self.current_kind,
            'finished': self.finished,
        }


def build_mode(room) -> Mode:
    settings = room.settings
    kind = settings.get('mode')
    if kind == 'bonuses':
        return RandomBonuses(room)
    if kind == 'scrimmage':
        return Scrimmage(room, settings.get('setName') or '', settings.get('packetNumber'))
    return RandomTossups(room)
