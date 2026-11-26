"""Progress of a job whose size is only discovered while it runs, as a percentage that never goes backwards.

Self-contained: stdlib only, no I/O. The caller says how much each piece of work is worth, marks pieces done
and reads `percent`. Work found later (a retry, another round) is declared with `add_total`, which holds the
percentage where it is instead of letting it drop - a bar that goes backwards reads as a bug to the user.
"""

from __future__ import annotations


class WeightedProgress:
    """Weighted completion of a job. Weights are relative to each other; their unit does not matter."""

    def __init__(self, total: float = 1.0) -> None:
        self._total = max(float(total), 1.0)
        self._done = 0.0
        self._percent = 0  # high-water mark: the highest percentage reached so far

    @property
    def total(self) -> float:
        return self._total

    @property
    def done(self) -> float:
        return self._done

    @property
    def percent(self) -> int:
        """0 to 99 while the job runs. 100 is the caller's to report, once the job has actually finished."""
        return self._percent

    def add_total(self, weight: float) -> None:
        """Declare work that was not known when the job started, for example another round after a retry."""
        if weight > 0:
            self._total += weight
            self._recompute()

    def complete(self, weight: float) -> None:
        """Mark `weight` worth of work finished."""
        if weight > 0:
            self._done = min(self._done + weight, self._total)
            self._recompute()

    def seconds_remaining(self, elapsed_seconds: float) -> int | None:
        """How long the rest may take, extrapolated from the work done so far.

        None while there is nothing to extrapolate from. The estimate is only as good as the weights, but it
        self-corrects: every completed piece re-bases it on what this run has actually cost.
        """
        if self._done <= 0 or elapsed_seconds <= 0 or self._done >= self._total:
            return None
        return max(1, round(elapsed_seconds * (self._total - self._done) / self._done))

    def _recompute(self) -> None:
        reached = int(100 * self._done / self._total) if self._total else 0
        self._percent = max(self._percent, min(reached, 99))
