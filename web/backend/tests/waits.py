"""How the web tests wait: for the thing itself, never for a number of seconds.

A result must not depend on how fast a busy machine ran something, so every wait here looks
for what it needs and gives up only after :data:`PATIENCE`, which is there to end a hang.
What has to stay blocked while a test looks at it waits on a ``hold`` (a fixture in
conftest.py), not on a sleep."""

from __future__ import annotations

import time
from collections.abc import Callable
from typing import Any

PATIENCE = 600  # seconds before a wait gives up on a hang; no test's outcome depends on it

OVER = ("done", "failed", "cancelled")


def wait_until(look: Callable[[], Any], what: str | Callable[[], Any] = "it") -> Any:
    """What ``look()`` returns once that is true, however long the machine takes. ``what``
    (or what it returns) names the wait if it never comes."""
    deadline = time.monotonic() + PATIENCE
    while True:
        got = look()
        if got:
            return got
        assert time.monotonic() < deadline, \
            f"still waiting for {what() if callable(what) else what}"
        time.sleep(0.01)


def wait_job(client, job_id: str, *, until: tuple[str, ...] = OVER, headers=None) -> dict:
    """The job as the API tells it, once its status is one of ``until``."""
    job: dict = {}

    def there() -> bool:
        nonlocal job
        job = client.get(f"/api/jobs/{job_id}", headers=headers).json()
        return job["status"] in until

    wait_until(there, lambda: f"job {job_id}: {job}")
    return job
