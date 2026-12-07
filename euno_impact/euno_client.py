"""Euno's public REST API (/api/v1), the only Euno interface this package uses."""
import csv
import io
from dataclasses import dataclass
from urllib.parse import urlencode, urlsplit

import requests

PAGE_SIZE = 500
MAX_PAGES = 20
URIS_PER_QUERY = 100
REQUEST_TIMEOUT_SECONDS = 120


class EunoApiError(RuntimeError):
    """Euno rejected a request or could not be reached."""


@dataclass(frozen=True)
class EunoSettings:
    api_url: str
    app_url: str
    account_id: int
    api_key: str
    persona: str | None = None


def eql_string(value: str) -> str:
    return "'" + value.replace("\\", "\\\\").replace("'", "\\'") + "'"


def uri_in_clause(uris: list[str]) -> str:
    return f"uri in ({', '.join(eql_string(uri) for uri in uris)})"


class EunoClient:
    def __init__(self, settings: EunoSettings, session: requests.Session | None = None):
        self._settings = settings
        self._session = session or requests.Session()
        self._session.headers["Authorization"] = f"Bearer {settings.api_key}"
        if settings.persona:
            self._session.headers["X-Euno-Persona"] = settings.persona
        self._base = f"{settings.api_url.rstrip('/')}/api/v1/accounts/{settings.account_id}"

    def search(self, eql: str, properties: list[str]) -> list[dict]:
        resources = []
        for page in range(1, MAX_PAGES + 1):
            params = [("eql", eql), ("page", page), ("page_size", PAGE_SIZE)] + [("properties", p) for p in properties]
            batch = self._get_json("/resources", params)["resources"]
            resources += batch
            if len(batch) < PAGE_SIZE:
                return resources
        raise EunoApiError(f"More than {PAGE_SIZE * MAX_PAGES} resources match: {eql}")

    def search_uris(self, uris: list[str], eql: str) -> set[str]:
        """The subset of uris that match eql."""
        matching = set()
        for start in range(0, len(uris), URIS_PER_QUERY):
            chunk = uris[start:start + URIS_PER_QUERY]
            matching |= {r["uri"] for r in self.search(f"{uri_in_clause(chunk)} and ({eql})", ["uri"])}
        return matching

    def impacted_resources(self, anchor_uri: str) -> list[dict]:
        response = self._request("/impact-analysis/download", [("uris", anchor_uri)])
        return list(csv.DictReader(io.StringIO(response.text)))

    def submit_code_analysis(self, body: dict) -> dict:
        return self._send("POST", "/code-analyses", json=body).json()

    def get_code_analysis(self, analysis_id: str) -> dict:
        return self._get_json(f"/code-analyses/{analysis_id}", [])

    def resource_url(self, uri: str) -> str:
        query = urlencode({"accountId": self._settings.account_id, "view": "graph", "URI": uri, "resourceId": uri,
                           "section": "About"})
        return f"{self._settings.app_url.rstrip('/')}/data-model?{query}"

    def search_url(self, eql: str) -> str:
        query = urlencode({"accountId": self._settings.account_id, "filterMode": "eql", "eql": eql})
        return f"{self._settings.app_url.rstrip('/')}/data-model?{query}"

    def _get_json(self, path: str, params: list[tuple]) -> dict:
        return self._request(path, params).json()

    def _request(self, path: str, params: list[tuple]) -> requests.Response:
        return self._send("GET", path, params=params)

    def _send(self, method: str, path: str, **kwargs) -> requests.Response:
        return send(self._session, method, f"{self._base}{path}", **kwargs)


def only_account_id(api_url: str, api_key: str) -> int:
    """The account an API key belongs to, when it belongs to exactly one (a service account key does)."""
    session = requests.Session()
    session.headers["Authorization"] = f"Bearer {api_key}"
    account_ids = send(session, "GET", f"{api_url.rstrip('/')}/api/v1/me").json().get("account_ids") or []
    if len(account_ids) != 1:
        raise EunoApiError(f"The API key can use {len(account_ids)} accounts, so set the Euno account ID.")
    return account_ids[0]


def send(session: requests.Session, method: str, url: str, **kwargs) -> requests.Response:
    try:
        response = session.request(method, url, timeout=REQUEST_TIMEOUT_SECONDS, **kwargs)
    except requests.RequestException as error:
        raise EunoApiError(f"Could not reach Euno: {error}") from error
    if response.status_code >= 400:
        raise EunoApiError(f"Euno returned {response.status_code} for {urlsplit(url).path}: {response.text[:500]}")
    return response
