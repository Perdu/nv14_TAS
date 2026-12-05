"""Named-splice result colours reflect frame priority and the end-splice rule."""
from __future__ import annotations

import io
import sys

import pytest

from nv14_cli import _print_user_splice_progress


class TTY(io.StringIO):
    def isatty(self) -> bool:
        return True


def _render(monkeypatch, comparisons: str, *, level: str | None = '08-1',
            tag: str = 'summary:pending', color: bool = True,
            tty: bool = True, stage: str = '722') -> str:
    output = TTY() if tty else io.StringIO()
    monkeypatch.setattr(sys, 'stdout', output)
    _print_user_splice_progress(
        f"[auto:user-splice:{tag}] {stage!r}: pending (saved); "
        "splice: frame 710; full run: frame 717; " + comparisons,
        level_identifier=level, color=color,
    )
    return output.getvalue()


@pytest.mark.parametrize('comparison,expected', [
    ('+0 frames saved, +0 px saved (min-x)', None),
    ('+0 frames saved, -0.5 px saved (min-x)', '31'),
    ('-1 frames saved, +5 px saved (min-x)', '31'),
    ('-4 frames saved, -2 px saved (min-x)', '31'),
    ('-2 frames saved', '31'),
    ('+0 frames saved, -4.2e-10 px saved (min-x)', '31'),
    ('+0 frames saved, -0 px saved (min-x)', None),
    ('+3 frames saved, -1.47613 px saved (min-x)', '32'),
    ('+2 frames saved, -0.1 px saved (min-x)', '32'),
    ('+1 frames saved, -0.1 px saved (min-x)', '33'),
    ('+1 frames saved, +0 px saved (min-x)', '32'),
    ('+1 frames saved, +1 px saved (min-x)', '32'),
    ('+7 frames saved, +0.2 px saved (min-x)', '32'),
    ('+2 frames saved', '32'),
    ('+1 frames saved', '32'),
    ('+0 frames saved, +2.5e-10 px saved (min-x)', '33'),
    ('+0 frames saved, +1.25 px saved (min-x)', '33'),
    ('+0 frames saved, position dx +50 px, dy +3 px (not scored)', None),
    ('+0 frames saved, +5 velocity gained (max-vx)', None),
])
def test_pending_result_gain_colours(monkeypatch, comparison, expected):
    output = _render(monkeypatch, f'vs best run: {comparison}')
    assert output.startswith('['), output
    assert '\x1b[33m[auto:' not in output
    assert '\x1b[33m[08-' not in output
    if expected is None:
        assert '\x1b[33m' not in output
        assert '\x1b[32m' not in output
        assert '\x1b[31m' not in output
    else:
        assert f'vs best run: \x1b[{expected}m' in output


def test_each_comparison_is_coloured_independently(monkeypatch):
    output = _render(
        monkeypatch, 'vs input run: +2 frames saved, +1 px saved (max-x); '
        'vs best run: +0 frames saved, +0.2 px saved (max-x); '
        'vs previous best run: +0 frames saved, -0.25 px saved (max-x); '
        'vs registered run: +0 frames saved, +0 px saved (max-x)',
        tag='summary:propagated',
    )
    assert 'vs input run: \x1b[32m' in output
    assert 'vs best run: \x1b[33m' in output
    assert 'vs previous best run: \x1b[31m' in output
    assert 'vs registered run: \x1b[33m' not in output
    assert 'vs registered run: \x1b[32m' not in output
    assert '\x1b[39m' in output


def test_no_level_id_uses_same_gain_colours(monkeypatch):
    output = _render(monkeypatch,
                     'vs best run: +0 frames saved, +0.02 px saved (min-x)',
                     level=None)
    assert 'vs best run: \x1b[33m' in output


def test_true_absolute_best_remains_green_but_comparisons_follow_gain_rule(monkeypatch):
    sink = TTY()
    monkeypatch.setattr(sys, 'stdout', sink)
    _print_user_splice_progress(
        "[auto:hybrid:gain:absolute] 'end': new absolute best; frame 120; "
        "vs input run: +0 frames saved, +0.5 px saved (max-x); "
        "vs previous absolute best: +0 frames saved, +0 px saved (max-x)",
        color=True, level_identifier='08-1',
    )
    output = sink.getvalue()
    assert output.startswith('\x1b[32m')
    assert 'vs input run: \x1b[32m' in output
    assert 'vs previous absolute best: \x1b[39m' in output
    assert output.endswith('\x1b[0m\n')


@pytest.mark.parametrize('tty,color', [(True, False), (False, True)])
def test_plain_logs_stay_ansi_free(monkeypatch, tty, color):
    output = _render(monkeypatch,
                     'vs best run: +0 frames saved, +0.4 px saved (min-x)',
                     tty=tty, color=color)
    assert '\x1b[' not in output


