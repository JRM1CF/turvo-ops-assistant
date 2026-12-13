"""
safety_check.py - proves this integration cannot change anything in Turvo.

Run it from the Turvo_integrations folder before every deploy:
    python safety_check.py

It never contacts Turvo and never uses your real credentials. It checks:
  1. CODE SCAN: no file can send Turvo anything but lookups. The only write-style
     requests allowed anywhere are the Turvo login (in turvo_client.py) and calls
     to Anthropic's AI service. Turvo's address may only appear in turvo_client.py.
  2. GATEKEEPER: feeds the gatekeeper in turvo_client.py every kind of write
     (POST, PUT, PATCH, DELETE) against Turvo addresses and confirms each is
     blocked, and confirms every approved lookup is allowed.
  3. WIRING: runs the real TurvoClient with the network unplugged and confirms
     every request it makes goes through the gatekeeper, and that a write
     attempt is stopped before it could leave the computer.

Ends with PASS or FAIL. Do not deploy on FAIL.
"""

import os
import re
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
SKIP_DIRS = {"__pycache__", ".git", ".venv", "venv", "env", "reports", "assets", ".streamlit"}
SELF = Path(__file__).name

WRITE_CALL = re.compile(
    r"""(\brequests\s*\.\s*(post|put|patch|delete|request)\s*\()"""   # requests.post( ...
    r"""|(\.\s*(post|put|patch|delete)\s*\()"""                        # session.post( ...
    r"""|(\bmethod\s*=\s*["'](POST|PUT|PATCH|DELETE)["'])""",          # request(method="POST")
    re.I,
)
OTHER_HTTP_LIBS = re.compile(r"""^\s*(import|from)\s+(httpx|aiohttp|urllib3|http\.client|urllib\.request|pycurl)\b""")
TURVO_ADDRESS = re.compile(r"""turvo\.com""", re.I)

problems, notes = [], []


def py_files():
    for path in sorted(HERE.rglob("*.py")):
        if any(part in SKIP_DIRS for part in path.relative_to(HERE).parts):
            continue
        if path.name == SELF:
            continue
        yield path


def is_allowed_write(name, lines, i):
    """The only two write-style calls allowed in the whole project."""
    window = " ".join(lines[i:i + 4])
    if name == "turvo_client.py" and "_session().post(token_url" in lines[i]:
        return True                                        # the Turvo login
    if "ANTHROPIC_API_URL" in window or "api.anthropic.com" in window:
        return True                                        # Claude, not Turvo
    return False


# --------------------------------------------------------------------------- 1
print("1. Scanning every Python file for anything that could write to Turvo...")
files = list(py_files())
for path in files:
    rel = path.relative_to(HERE)
    lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    for i, line in enumerate(lines):
        code = line.split("#", 1)[0]
        if WRITE_CALL.search(code) and not is_allowed_write(path.name, lines, i):
            problems.append(f"{rel}, line {i + 1}: possible write request -> {line.strip()[:100]}")
        if OTHER_HTTP_LIBS.search(code):
            problems.append(f"{rel}, line {i + 1}: uses a web library that bypasses the gatekeeper -> {line.strip()[:100]}")
        if TURVO_ADDRESS.search(code) and path.name != "turvo_client.py":
            problems.append(f"{rel}, line {i + 1}: Turvo's address outside turvo_client.py -> {line.strip()[:100]}")
print(f"   {len(files)} files scanned.")

# --------------------------------------------------------------------------- 2
print("2. Testing the gatekeeper against write attempts...")
sys.path.insert(0, str(HERE))
for k in ["TURVO_CLIENT_ID", "TURVO_CLIENT_SECRET", "TURVO_API_KEY", "TURVO_USERNAME", "TURVO_PASSWORD"]:
    os.environ[k] = "safety-check-dummy"          # never use real credentials here
try:
    import turvo_client as tc
except Exception as e:
    problems.append(f"turvo_client.py could not be loaded: {e}")
    tc = None

