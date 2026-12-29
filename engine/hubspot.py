"""Minimal HubSpot client. Errors carry a status and category, never the token or a person's data."""

from __future__ import annotations

import time

import requests

_API = "https://api.hubapi.com"


class HubSpotError(RuntimeError):
    pass


class HubSpot:
    def __init__(self, token: str):
        self._session = requests.Session()
        self._session.headers["Authorization"] = f"Bearer {token}"

    def _call(self, method: str, path: str, body=None) -> dict:
        for attempt in range(4):
            try:
                resp = self._session.request(method, _API + path, json=body, timeout=30)
            except requests.RequestException as exc:
                raise HubSpotError(f"no answer ({type(exc).__name__})") from None
            if resp.status_code != 429 or attempt == 3:
                break
            time.sleep(min(float(resp.headers.get("Retry-After") or 2 ** attempt), 30))
        try:
            data = resp.json() if resp.content else {}
        except ValueError:
            data = {}
        if resp.status_code >= 400:
            hint = " (check HUBSPOT_TOKEN and its scopes)" if resp.status_code in (401, 403) else ""
            raise HubSpotError(f"HTTP {resp.status_code} {data.get('category') or ''}".strip() + hint)
        return data

    def contacts_by_email(self, emails: list[str], properties: list[str]) -> dict[str, dict]:
        found = {}
        for i in range(0, len(emails), 100):
            data = self._call("POST", "/crm/v3/objects/contacts/batch/read", {
                "idProperty": "email", "properties": properties, "inputs": [{"id": e} for e in emails[i:i + 100]]})
            for r in data.get("results", []):
                found[(r["properties"].get("email") or "").lower()] = r
            # "Not found" is expected here. Anything else would make an existing contact look new.
            bad = [e for e in data.get("errors", []) if e.get("category") != "OBJECT_NOT_FOUND"]
            if bad:
                raise HubSpotError(f"contact lookup was incomplete ({bad[0].get('category')})")
        return found

    def companies_by_domain(self, domains: list[str]) -> dict[str, str]:
        found = {}
        for i in range(0, len(domains), 50):
            body = {"filterGroups": [{"filters": [{"propertyName": "domain", "operator": "IN",
                                                    "values": domains[i:i + 50]}]}],
                    "properties": ["domain"], "limit": 100}
            while True:
                data = self._call("POST", "/crm/v3/objects/companies/search", body)
                for r in data.get("results", []):
                    found.setdefault((r["properties"].get("domain") or "").lower(), r["id"])
                after = ((data.get("paging") or {}).get("next") or {}).get("after")
                if not after:
                    break
                body["after"] = after
        return found

    def create(self, kind: str, properties: dict) -> str:
        return self._call("POST", f"/crm/v3/objects/{kind}", {"properties": properties})["id"]

    def update_contact(self, contact_id: str, properties: dict) -> None:
        self._call("PATCH", f"/crm/v3/objects/contacts/{contact_id}", {"properties": properties})

    def link(self, contact_id: str, company_id: str) -> None:
        self._call("PUT", f"/crm/v4/objects/contact/{contact_id}/associations/default/company/{company_id}")
