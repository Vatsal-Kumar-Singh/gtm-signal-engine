"""Minimal PhantomBuster v2 client. Your LinkedIn session stays in PhantomBuster: this never sees it."""

from __future__ import annotations

import json
import time
from datetime import datetime, timezone

import requests

_API = "https://api.phantombuster.com/api/v2"


class NotLaunched(RuntimeError):
    """PhantomBuster refused the launch, so nothing was sent."""


class Unknown(RuntimeError):
    """We lost track of a run. It may or may not have sent something."""


class PhantomBuster:
    def __init__(self, key: str, *, poll_s: float = 5, timeout_s: float = 900):
        self._session = requests.Session()
        self._session.headers["X-Phantombuster-Key"] = key
        self._poll, self._timeout = poll_s, timeout_s

    def _get(self, path: str, **params) -> dict:
        resp = self._session.get(_API + path, params=params, timeout=60)
        resp.raise_for_status()
        return resp.json()

    def launch(self, agent: str, extra: dict) -> str:
        """Start one run with `extra` added to the Phantom's saved settings for this run only."""
        try:
            resp = self._session.post(f"{_API}/agents/launch", timeout=60, json={
                "id": agent, "bonusArgument": extra, "maxInstanceCount": 1})
        except requests.ConnectTimeout:
            raise NotLaunched("PhantomBuster did not answer") from None
        except requests.RequestException as exc:              # it may have received the request
            raise Unknown(f"no answer to the launch ({type(exc).__name__})") from None
        if 400 <= resp.status_code < 500:
            hint = " (check PHANTOMBUSTER_API_KEY)" if resp.status_code in (401, 403) else ""
            raise NotLaunched(f"launch refused: HTTP {resp.status_code}{hint}")
        try:
            resp.raise_for_status()
            return str(resp.json()["containerId"])
        except (requests.RequestException, ValueError, KeyError, TypeError):
            raise Unknown(f"unclear answer to the launch (HTTP {resp.status_code})") from None

    def wait(self, run_id: str) -> tuple[bool, list[dict]]:
        """(ended cleanly, result rows) once the run is over."""
        deadline = time.monotonic() + self._timeout
        while time.monotonic() < deadline:
            try:
                run = self._get("/containers/fetch", id=run_id)
                if run.get("status") == "launch error":
                    raise NotLaunched("PhantomBuster could not start the Phantom")
                if run.get("status") == "finished":
                    return _clean(run), self._rows(run_id)
            except (requests.RequestException, ValueError):
                pass
            time.sleep(self._poll)
        raise Unknown("the run did not finish in time")

    def latest(self, agent: str) -> tuple[list[dict], datetime] | None:
        """(rows, when) from the Phantom's most recent clean run, or None."""
        runs = [r for r in self._get("/containers/fetch-all", agentId=agent).get("containers", [])
                if r.get("status") == "finished" and _clean(r) and r.get("endedAt")]
        if not runs:
            return None
        run = max(runs, key=lambda r: r["endedAt"])
        ended = run["endedAt"] / (1000 if run["endedAt"] > 1e11 else 1)
        return self._rows(run["id"]), datetime.fromtimestamp(ended, timezone.utc)

    def _rows(self, run_id: str) -> list[dict]:
        result = self._get("/containers/fetch-result-object", id=run_id).get("resultObject")
        data = json.loads(result) if isinstance(result, str) and result.strip() else result
        return [r for r in (data if isinstance(data, list) else [data]) if isinstance(r, dict)]


def _clean(run: dict) -> bool:
    return run.get("exitCode") == 0 and run.get("endType") in (None, "finished")
