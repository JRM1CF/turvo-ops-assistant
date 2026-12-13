"""
Turvo API Client - Read-Only

IMPORTANT: Turvo does NOT enforce read-only access for API users. Every Turvo
user with API access must be a super admin, and Turvo ignores the "scope=read"
on the login request (tested in sandbox: a read-scoped token created a task).
So this file is the ONLY thing keeping the integration read-only, and it does
that with a gatekeeper that sits under every request this client sends:

  - The one write-style request allowed is the login request (POST /oauth/token),
    which only fetches an access token and changes no data.
  - Every other request must be a GET (a lookup) to one of the read endpoints
    listed in turvo_endpoints_registry.py (minus BLOCKED_ENDPOINTS). Anything else - POST, PUT, PATCH,
    DELETE, an unknown address, or any server other than Turvo's - is refused
    with ReadOnlyViolation BEFORE it leaves this computer.

Run safety_check.py before every deploy. It scans all the code for anything
that could write to Turvo and live-tests this gatekeeper.

Credentials come from environment variables (.env locally, Secrets on Streamlit
Cloud). They are never hardcoded, logged, or printed.
"""

import os
import re
import time
import threading
from urllib.parse import urlsplit

import requests
from dotenv import load_dotenv

from turvo_endpoints_registry import READ_ENDPOINTS

load_dotenv()

PRODUCTION_URL = "https://publicapi.turvo.com/v1"
SANDBOX_URL = "https://my-sandbox-publicapi.turvo.com/v1"
TURVO_HOSTS = {"publicapi.turvo.com", "my-sandbox-publicapi.turvo.com"}
TOKEN_PATH = "oauth/token"

RETRY_STATUSES = {429, 500, 502, 503, 504}   # Turvo busy or hiccuping: safe to retry a lookup
MAX_ATTEMPTS = 4


class TurvoAuthError(Exception):
    pass


class TurvoAPIError(Exception):
    pass


class ReadOnlyViolation(Exception):
    """Raised when anything tries to send Turvo a request that could change data."""


# ---------------------------------------------------------------------------
# The gatekeeper
# ---------------------------------------------------------------------------

def _template_to_pattern(template):
    """'/shipments/{shipmentId}' -> regex matching 'shipments/<anything but a slash>'."""
    path = template.split("?", 1)[0].strip("/")
    parts = []
    for seg in path.split("/"):
        parts.append(r"[^/]+" if re.fullmatch(r"\{\w+\}", seg) else re.escape(seg))
    return re.compile("^" + "/".join(parts) + "$")


# Read endpoints deliberately left off the allowlist even though they can't
# change data: "Retrieve an API Gateway Key" returns live Turvo API key values,
# which nobody using the app should ever be able to see.
BLOCKED_ENDPOINTS = {"apikeys_keyname_keyName"}

ALLOWED_ENDPOINTS = {k: v for k, v in READ_ENDPOINTS.items() if k not in BLOCKED_ENDPOINTS}
ALLOWED_GET_PATTERNS = [_template_to_pattern(meta["path"]) for meta in ALLOWED_ENDPOINTS.values()]


def check_request_allowed(method, url):
    """Raise ReadOnlyViolation unless this request is the login or an allowlisted lookup."""
    parts = urlsplit(url)
    if parts.scheme != "https" or parts.hostname not in TURVO_HOSTS:
        raise ReadOnlyViolation(f"Blocked: {parts.hostname or url} is not a Turvo API address.")
    if not parts.path.startswith("/v1/"):
        raise ReadOnlyViolation(f"Blocked: unexpected Turvo address {parts.path}.")
    rel = parts.path[len("/v1/"):]
    if any(seg in ("", ".", "..") for seg in rel.split("/")):
        raise ReadOnlyViolation(f"Blocked: malformed Turvo address {parts.path}.")

    method = (method or "").upper()
    if method == "POST" and rel == TOKEN_PATH:
        return                                    # login: fetches a token, changes no data
    if method != "GET":
        raise ReadOnlyViolation(f"Blocked: {method} {parts.path}. This integration is read-only.")
    if not any(p.match(rel) for p in ALLOWED_GET_PATTERNS):
        raise ReadOnlyViolation(f"Blocked: GET {parts.path} is not one of the approved read endpoints.")


class ReadOnlySession(requests.Session):
    """A requests session that runs every outgoing request (including redirects)
    through check_request_allowed before sending it."""

    def send(self, request, **kwargs):
        check_request_allowed(request.method, request.url)
        return super().send(request, **kwargs)


_local = threading.local()


def _session():
    """One guarded session per thread: reuses connections (faster) and stays
    thread-safe for the parallel lookups the sync does."""
    s = getattr(_local, "session", None)
    if s is None:
        s = _local.session = ReadOnlySession()
    return s


