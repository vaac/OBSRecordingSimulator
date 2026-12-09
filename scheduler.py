"""Schedule decode timestamps against an independently anchored live clock."""

import math
import time


class Scheduler:
    def __init__(self, initial_seconds, initial_speed, live_speed, burst_seconds=0):
        self.transition = initial_seconds
        self.initial_speed = initial_speed
        self.live_speed = live_speed
        self.live = False
        self.burst_seconds = burst_seconds
        self.anchor = time.monotonic()

    def deadline(self, media_time):
        now = time.monotonic()
        entered_live = not self.live and media_time >= self.transition
        if entered_live:
            self.live = True
            self.anchor = now
        speed = self.live_speed if self.live else self.initial_speed
        if not speed:
            return now, entered_live
        offset = (media_time - self.transition if self.live else media_time) / speed
        if self.live and self.burst_seconds:
            offset = math.ceil(offset / self.burst_seconds) * self.burst_seconds
        deadline = self.anchor + offset
        if deadline < now - 0.05:
            self.anchor = now - offset
            deadline = now
        return deadline, entered_live
