"""Run the supervised worker as a separate process."""

import signal
import threading
from uuid import uuid4

from codehead.llm.live_config import configure_live
from codehead.llm.openai_provider import OpenAIProvider
from codehead.persistence.database import Database
from codehead.settings import Settings
from codehead.workflow.worker import WorkerPool
from codehead.workflow.worker_service import WorkerService


def main():
    settings = Settings()
    if not settings.database_configured:
        raise SystemExit("CODEHEAD_DATABASE_URL is required; use npm run dev.")
    database = Database(settings.database_url.get_secret_value(), schema=settings.test_schema)
    owner = "worker-" + uuid4().hex
    live_config, _ = configure_live(settings)
    secrets = tuple(
        value
        for value in (
            settings.command_token.get_secret_value(),
            settings.llm_api_key.get_secret_value(),
            database.engine.url.password,
        )
        if value
    )
    live_provider = (
        OpenAIProvider(
            live_config.offer.model,
            settings.llm_api_key.get_secret_value(),
            live_config.pricing,
            secrets=secrets,
        )
        if live_config
        else None
    )
    service = WorkerService(
        database,
        lease_seconds=settings.worker_lease_seconds,
        step_delay=settings.test_step_delay_seconds,
        secrets=secrets,
        frame_origins=settings.allowed_origins,
        live_config=live_config,
        live_provider=live_provider,
    )
    stopped = threading.Event()
    signal.signal(signal.SIGINT, lambda *_: stopped.set())
    signal.signal(signal.SIGTERM, lambda *_: stopped.set())
    try:
        state = "enabled" if live_config else "unavailable"
        print(f"CodeHead worker connected: two slots, Live {state}.", flush=True)
        with WorkerPool(service, owner=owner) as pool:
            pool.run(stopped, poll_seconds=settings.worker_poll_seconds)
    finally:
        database.close()


if __name__ == "__main__":
    main()
