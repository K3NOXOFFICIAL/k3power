"""Spin latency for manual fans: a duty change is applied only after the target has stayed on the
far side of the applied duty for the configured seconds. A short temperature burst therefore
leaves the fan where it is. The hot override in the backend never waits for this."""

MAX_LATENCY_S = 120


def check_seconds(value, name):
    """Validate one latency setting: a number of seconds in 0..MAX_LATENCY_S."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name} must be a number of seconds, got {value!r}")
    if not 0 <= value <= MAX_LATENCY_S:
        raise ValueError(f"{name} must be 0..{MAX_LATENCY_S} seconds, got {value:g}")
    return float(value)


class Latch:
    """Debounce for one fan's duty. step() returns the duty to apply now. A rise waits up_s, a
    fall waits down_s; a change of direction restarts the wait. A wait of 0 applies at once."""

    def __init__(self, up_s=0.0, down_s=0.0):
        self.up_s = float(up_s)
        self.down_s = float(down_s)
        self.pending = None  # (direction, time the target first moved that way)

    def step(self, applied, target, now):
        if target == applied:
            self.pending = None
            return applied
        direction = 1 if target > applied else -1
        if self.pending is None or self.pending[0] != direction:
            self.pending = (direction, now)
        wait = self.up_s if direction > 0 else self.down_s
        if now - self.pending[1] >= wait:
            self.pending = None
            return target
        return applied
