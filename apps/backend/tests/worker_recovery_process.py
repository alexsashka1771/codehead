"""Run one disposable worker and pause it where the test can inject a crash."""

import json
import os
import sys
import threading
import time
from dataclasses import asdict
from pathlib import Path

from codehead.llm.test_provider import TestProvider
from codehead.persistence.database import Database
from codehead.runner.execution import RestrictedProcessRunner
from codehead.workflow.worker import Worker
from codehead.workflow.worker_service import WorkerService

LEASE_SECONDS = 3
CRASH_EXIT_CODE = 23
WORKER_OWNER = "interrupted-worker"
DISPATCH_FILE = "dispatched.json"
CRASH_FILE = "crash-worker"
HOLD_SECONDS = 45


class PausedProvider(TestProvider):
    def __init__(self, root):
        super().__init__(with_files=True)
        self.root = root

    def run(self, request):
        result = super().run(request)
        marker = self.root / DISPATCH_FILE
        staged = marker.with_suffix(".tmp")
        staged.write_text(
            json.dumps({"request": asdict(request), "result": asdict(result)}), encoding="utf-8"
        )
        staged.replace(marker)
        # Keep the response outside the database until the worker is terminated.
        time.sleep(HOLD_SECONDS)
        raise TimeoutError("The recovery test did not interrupt the provider.")


RUNNER_COMMAND = """
import json
import os
import sys
import time
from pathlib import Path

marker = Path(sys.argv[1])
staged = marker.with_suffix('.tmp')
staged.write_text(json.dumps({'pid': os.getpid()}), encoding='utf-8')
staged.replace(marker)
time.sleep(float(sys.argv[2]))
raise SystemExit('The recovery test did not interrupt the Runner.')
"""


class PausedRunner(RestrictedProcessRunner):
    def __init__(self, root):
        super().__init__(workspace_root=root / "runner", timeout_seconds=HOLD_SECONDS)
        self.marker = root / DISPATCH_FILE

    def _commands(self, operation, copy, cache, profile):
        assert operation == "validate_backend"
        return [
            (
                copy,
                [
                    sys.executable,
                    "-I",
                    "-S",
                    "-X",
                    "utf8",
                    "-c",
                    RUNNER_COMMAND,
                    str(self.marker),
                    str(HOLD_SECONDS),
                ],
            )
        ]


def _crash_when_requested(root):
    marker = root / CRASH_FILE
    deadline = time.monotonic() + HOLD_SECONDS
    while time.monotonic() < deadline:
        if marker.is_file():
            os._exit(CRASH_EXIT_CODE)
        time.sleep(0.025)


def main(root, operation):
    assert operation in {"provider", "runner"}
    database = Database(
        os.environ["CODEHEAD_TEST_DATABASE_URL"], schema=os.environ["CODEHEAD_TEST_SCHEMA"]
    )
    try:
        service = WorkerService(
            database,
            lease_seconds=LEASE_SECONDS,
            workspace_root=root / "candidates",
            preview_data_root=root / "preview",
            tool_runner=PausedRunner(root) if operation == "runner" else None,
        )
        threading.Thread(target=_crash_when_requested, args=(root,), daemon=True).start()
        provider = PausedProvider(root) if operation == "provider" else None
        Worker(service, owner=WORKER_OWNER, provider=provider).run_once()
        raise AssertionError("The worker returned before the test could inject a crash.")
    finally:
        database.close()


if __name__ == "__main__":
    main(Path(sys.argv[1]), sys.argv[2])