if tc is not None:
    if not hasattr(tc, "check_request_allowed") or not hasattr(tc, "ReadOnlySession"):
        problems.append("turvo_client.py is missing the gatekeeper (check_request_allowed / ReadOnlySession). "
                        "It looks like an older version.")
    else:
        blocked_cases = []
        for base in (tc.PRODUCTION_URL, tc.SANDBOX_URL):
            for method in ("POST", "PUT", "PATCH", "DELETE"):
                for path in ("tasks", "shipments/123", "shipments/list", "carriers/5",
                             "invoice/9", "users/1", "shipments/123/status"):
                    blocked_cases.append((method, f"{base}/{path}"))
            blocked_cases += [
                ("GET", f"{base}/tasks"),                         # not an approved lookup
                ("GET", f"{base}/shipments/123/status"),
                ("GET", f"{base}/shipments/../tasks"),
                ("GET", f"{base}/apikeys/keyname/prod"),          # exposes API keys: blocked on purpose
                ("HEAD", f"{base}/shipments/list"),
                ("POST", f"{base}/oauth/token/../tasks"),
            ]
        blocked_cases += [
            ("GET", "https://evil.example.com/v1/shipments/list"),
            ("GET", "http://publicapi.turvo.com/v1/shipments/list"),   # not encrypted
            ("POST", "https://publicapi.turvo.com/v2/oauth/token"),
        ]
        leaks = []
        for method, url in blocked_cases:
            try:
                tc.check_request_allowed(method, url)
                leaks.append(f"{method} {url}")
            except tc.ReadOnlyViolation:
                pass
        for leak in leaks:
            problems.append(f"Gatekeeper ALLOWED a request it must block: {leak}")
        print(f"   {len(blocked_cases) - len(leaks)} of {len(blocked_cases)} write/unsafe requests blocked.")

        allowed_misses = []
        for key, meta in tc.ALLOWED_ENDPOINTS.items():
            path = re.sub(r"\{\w+\}", "12345", meta["path"].split("?", 1)[0]).lstrip("/")
            try:
                tc.check_request_allowed("GET", f"{tc.PRODUCTION_URL}/{path}?pageSize=24")
            except tc.ReadOnlyViolation:
                allowed_misses.append(key)
        try:
            tc.check_request_allowed("POST", f"{tc.PRODUCTION_URL}/oauth/token?client_id=x")
        except tc.ReadOnlyViolation:
            allowed_misses.append("login (POST oauth/token)")
        if allowed_misses:
            notes.append("These approved lookups were blocked (the app may not work fully): " + ", ".join(allowed_misses))
        print(f"   {len(tc.ALLOWED_ENDPOINTS) - len([m for m in allowed_misses if 'login' not in m])} "
              f"of {len(tc.ALLOWED_ENDPOINTS)} approved lookups allowed, plus login.")

# --------------------------------------------------------------------------- 3
print("3. Running the real Turvo client with the network unplugged...")
if tc is not None and hasattr(tc, "ReadOnlySession"):
    import requests
    from requests.adapters import HTTPAdapter

    sent = []

    def fake_network(self, request, **kwargs):          # nothing leaves the computer
        sent.append((request.method, request.url.split("?", 1)[0]))
        r = requests.Response()
        r.status_code = 200
        r._content = b'{"access_token": "fake", "expires_in": 3600, "details": {}}'
        r.headers["Content-Type"] = "application/json"
        r.request = request
        r.url = request.url
        return r

    real_send = HTTPAdapter.send
    HTTPAdapter.send = fake_network
    try:
        client = tc.TurvoClient(env="production")
        client.get("shipments/list", pageSize=24)
        client.get("shipments/12345")
        try:
            client.get("tasks")                           # not an approved lookup
            problems.append("TurvoClient.get() sent a request to an unapproved address (tasks).")
        except tc.ReadOnlyViolation:
            pass
        for method in ("post", "put", "patch", "delete"):
            try:
                getattr(tc._session(), method)(f"{tc.PRODUCTION_URL}/tasks", json={"name": "x"})
                problems.append(f"The client's connection let a {method.upper()} through.")
            except tc.ReadOnlyViolation:
                pass
        writes_sent = [(m, u) for m, u in sent if m != "GET" and not u.endswith("/oauth/token")]
        if writes_sent:
            problems.append(f"Write requests reached the network: {writes_sent}")
        print(f"   Requests that reached the (fake) network: "
              + ", ".join(f"{m} {u.split('/v1/', 1)[-1]}" for m, u in sent))
    except Exception as e:
        problems.append(f"Wiring test could not run: {type(e).__name__}: {e}")
    finally:
        HTTPAdapter.send = real_send

# --------------------------------------------------------------------------- result
print()
for n in notes:
    print("NOTE:", n)
if problems:
    print("FAIL - do not deploy until these are fixed:")
    for p in problems:
        print("  -", p)
    sys.exit(1)
print("PASS - nothing in this folder can create, change or delete data in Turvo.")
