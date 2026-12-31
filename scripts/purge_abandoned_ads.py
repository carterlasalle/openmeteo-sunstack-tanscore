"""Delete abandoned CAMS reanalysis requests from the ADS queue.

A killed run cannot delete its own requests. They stay queued, and a full queue
rejects every later request for the dataset.
"""

from __future__ import annotations

import os
from datetime import UTC, datetime, timedelta
from typing import Protocol, cast

from ecmwf.datastores import Client

DATASET = "cams-global-reanalysis-eac4"
# Longer than a client outside calibration waits for one request. Calibration
# runs are serialized, so none of them holds a request when this script starts.
ABANDONED_AFTER = timedelta(minutes=30)


class _Jobs(Protocol):
    @property
    def json(self) -> dict[str, list[dict[str, str]]]: ...


class _Queue(Protocol):
    def get_jobs(self, *, limit: int, status: str) -> _Jobs: ...
    def delete(self, *job_ids: str) -> object: ...


def purge(client: _Queue, now: datetime) -> int:
    """Delete queued requests that no run waits for; return how many."""
    stale: list[str] = []
    for job in client.get_jobs(limit=100, status="accepted").json["jobs"]:
        created = datetime.fromisoformat(job["created"])
        if created.tzinfo is None:
            created = created.replace(tzinfo=UTC)
        if job["processID"] == DATASET and now - created > ABANDONED_AFTER:
            stale.append(job["jobID"])
    if stale:
        _ = client.delete(*stale)
    return len(stale)


def main() -> None:
    client = Client(url=os.environ["CDSAPI_URL"], key=os.environ["CDSAPI_KEY"])
    print(f"Deleted {purge(cast('_Queue', cast(object, client)), datetime.now(UTC))} abandoned requests")


if __name__ == "__main__":
    main()
