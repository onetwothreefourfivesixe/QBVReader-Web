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

    # ------------------------------------------------------------------
    # Running
    # ------------------------------------------------------------------

    def start(self, duration: Optional[float] = None,
              on_finish: Optional[Callable[[], Awaitable[None]]] = None) -> asyncio.Task:
        """Start counting down in a background task.

        Any countdown already running is stopped first so a timer never fires
        twice for one transition. `on_finish` is awaited only if the countdown
        reaches zero without being stopped.
        """
        self.stop()

        async def run():
            finished = await self.start_timer(duration)
            if finished and on_finish is not None:
                await on_finish()

        self._task = asyncio.create_task(run())
        return self._task

    async def start_timer(self, duration: Optional[float] = None) -> bool:
        """Count down `duration` seconds, honouring pause and stop.

        Returns True if the countdown ran to completion and False if it was
        stopped early.
        """
        if duration is not None:
            self.duration = float(duration)
        self.seconds_passed = 0.0
        self.stopped = False
        self._last_tick = time.monotonic()

        while self.seconds_passed < self.duration:
            if self.stopped:
                return False
            await asyncio.sleep(self.TICK)
            now = time.monotonic()
            if not self.paused:
                # Measure real elapsed time rather than counting ticks, so a
                # busy event loop cannot stretch the countdown.
                self.seconds_passed += now - self._last_tick
            self._last_tick = now

        return not self.stopped

    # ------------------------------------------------------------------
    # Control
    # ------------------------------------------------------------------

    def pause(self):
        self.paused = True

    def resume(self):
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
        return max(0.0, self.duration - self.seconds_passed)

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