# ---------------------------------------------------------------------------
# Client
# ---------------------------------------------------------------------------

class TurvoClient:
    def __init__(self, env=None):
        """
        env: "production" or "sandbox". Defaults to TURVO_ENV, or "sandbox" if unset.
        """
        self.client_id = os.environ.get("TURVO_CLIENT_ID")
        self.client_secret = os.environ.get("TURVO_CLIENT_SECRET")
        self.api_key = os.environ.get("TURVO_API_KEY")
        self.username = os.environ.get("TURVO_USERNAME")
        self.password = os.environ.get("TURVO_PASSWORD")

        env = env or os.environ.get("TURVO_ENV", "sandbox")
        self.base_url = PRODUCTION_URL if env == "production" else SANDBOX_URL

        missing = [
            name for name, val in [
                ("TURVO_CLIENT_ID", self.client_id),
                ("TURVO_CLIENT_SECRET", self.client_secret),
                ("TURVO_API_KEY", self.api_key),
                ("TURVO_USERNAME", self.username),
                ("TURVO_PASSWORD", self.password),
            ] if not val
        ]
        if missing:
            raise TurvoAuthError(
                f"Missing required credentials in environment: {', '.join(missing)}. "
                f"Set them in a .env file (see .env.example)."
            )

        self._access_token = None
        self._refresh_token = None
        self._token_expires_at = 0  # unix timestamp
        self._token_lock = threading.Lock()

    # ------------------------------------------------------------------ #
    # Auth
    # ------------------------------------------------------------------ #
    def _authenticate(self):
        """Request a new access token. (scope=read is sent, but Turvo doesn't enforce it.)"""
        token_url = f"{self.base_url}/{TOKEN_PATH}"
        params = {"client_id": self.client_id, "client_secret": self.client_secret}
        headers = {"x-api-key": self.api_key, "Content-Type": "application/json"}
        body = {
            "grant_type": "password",
            "username": self.username,
            "password": self.password,
            "client_id": self.client_id,
            "client_secret": self.client_secret,
            "scope": "read",
            "type": "business",
        }

        resp = _session().post(token_url, params=params, headers=headers, json=body, timeout=30)
        if resp.status_code != 200:
            raise TurvoAuthError(f"Turvo auth failed ({resp.status_code}): {resp.text}")

        data = resp.json()
        self._access_token = data["access_token"]
        self._refresh_token = data.get("refresh_token")
        # Refresh a bit early (60s buffer) to avoid edge-of-expiry failures
        self._token_expires_at = time.time() + data.get("expires_in", 3600) - 60

    def _ensure_token(self):
        with self._token_lock:
            if not self._access_token or time.time() >= self._token_expires_at:
                self._authenticate()

    # ------------------------------------------------------------------ #
    # Lookups - GET only, through the gatekeeper
    # ------------------------------------------------------------------ #
    def get(self, path, **params):
        """
        Read-only lookup against an approved Turvo endpoint.

        path: endpoint path relative to base_url, e.g. "shipments/list" or "shipments/12345"
        params: query filters. Bracketed Turvo filters can be passed directly
                ({"status[eq]": "covered"}) or with double underscores (status__eq="covered").
        """
        self._ensure_token()

        translated_params = {}
        for k, v in params.items():
            if v is None:
                continue
            if "__" in k:
                field, op = k.split("__", 1)
                translated_params[f"{field}[{op}]"] = v
            else:
                translated_params[k] = v

        url = f"{self.base_url}/{path.lstrip('/')}"
        check_request_allowed("GET", url)   # fail fast, with a clear message, before any network call

        reauthed = False
        for attempt in range(1, MAX_ATTEMPTS + 1):
            headers = {"Authorization": f"Bearer {self._access_token}", "x-api-key": self.api_key}
            try:
                resp = _session().get(url, headers=headers, params=translated_params, timeout=30)
            except (requests.ConnectionError, requests.Timeout) as e:
                if attempt == MAX_ATTEMPTS:
                    raise TurvoAPIError(f"GET {path} failed: could not reach Turvo ({e})")
                time.sleep(2 ** (attempt - 1))
                continue

            if resp.status_code == 401 and not reauthed:
                # token may have just expired server-side; get a fresh one once
                with self._token_lock:
                    self._authenticate()
                reauthed = True
                continue

            if resp.status_code in RETRY_STATUSES and attempt < MAX_ATTEMPTS:
                wait = 2 ** (attempt - 1)
                retry_after = resp.headers.get("Retry-After", "")
                if retry_after.isdigit():
                    wait = min(int(retry_after), 30)
                time.sleep(wait)
                continue

            if resp.status_code >= 400:
                raise TurvoAPIError(f"GET {path} failed ({resp.status_code}): {resp.text}")
            return resp.json()

        raise TurvoAPIError(f"GET {path} failed after {MAX_ATTEMPTS} attempts.")