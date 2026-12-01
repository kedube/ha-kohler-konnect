"""How long each valve zone has been running, for the time-left attributes.

The valve stops a zone once it has run for its `maximumRunTime`, and it times the **zone**,
not the outlet: the clock starts when the zone goes from nothing flowing to something
flowing, and moving between outlets within the zone does not reset it
(`docs/protocol/gcs_valve.md` §4.1). Nothing on the wire reports the valve's own clock, so
this keeps one from the messages it sees.

A clock starts only on a start this process saw: the zone reported idle, then running. A
zone first seen already running (at startup, or after `forget` on a reconnect) is not
timed, and readers get None until it stops and starts again.
"""

from __future__ import annotations

import time

__all__ = ["ZoneClock"]


class ZoneClock:
    """A monotonic start time for each zone that is running water."""

    def __init__(self) -> None:
        self._since: dict[int, float] = {}
        # Each zone's last known state; absent until reported.
        self._running: dict[int, bool] = {}

    def update(self, flowing: dict[int, bool]) -> None:
        """Apply one valve snapshot: zone -> whether water is running in it.

        A zone counts as running when it has outlets open and is not paused — the same
        reading the valve's own timer uses.
        """
        now = time.monotonic()
        for zone, running in flowing.items():
            was = self._running.get(zone)
            self._running[zone] = running
            if not running:
                self._since.pop(zone, None)
            elif was is False:
                self._since.setdefault(zone, now)

    def flowing_for(self, zone: int) -> float | None:
        """Seconds the zone has been running, or None if it is idle or not being timed."""
        started = self._since.get(zone)
        return None if started is None else time.monotonic() - started

    def forget(self) -> None:
        """Drop every clock and state. After a reconnect the gap makes any duration
        meaningless, and a zone still running then started at an unknown time."""
        self._since.clear()
        self._running.clear()
