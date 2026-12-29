"""Minimal Apify client: start an actor, wait, read its dataset, and say if anything went wrong."""

from __future__ import annotations

import time
from dataclasses import dataclass, field

import requests

_API = "https://api.apify.com/v2"
_TERMINAL = {"SUCCEEDED", "FAILED", "ABORTED", "TIMED-OUT"}


@dataclass
class Run:
    items: list = field(default_factory=list)
    complete: bool = True        # False = some data may be missing, so never read [] as "nobody"
    cost_usd: float = 0.0
    problem: str = ""


class Apify:
    def __init__(self, token: str, *, poll_s: float = 5, timeout_s: float = 1800):
        # Token goes in a header, not the URL, so it cannot leak through an error message.
        self._session = requests.Session()
        self._session.headers["Authorization"] = f"Bearer {token}"
        self._poll, self._timeout = poll_s, timeout_s

    def _call(self, method: str, path: str, **kw):
        resp = self._session.request(method, f"{_API}{path}", timeout=60, **kw)
        resp.raise_for_status()
        return resp.json()

    def run(self, actor: str, body: dict, max_usd: float) -> Run:
        """Run `actor` with Apify itself enforcing `max_usd`. Never raises for a failed run."""
        try:
            run = self._call("POST", f"/acts/{actor}/runs", json=body,
                             params={"maxTotalChargeUsd": f"{max_usd:.4f}"})["data"]
        except (requests.RequestException, KeyError, ValueError) as exc:
            return Run(complete=False, problem=f"{actor} did not start: {_describe(exc)}")

        deadline = time.monotonic() + self._timeout
        while run.get("status") not in _TERMINAL and time.monotonic() < deadline:
            time.sleep(self._poll)
            try:
                run = self._call("GET", f"/actor-runs/{run['id']}")["data"]
            except (requests.RequestException, KeyError, ValueError):
                continue                          # a blip while polling is not a failed run

        out = Run(cost_usd=float(run.get("usageTotalUsd") or 0))
        if run.get("status") != "SUCCEEDED":
            out.complete, out.problem = False, f"{actor} ended {run.get('status') or 'without a status'}"
        try:
            while True:
                page = self._call("GET", f"/datasets/{run['defaultDatasetId']}/items",
                                  params={"offset": len(out.items), "limit": 1000, "format": "json"})
                out.items += page
                if len(page) < 1000:
                    return out
        except (requests.RequestException, KeyError, ValueError, TypeError) as exc:
            out.complete, out.problem = False, f"{actor} results were cut short: {_describe(exc)}"
            return out


def _describe(exc: Exception) -> str:
    status = getattr(getattr(exc, "response", None), "status_code", None)
    hint = {401: " (check APIFY_TOKEN)", 402: " (out of Apify credit)", 403: " (token lacks access)"}.get(status, "")
    return f"HTTP {status}{hint}" if status else type(exc).__name__
