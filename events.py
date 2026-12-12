"""Motion event timing in seconds on a single video stream's presentation clock."""
from dataclasses import dataclass

CONTEXT_SECONDS = 15
PART_MOTION_SECONDS = 60


@dataclass
class Event:
    first: float
    last: float

    @property
    def start(self):
        return self.first - CONTEXT_SECONDS

    @property
    def end(self):
        return self.last + CONTEXT_SECONDS


class EventClock:
    """Confirm motion from consecutive samples and split sustained events with overlap."""
    def __init__(self):
        self.active = None
        self.pending = None
        self.previous_positive = False
        self.part_boundary = None

    def observe(self, t, positive):
        closed = None
        if self.active and t > self.active.end:
            # A candidate before the deadline may be confirmed by this sample.
            bridges_deadline = positive and self.pending is not None and self.pending <= self.active.end
            if not bridges_deadline:
                closed, self.active = self.active, None
                self.part_boundary = None

        if positive and self.previous_positive:
            if self.active is None:
                self.active = Event(self.pending if self.pending is not None else t, t)
            self.active.last = t
            self.pending = None
            if self.part_boundary is None and t >= self.active.first + PART_MOTION_SECONDS:
                self.part_boundary = t
        else:
            self.pending = t if positive else None
        self.previous_positive = positive
        boundary = self.part_boundary
        if boundary is not None and self.active.last > boundary and t >= boundary + CONTEXT_SECONDS:
            # The segment containing this observation provides post-roll for
            # the old part. Retain the same handoff's pre-roll for the next part.
            closed = Event(self.active.first, boundary)
            self.active = Event(boundary, self.active.last)
            self.part_boundary = None
        return closed

    def history_cutoff(self, newest):
        # Keep one second beyond the inactive pre-roll for segment timestamp rounding.
        cutoff = newest - CONTEXT_SECONDS - 1
        if self.active:
            cutoff = min(cutoff, self.active.start)
        if self.pending is not None:
            cutoff = min(cutoff, self.pending - CONTEXT_SECONDS)
        return cutoff
