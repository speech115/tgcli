"""Fake Telegram for `tg` processes a test starts: on when TGCLI_TEST_FAKE is set.

Replaces only `tgcli.session._make_client`, the one place a client is built,
so a real `tg` and the keeper it starts run their whole lifecycle against a
`ConnectingClient`. Each connect appends a line to the file TGCLI_TEST_FAKE
names; a number in TGCLI_TEST_FAKE.delay is how long each dialogs call takes.
"""

import importlib.abc
import importlib.util
import os
import sys
from pathlib import Path

LOG = os.environ.get("TGCLI_TEST_FAKE")


def _install(module) -> None:
    import asyncio
    import datetime as dt

    from tests.conftest import ns
    from tests.fakes.connecting import ConnectingClient

    log = Path(LOG)
    delay = log.with_name(log.name + ".delay")

    class Fake(ConnectingClient):
        async def connect(self):
            with log.open("a") as handle:
                handle.write(f"{os.getpid()}\n")
            await super().connect()

        async def iter_dialogs(self, *args, **kwargs):
            if delay.exists():
                await asyncio.sleep(float(delay.read_text()))
            async for row in super().iter_dialogs(*args, **kwargs):
                yield row

    dialogs = [
        ns(
            id=1,
            name="Alice",
            is_channel=False,
            is_group=False,
            entity=ns(username=None),
            unread_count=0,
            date=dt.datetime(2026, 11, 9, 12, 0, tzinfo=dt.UTC),
        )
    ]
    module._make_client = lambda path, account, mutation_safe=False, updates=False: (
        Fake(dialogs=dialogs)
    )


class _Hook(importlib.abc.MetaPathFinder):
    def find_spec(self, name, path, target=None):
        if name != "tgcli.session":
            return None
        sys.meta_path.remove(self)
        spec = importlib.util.find_spec(name)
        if spec is None or spec.loader is None:
            return spec
        run = spec.loader.exec_module

        def exec_module(module):
            run(module)
            _install(module)

        spec.loader.exec_module = exec_module
        return spec


if LOG:
    sys.meta_path.insert(0, _Hook())
