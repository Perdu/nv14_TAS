"""Comparison for published replay records, not search population ordering."""
from __future__ import annotations


def record_improves(candidate: tuple, incumbent: tuple | None) -> bool:
    """Strict lexicographic improvement against the last accepted record.

    Use the original score values, including nested completion ranks. Any
    representable improvement counts; an exactly equal score is not a record.
    """
    return incumbent is None or candidate < incumbent
