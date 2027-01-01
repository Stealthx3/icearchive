"""Temporary: which shortened seed never ends?"""

import faulthandler
import random
import sys
import tempfile
from pathlib import Path

from tests.made_up_discord import plan, shorten
from tests.test_store_model_pg import play

faulthandler.dump_traceback_later(200, repeat=True)
root = Path(tempfile.mkdtemp())
found = 0
for seed in (54, 77, 157):

    def failure(steps):  # type: ignore[no-untyped-def]
        global found
        mistake, world = play(steps, root)
        if mistake and "for ever" in mistake and found < 6:
            found += 1
            print(f"SEED {seed}: {mistake}\n{steps}{world.story()[:6000]}", flush=True)
        return mistake

    shorten(plan(random.Random(seed), 150), failure, 90)
    print("done", seed, flush=True)
sys.exit(0)
