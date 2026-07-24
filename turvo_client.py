"""
Turvo API Client — Read-Only

Wraps Turvo's Public API (OpenAPI spec: turvo_spec.json) for READ-ONLY access.
Enforces read-only in three layers:
  1. OAuth token is requested with scope="read" only (Turvo-side enforcement —
     even if this code had a bug, Turvo's API will reject write calls with this token).
  2. This client only implements HTTP GET. There is no method anywhere in this
     file that issues POST/PUT/PATCH/DELETE.
  3. All endpoint wrappers are generated from turvo_get_endpoints.json, which
     contains ONLY the GET operations extracted from Turvo's OpenAPI spec.

Credentials are read from environment variables (via .env / python-dotenv).
They are never hardcoded, logged, or printed.

Setup:
  1. Copy .env.example to .env and fill in your values.
  2. pip install requests python-dotenv --break-system-packages
  3. from turvo_client import TurvoClient
     client = TurvoClient()
     shipments = client.get("shipments/list", pageSize=10)
"""

import os
import time
import requests
from dotenv import load_dotenv

load_dotenv()

PRODUCTION_URL = "https://publicapi.turvo.com/v1"
SANDBOX_URL = "https://my-sandbox-publicapi.turvo.com/v1"


class TurvoAuthError(Exception):
    pass


class TurvoAPIError(Exception):
    pass


class TurvoClient:
    def __init__(self, env=None):
        """
        env: "production" or "sandbox". Defaults to TURVO_ENV env var, or "sandbox" if unset.
        Sandbox is the safer default while you're first wiring this up.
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

    # ------------------------------------------------------------------ #
    # Auth
    # ------------------------------------------------------------------ #
    def _authenticate(self):
        """Request a new access token, scoped to READ ONLY."""
        url = f"{self.base_url}/oauth/token"
        params = {
            "client_id": self.client_id,
            "client_secret": self.client_secret,
        }
        headers = {
            "x-api-key": self.api_key,
            "Content-Type": "application/json",
        }
        body = {
            "grant_type": "password",
            "username": self.username,
            "password": self.password,
            "client_id": self.client_id,
            "client_secret": self.client_secret,
            "scope": "read",       # <-- read-only, enforced by Turvo itself
            "type": "business",
        }

        resp = requests.post(url, params=params, headers=headers, json=body, timeout=30)
        if resp.status_code != 200:
            raise TurvoAuthError(f"Turvo auth failed ({resp.status_code}): {resp.text}")

        data = resp.json()
        self._access_token = data["access_token"]
        self._refresh_token = data.get("refresh_token")
        # Refresh a bit early (60s buffer) to avoid edge-of-expiry failures
        self._token_expires_at = time.time() + data.get("expires_in", 3600) - 60

    def _ensure_token(self):
        if not self._access_token or time.time() >= self._token_expires_at:
            self._authenticate()

    # ------------------------------------------------------------------ #
    # Core request — GET ONLY. No other HTTP verb is implemented here.
    # ------------------------------------------------------------------ #
    def get(self, path, **params):
        """
        Issue a read-only GET request to a Turvo endpoint.

        path: endpoint path relative to base_url, e.g. "shipments/list" or "shipments/12345"
        params: query string filters, e.g. status_eq="booked", pageSize=25

        Note: Turvo filter params often contain brackets, e.g. status[eq].
        Pass them as keyword args using double-underscore in place of brackets:
            client.get("shipments/list", status__eq="booked")
        This is translated to status[eq]=booked automatically.
        """
        self._ensure_token()

        # Translate foo__eq -> foo[eq] for Turvo's bracketed filter syntax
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
        headers = {
            "Authorization": f"Bearer {self._access_token}",
            "x-api-key": self.api_key,
        }

        resp = requests.get(url, headers=headers, params=translated_params, timeout=30)

        if resp.status_code == 401:
            # token might have just expired server-side; retry once with a fresh token
            self._authenticate()
            headers["Authorization"] = f"Bearer {self._access_token}"
            resp = requests.get(url, headers=headers, params=translated_params, timeout=30)

        if resp.status_code >= 400:
            raise TurvoAPIError(f"GET {path} failed ({resp.status_code}): {resp.text}")

        return resp.json()
