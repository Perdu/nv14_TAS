"""Compare multiple-jump endpoint candidate evaluation with the old fallback.

Run from optimiser/: python benchmarks/bench_multiple_jumps.py
Uses identical deterministic candidates and verifies full result parity before
measuring. Times exclude proposal generation, worker setup and search overhead.
"""
from __future__ import annotations

import argparse
from dataclasses import replace
from pathlib import Path
import random
from statistics import median
import sys
from time import perf_counter

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from nv14_endpoint import EndpointEvaluator, EndpointGoal, RequiredJump
from tests.test_required_jump_region import ALL, ORIGIN, floor_level, replay
from tests.test_no_drone_detection import scene


def candidates(source, end, count, seed):
    rng = random.Random(seed)
    yield tuple(source)
    for _ in range(count - 1):
        frames = list(source)
        for _ in range(rng.randint(1, 5)):
            index = rng.randint(0, end)
            item = frames[index]
            field = rng.choice(('left', 'right', 'jump'))
            frames[index] = replace(item, **{field: not getattr(item, field)})
        yield tuple(frames)


def compare(name, level, source, goal, count, repetitions):
    inputs = tuple(candidates(source[:goal.target_frame + 1], goal.target_frame, count, 7462))
    native = EndpointEvaluator(level, goal)
    old = EndpointEvaluator(level, goal)
    old._reference_required = True  # reproduce the former evaluate() dispatch
    for frames in inputs:
        assert native.evaluate(frames) == old.evaluate(frames), name
    elapsed = [[], []]
    for run in range(repetitions):
        # Alternate order to reduce systematic warm-cache bias.
        for index in (range(2) if run % 2 == 0 else (1, 0)):
            evaluator = (old, native)[index]
            start = perf_counter()
            for frames in inputs:
                evaluator.evaluate(frames)
            elapsed[index].append(perf_counter() - start)
    baseline, fast = map(median, elapsed)
    print(f'{name:24s} reference {baseline:.4f}s  native {fast:.4f}s  '
          f'{baseline/fast:.2f}x  ({count/fast:,.0f} candidates/s)')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--candidates', type=int, default=300)
    parser.add_argument('--repetitions', type=int, default=3)
    args = parser.parse_args()
    if min(args.candidates, args.repetitions) < 1:
        parser.error('counts must be positive')
    jumps = (RequiredJump(ORIGIN, (5, 5)), RequiredJump(ORIGIN, (60, 60)))
    level, source = floor_level(), replay(count=120)
    compare('Fixed frame, jumps', level, source,
            EndpointGoal(119, required_jumps=jumps), args.candidates, args.repetitions)
    compare('Earliest arrival, jumps', level, source,
            EndpointGoal(119, 'earliest-arrival', target_region=ALL, required_jumps=jumps),
            args.candidates, args.repetitions)
    level, source = scene()
    jumps = (RequiredJump((90, 93, 325, 327), (11, 11)),
             RequiredJump((549, 551, 325, 327), (194, 194)))
    compare('Fixed frame, jumps+drone', level, source,
            EndpointGoal(210, required_jumps=jumps,
                         required_drone_events=((6, (27, 27)), (6, (196, 196)))),
            args.candidates, args.repetitions)
    compare('Earliest, jumps+drone', level, source,
            EndpointGoal(210, 'earliest-arrival', target_region=(0, 800, 0, 600),
                         required_jumps=jumps,
                         required_drone_events=((6, (27, 27)), (6, (196, 196)))),
            args.candidates, args.repetitions)


if __name__ == '__main__':
    main()