@pytest.mark.parametrize('comparison,normal_colour', [
    ('+3 frames saved, -1.47613 px saved (min-x)', '32'),
    ('+1 frames saved, -0.5 px saved (min-x)', '33'),
    ('+0 frames saved, +0.15976 px saved (min-exit-distance)', '33'),
    ('+1 frames saved, +0 px saved (min-exit-distance)', '32'),
])
def test_end_splice_any_positive_gain_is_green(monkeypatch, comparison, normal_colour):
    normal = _render(monkeypatch, f'vs best run: {comparison}', stage='722')
    assert f'vs best run: \x1b[{normal_colour}m' in normal
    ended = _render(monkeypatch, f'vs best run: {comparison}', stage='end')
    assert 'vs best run: \x1b[32m' in ended


@pytest.mark.parametrize('comparison', [
    '+0 frames saved, +0 px saved (min-exit-distance)',
    '+0 frames saved, -0.1 px saved (min-exit-distance)',
    '-1 frames saved, +2 px saved (min-exit-distance)',
])
def test_end_no_positive_gain_is_white_or_red(monkeypatch, comparison):
    output = _render(monkeypatch, f'vs best run: {comparison}', stage='end')
    assert 'vs best run: \x1b[32m' not in output
    assert 'vs best run: \x1b[33m' not in output
    if comparison.startswith(('-1', '+0 frames saved, -')):
        assert 'vs best run: \x1b[31m' in output
    else:
        assert 'vs best run: \x1b[31m' not in output


def test_stage_end_detected_in_hybrid_gain_and_completed_replay(monkeypatch):
    sink = TTY()
    monkeypatch.setattr(sys, 'stdout', sink)
    _print_user_splice_progress(
        "[auto:hybrid:gain:input] 'end': improves input only; frame 100; "
        "vs input run: +0 frames saved, +1.5 px saved (min-exit-distance); "
        "vs previous absolute best: +0 frames saved, +0 px saved (min-exit-distance)",
        color=True, level_identifier='08-1',
    )
    assert 'vs input run: \x1b[32m' in sink.getvalue()
    assert 'vs previous absolute best: \x1b[39m' in sink.getvalue()
    sink.seek(0)
    sink.truncate(0)
    _print_user_splice_progress(
        "[auto:user-splice] improved verified final replay (end); "
        "verified completed frames 1278 -> 1278; "
        "final-goal comparison (informational): frame 1277; "
        "vs previous best run: +0 frames saved, +0.2 px saved (min-exit-distance); "
        "absolute stage best unchanged; saved",
        color=True, level_identifier='08-1',
    )
    output = sink.getvalue()
    assert output.startswith('\x1b[33m')  # Still not an absolute-stage-best event.
    assert 'vs previous best run: \x1b[32m' in output
    assert output.endswith('\x1b[0m\n')


def test_end_is_not_inferred_from_later_goal_description(monkeypatch):
    output = _render(monkeypatch,
                     "next 'end' (goal not reached); vs best run: "
                     "+0 frames saved, +0.3 px saved (max-x)", stage='722')
    assert 'vs best run: \x1b[33m' in output
    assert 'vs best run: \x1b[32m' not in output


def test_temporary_end_splice_pixels_alone_are_green(monkeypatch):
    sink = TTY()
    monkeypatch.setattr(sys, 'stdout', sink)
    _print_user_splice_progress(
        "[auto:user-splice:temporary] round 1 stage 5/5 'end': new stage best; "
        "frame 120; vs best run: +0 frames saved, +0.3 px saved (min-exit-distance)",
        color=True, level_identifier='08-1',
    )
    output = sink.getvalue()
    assert output.startswith('\x1b[33m')  # The event colour stays unchanged.
    assert 'vs best run: \x1b[32m' in output


@pytest.mark.parametrize('stage', ['722', 'end'])
def test_red_negative_gain_overrides_success_event_colour(monkeypatch, stage):
    sink = TTY()
    monkeypatch.setattr(sys, 'stdout', sink)
    _print_user_splice_progress(
        f"[auto:hybrid:gain:absolute] {stage!r}: new absolute best; frame 120; "
        "vs previous absolute best: -1 frames saved, +0.8 px saved (max-x); "
        "vs input run: +0 frames saved, -0.2 px saved (max-x)",
        color=True, level_identifier='08-1',
    )
    output = sink.getvalue()
    assert output.startswith('\x1b[32m')  # The event header is still green.
    assert 'vs previous absolute best: \x1b[31m' in output
    assert 'vs input run: \x1b[31m' in output
    assert output.count('\x1b[32m') >= 1  # Event colour is restored after each comparison.
    assert output.endswith('\x1b[0m\n')


@pytest.mark.parametrize('tty,color', [(True, False), (False, True)])
def test_red_losses_are_plain_when_colour_disabled(monkeypatch, tty, color):
    output = _render(monkeypatch,
                     'vs best run: +0 frames saved, -0.5 px saved (min-x)',
                     tty=tty, color=color)
    assert '\x1b[' not in output
