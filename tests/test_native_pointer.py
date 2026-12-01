"""The pointer's path and aim. The X server is not touched: these are the two
pure functions that decide where the pointer goes and where the press lands."""

import math
import random

from event_harvester.sources import native_pointer


def test_the_path_ends_exactly_where_it_was_aimed_and_never_jumps():
    """A path that stopped a pixel short would press beside the box, and a
    jump across the screen is the thing the path exists to avoid."""
    for seed in range(40):
        rng = random.Random(seed)
        start = (rng.randint(0, 1919), rng.randint(0, 1079))
        end = (rng.randint(0, 1919), rng.randint(0, 1079))
        path = native_pointer._path(start, end, rng)

        assert path[-1][:2] == end
        here = start
        for x, y, pause in path:
            assert math.hypot(x - here[0], y - here[1]) <= 60, (seed, here, (x, y))
            assert pause > 0
            here = (x, y)
        assert 0.1 <= sum(pause for _x, _y, pause in path) <= 1.6


def test_a_pointer_already_on_the_point_goes_nowhere():
    assert native_pointer._path((300, 400), (300, 400), random.Random(1)) == [(300, 400, 0.0)]


def test_no_two_moves_are_the_same():
    paths = {
        tuple(native_pointer._path((100, 900), (292, 443), random.Random(seed)))
        for seed in range(10)
    }
    assert len(paths) == 10


def test_the_press_stays_inside_the_box_it_was_measured_for():
    rng = random.Random(7)
    spread = native_pointer._AIM_SPREAD_PX
    aims = {native_pointer._aim((292, 443), rng) for _ in range(500)}

    assert all(abs(x - 292) <= spread and abs(y - 443) <= spread for x, y in aims)
    assert len(aims) > 10  # and is not always the same pixel
