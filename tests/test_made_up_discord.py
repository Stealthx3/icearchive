"""How a failing run of the model test is made short enough to read."""

from __future__ import annotations

import random

from tests.made_up_discord import Step, plan, shorten


def test_only_the_steps_that_matter_are_left() -> None:
    steps: list[Step] = [("event", (n,)) for n in range(150)]

    def failure(some: list[Step]) -> str | None:
        """Goes wrong once 20 comes before 77; what it says depends on the other steps."""
        numbers = [n for _, (n,) in some]
        if 20 in numbers and 77 in numbers:
            return f"message {len(some)} is shown"
        return "another mistake" if len(some) < 40 else None

    assert shorten(steps, failure) == [("event", (20,)), ("event", (77,))]


def test_it_stops_in_time() -> None:
    steps: list[Step] = [("event", (n,)) for n in range(8)]
    assert shorten(steps, lambda _some: "always", seconds=0) == steps


def test_a_seed_always_gives_the_same_steps() -> None:
    first, again = (plan(random.Random(7), 150) for _ in range(2))  # noqa: S311
    assert first == again
