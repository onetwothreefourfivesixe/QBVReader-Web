"""Timing primitives for the room engine.

Both classes are plain asyncio objects with no knowledge of the transport. The
room owns one of each and drives them from its state transitions; the server
loop that Quart runs is the only loop they ever touch.
"""

import asyncio
import time
from typing import Awaitable, Callable, Optional


class PausableTimer:
    '''
    A countdown that can be paused, resumed, and stopped, and that fires a
    callback if it runs all the way down.

    Attributes:
        paused (bool): Indicates if the timer is paused.
        seconds_passed (float): Number of seconds that have elapsed while unpaused.
        stopped (bool): Indicates if the timer is stopped.
        duration (float): Length of the current countdown in seconds.

    Methods:
        start(duration, on_finish) -> asyncio.Task: Start a countdown in the background.
        start_timer(duration) -> bool: Await a countdown directly.
        pause(): Pause the timer.
        resume(): Resume the timer.
        stop(): Stop the timer, cancelling the callback.
        remaining -> float: Seconds left on the countdown.
        deadline -> float | None: Wall-clock time the countdown will end, or None while paused.
    '''

    TICK = 0.1

    def __init__(self, duration: float = 0):
        self.duration = float(duration)
        self.paused = False
        self.seconds_passed = 0.0
        self.stopped = False
        self._task: Optional[asyncio.Task] = None
        self._last_tick: Optional[float] = None
        self._generation = 0

    # ------------------------------------------------------------------
    # Running
    # ------------------------------------------------------------------

    def start(self, duration: Optional[float] = None,
              on_finish: Optional[Callable[[], Awaitable[None]]] = None) -> asyncio.Task:
        """Start counting down in a background task.

        Any countdown already running is stopped first so a timer never fires
        twice for one transition. `on_finish` is awaited only if the countdown
        reaches zero without being stopped.

        The timer is fully armed when this returns: `running`, `remaining` and
        `deadline` describe the new countdown at once, so a snapshot sent
        straight after start() shows a live countdown rather than a frozen one.
        """
        self.stop()
        generation = self._arm(duration)

        async def run():
            finished = await self._count_down(generation)
            if finished and on_finish is not None:
                await on_finish()

        self._task = asyncio.create_task(run())
        return self._task

    async def start_timer(self, duration: Optional[float] = None) -> bool:
        """Count down `duration` seconds, honouring pause and stop.

        Returns True if the countdown ran to completion and False if it was
        stopped early.
        """
        return await self._count_down(self._arm(duration))

    def _arm(self, duration: Optional[float]) -> int:
        if duration is not None:
            self.duration = float(duration)
        self.seconds_passed = 0.0
        self.stopped = False
        self.paused = False
        self._last_tick = time.monotonic()
        # A countdown left over from an earlier start() sees the number change
        # and gives up, whatever state it was in when it was replaced.
        self._generation += 1
        return self._generation

    async def _count_down(self, generation: int) -> bool:
        while True:
            if self.stopped or generation != self._generation:
                return False
            self._accrue()
            left = self.duration - self.seconds_passed
            if left <= 0:
                return True
            await asyncio.sleep(min(self.TICK, left))

    def _accrue(self):
        """Add the real time elapsed since the last tick, unless paused, so a
        busy event loop cannot stretch the countdown."""
        now = time.monotonic()
        if not self.paused and self._last_tick is not None:
            self.seconds_passed += now - self._last_tick
        self._last_tick = now

    # ------------------------------------------------------------------
    # Control
    # ------------------------------------------------------------------

    def pause(self):
        if not self.paused:
            # Count the time up to this moment, not to the last tick
            self._accrue()
            self.paused = True

    def resume(self):
        if self.paused:
            self.paused = False
            self._last_tick = time.monotonic()

    def stop(self):
        self.stopped = True
        self.paused = False
        task = self._task
        self._task = None
        if task is not None and not task.done() and task is not asyncio.current_task():
            task.cancel()

    # ------------------------------------------------------------------
    # Inspection
    # ------------------------------------------------------------------

    @property
    def running(self) -> bool:
        return self._task is not None and not self._task.done() and not self.stopped

    @property
    def remaining(self) -> float:
        passed = self.seconds_passed
        if self.running and not self.paused and self._last_tick is not None:
            passed += time.monotonic() - self._last_tick
        return max(0.0, self.duration - passed)

    @property
    def deadline(self) -> Optional[float]:
        """Wall-clock time (epoch seconds) at which the countdown ends.

        None while paused, since the end is not yet known. Clients use this to
        draw a countdown without having to be told every tick.
        """
        if not self.running or self.paused:
            return None
        return time.time() + self.remaining


class AudioTracker:
    '''
    Tracks where in the tossup audio every player should be, using the server's
    clock as the single source of truth.

    Methods:
        playAudio(lead): Start tracking; playback begins `lead` seconds from now.
        pauseAudio(): Pause the audio playback.
        resumeAudio(): Resume the paused audio playback.
        getPlaybackPosition() -> float: Current playback position in seconds.
        reset(): Reset the tracker to its initial state.
    '''

    def __init__(self):
        self.start_time: Optional[float] = None
        self.paused_time = 0.0  # Total paused duration
        self.is_paused = False
        self.pause_start: Optional[float] = None  # When the pause started

    def playAudio(self, lead: float = 0.0):
        """Begin tracking. With a positive `lead`, the position starts negative
        and reaches zero `lead` seconds from now, which gives every browser
        time to receive the message and preload the file before the first
        word is spoken."""
        self.start_time = time.time() + lead
        self.paused_time = 0.0
        self.is_paused = False
        self.pause_start = None

    def pauseAudio(self):
        if self.start_time is not None and not self.is_paused:
            self.is_paused = True
            self.pause_start = time.time()

    def resumeAudio(self):
        if self.is_paused:
            self.paused_time += time.time() - self.pause_start
            self.is_paused = False
            self.pause_start = None

    def getPlaybackPosition(self) -> float:
        if self.start_time is None:
            return 0.0
        if self.is_paused:
            return self.pause_start - self.start_time - self.paused_time
        return time.time() - self.start_time - self.paused_time

    @property
    def started(self) -> bool:
        return self.start_time is not None

    def reset(self):
        self.start_time = None
        self.paused_time = 0.0
        self.is_paused = False
        self.pause_start = None
