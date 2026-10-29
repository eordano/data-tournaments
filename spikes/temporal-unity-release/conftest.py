"""Prefer temporalio's time-skipping test environment (a real Java test server whose clock jumps while every workflow is blocked on timers); fall back to a live `temporal server start-dev` on localhost:7233.

Under this repo's macOS agent sandbox the time-skipping binary aborts with `CSunMiscSignal.create() failed. errno: 1 Operation not permitted`; then the dev server is wrapped via WorkflowEnvironment.from_client(), timers run in real time, and tests read `env.supports_time_skipping` to shrink durations.
"""

from __future__ import annotations

import pytest
import pytest_asyncio
from temporalio.client import Client
from temporalio.testing import WorkflowEnvironment

DEV_SERVER_TARGET = "localhost:7233"


@pytest_asyncio.fixture(scope="session")
async def env():
    try:
        env = await WorkflowEnvironment.start_time_skipping()
    except RuntimeError as ts_err:
        try:
            client = await Client.connect(DEV_SERVER_TARGET)
        except Exception:
            pytest.fail(
                "Neither the time-skipping test server could start "
                f"({ts_err}) nor is a dev server running at {DEV_SERVER_TARGET}. "
                "Run: nix run nixpkgs#temporal-cli -- server start-dev"
            )
        env = WorkflowEnvironment.from_client(client)
    yield env
    await env.shutdown()
