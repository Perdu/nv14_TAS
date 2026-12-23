"""Comparison for published replay records, not search population ordering."""
from __future__ import annotations

import math

# A billionth of a score unit is well below meaningful movement, but above
# round-off from equivalent floating-point traces. Frame/tick scores are exact.
RECORD_SCORE_EPSILON = 1e-9


def record_improves(candidate: tuple, incumbent: tuple | None) -> bool:
    """Lexicographic improvement, ignoring numerical noise in score fields.

    Named-splice completion ranks wrap their objective tuple in another tuple.
    Keep the raw scores for search ranking, verification, and diagnostics.
    Compare against the last accepted record, never a succession of noisy ties.
    """
    if incumbent is None:
        return True
    for new, old in zip(candidate, incumbent):
        if isinstance(new, tuple) and isinstance(old, tuple):
            if record_improves(new, old):
                return True
            if record_improves(old, new):
                return False
        elif new != old:
            if (isinstance(new, (int, float)) and isinstance(old, (int, float))
                    and math.isclose(new, old, rel_tol=0.0,
                                     abs_tol=RECORD_SCORE_EPSILON)):
                continue
            return new < old
    return len(candidate) < len(incumbent)
