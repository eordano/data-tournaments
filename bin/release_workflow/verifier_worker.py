"""Least-privilege worker for independent deployment-receipt verification.

Run this consumer separately from the release worker. It needs the verifier
credential and receipt-ledger database access, but no build or deployment
credential.
"""

from __future__ import annotations

import asyncio
import logging
import os
import sys
from pathlib import Path

from temporalio.client import Client
from temporalio.worker import Worker

_REPO_ROOT = Path(__file__).resolve().parent.parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from bin.release_workflow import activities
from bin.release_workflow.models import DEFAULT_RELEASE_VERIFICATION_TASK_QUEUE

DEFAULT_TARGET = "localhost:7233"
TASK_QUEUE = DEFAULT_RELEASE_VERIFICATION_TASK_QUEUE
VERIFICATION_ACTIVITIES = [activities.verify_deployment_receipt]


async def main() -> None:
    logging.basicConfig(level=logging.INFO)
    target = os.environ.get("TEMPORAL_TARGET", DEFAULT_TARGET)
    client = await Client.connect(target)
    worker = Worker(
        client,
        task_queue=TASK_QUEUE,
        activities=VERIFICATION_ACTIVITIES,
    )
    print(f"verifier worker started on task queue {TASK_QUEUE!r} (server {target})")
    await worker.run()


if __name__ == "__main__":
    asyncio.run(main())
