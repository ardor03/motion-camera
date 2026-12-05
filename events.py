"""Motion event timing in seconds on a single video stream's presentation clock."""
from dataclasses import dataclass


@dataclass
class Event:
    first: float
    last: float

    @property
    def start(self):
        return self.first - 15

    @property
    def end(self):
        return self.last + 15


class EventClock:
    """Two consecutive positive observations confirm the first as the onset."""
    def __init__(self):
        self.active = None
        self.pending = None
        self.previous_positive = False

    def observe(self, t, positive):
        closed = None
        if self.active and t > self.active.end:
            # A candidate before the deadline may be confirmed by this sample.
            bridges_deadline = positive and self.pending is not None and self.pending <= self.active.end
            if not bridges_deadline:
                closed, self.active = self.active, None

        if positive and self.previous_positive:
            if self.active is None:
                self.active = Event(self.pending if self.pending is not None else t, t)
            self.active.last = t
            self.pending = None
        else:
            self.pending = t if positive else None
        self.previous_positive = positive
        return closed
