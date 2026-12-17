"""Wispr Flow sign-in for notes-sync.

Wispr has no API key or webhook: Notetaker notes are readable only through its MCP server, which
uses OAuth. This module keeps ONE signed-in Wispr account's tokens in a JSON file and refreshes
them. The file lives on a Railway volume (its mount path, or WISPR_TOKEN_PATH) so it
survives redeploys, and Wispr may hand out a new refresh token each time the old one is used.

One-time sign-in (either):
  - open https://<app>/wispr/connect and approve (the deployed app), or
  - run `python wispr_auth.py` here and approve the link it prints.
Only WISPR_ALLOWED_EMAIL's Wispr account is accepted, so a stranger can't swap in theirs.
"""
import base64, fcntl, json, os, time
from contextlib import contextmanager

import httpx

MCP_URL       = "https://api.wisprflow.ai/connect/mcp"
AUTH          = "https://mcp-auth.wisprflow.com/oauth2"
SCOPE         = "openid offline_access email profile"
DEVICE_GRANT  = "urn:ietf:params:oauth:grant-type:device_code"
TOKEN_PATH    = os.environ.get("WISPR_TOKEN_PATH") or os.path.join(
    os.environ.get("RAILWAY_VOLUME_MOUNT_PATH", "/data"), "wispr_token.json")  # Railway sets this
ALLOWED_EMAIL = os.environ.get("WISPR_ALLOWED_EMAIL", "sohum@eagleeng.com").strip().lower()


class NotConnected(Exception):
    """No usable Wispr sign-in: run the one-time sign-in again."""


def storage_ok():
    """True when the token file's folder exists (on Railway: a volume is mounted there)."""
    return os.path.isdir(os.path.dirname(TOKEN_PATH) or ".")


@contextmanager
def _locked():
    """Cross-process lock: 4 gunicorn workers share one refresh token."""
    with open(TOKEN_PATH + ".lock", "a") as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(f, fcntl.LOCK_UN)


def load():
    try:
        with open(TOKEN_PATH) as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return {}


def _save(data):
    tmp = TOKEN_PATH + ".tmp"
    with open(tmp, "w") as f:
        json.dump(data, f)
    os.chmod(tmp, 0o600)
    os.replace(tmp, TOKEN_PATH)  # atomic: readers never see half a file


def _client_id():
    """Our registered OAuth client (dynamic registration, public client, no secret)."""
    cid = os.environ.get("WISPR_CLIENT_ID") or load().get("client_id")
    if cid:
        return cid
    r = httpx.post(f"{AUTH}/register", timeout=30, json={
        "client_name": "Eagle Notes Sync",
        "grant_types": [DEVICE_GRANT, "refresh_token"],
        "response_types": ["code"],
        "redirect_uris": ["http://127.0.0.1:8765/callback"],
        "token_endpoint_auth_method": "none",
        "scope": SCOPE,
    })
    r.raise_for_status()
    cid = r.json()["client_id"]
    with _locked():
        data = load()
        data["client_id"] = cid
        _save(data)
    return cid


def _email_from_id_token(id_token):
    """The email claim of the id_token we just got from Wispr's token endpoint over TLS."""
    try:
        payload = id_token.split(".")[1]
        payload += "=" * (-len(payload) % 4)
        return (json.loads(base64.urlsafe_b64decode(payload)).get("email") or "").lower()
    except Exception:
        return ""


def start_device_flow():
    """Step 1 of sign-in. Returns {'link', 'code', 'device_code', 'interval', 'expires_in', 'client_id'}."""
    cid = _client_id()
    r = httpx.post(f"{AUTH}/device_authorization", timeout=30,
                   data={"client_id": cid, "scope": SCOPE, "resource": MCP_URL})
    r.raise_for_status()
    d = r.json()
    return {"link": d.get("verification_uri_complete") or d["verification_uri"], "code": d["user_code"],
            "device_code": d["device_code"], "interval": int(d.get("interval", 5)),
            "expires_in": int(d.get("expires_in", 300)), "client_id": cid}


def finish_device_flow(flow):
    """Step 2: wait for approval, check whose account it is, save the tokens. Returns the email."""
    deadline = time.time() + flow["expires_in"]
    interval = flow["interval"]
    while time.time() < deadline:
        time.sleep(interval)
        r = httpx.post(f"{AUTH}/token", timeout=30, data={
            "grant_type": DEVICE_GRANT, "device_code": flow["device_code"],
            "client_id": flow["client_id"], "resource": MCP_URL})
        body = r.json()
        err = body.get("error")
        if err == "authorization_pending":
            continue
        if err == "slow_down":
            interval += 5
            continue
        if err:
            raise NotConnected(f"Wispr sign-in failed: {err}")
        email = _email_from_id_token(body.get("id_token", ""))
        if ALLOWED_EMAIL and email != ALLOWED_EMAIL:
            raise NotConnected(f"Signed in as {email or 'unknown'}, expected {ALLOWED_EMAIL}. Not saved.")
        if not body.get("refresh_token"):
            raise NotConnected("Wispr gave no refresh token (offline_access refused). Not saved.")
        with _locked():
            _save({"client_id": flow["client_id"], "email": email,
                   "refresh_token": body["refresh_token"], "access_token": body["access_token"],
                   "expires_at": time.time() + int(body.get("expires_in", 3600)),
                   "connected_at": time.time(), "refreshes": 0, "rotations": 0})
        return email
    raise NotConnected("The sign-in code expired (5 minutes). Start again.")


def access_token():
    """A live access token, refreshing (and saving a rotated refresh token) when needed."""
    with _locked():
        data = load()
        if not data.get("refresh_token"):
            raise NotConnected("Wispr is not connected.")
        if data.get("access_token") and data.get("expires_at", 0) > time.time() + 120:
            return data["access_token"]
        r = httpx.post(f"{AUTH}/token", timeout=30, data={
            "grant_type": "refresh_token", "refresh_token": data["refresh_token"],
            "client_id": data["client_id"], "resource": MCP_URL})
        body = r.json() if r.headers.get("content-type", "").startswith("application/json") else {}
        if r.status_code >= 400 or "access_token" not in body:
            if body.get("error") in ("invalid_grant", "invalid_client", "unauthorized_client"):
                data["dead"] = f"{body.get('error')}: {body.get('error_description', '')}"[:300]
                data.pop("refresh_token", None)
                _save(data)
                raise NotConnected(f"Wispr sign-in expired ({data['dead']}).")
            raise RuntimeError(f"Wispr token refresh failed: {r.status_code} {r.text[:200]}")
        new_rt = body.get("refresh_token")
        if new_rt and new_rt != data["refresh_token"]:
            data["refresh_token"] = new_rt
            data["rotations"] = data.get("rotations", 0) + 1
        data["access_token"] = body["access_token"]
        data["expires_at"] = time.time() + int(body.get("expires_in", 3600))
        data["refreshes"] = data.get("refreshes", 0) + 1
        _save(data)
        return data["access_token"]


if __name__ == "__main__":
    import sys
    if not storage_ok():
        sys.exit(f"Folder for {TOKEN_PATH} does not exist. Set WISPR_TOKEN_PATH.")
    flow = start_device_flow()
    print(f"Open this link and approve: {flow['link']}\n(code {flow['code']}, expires in {flow['expires_in']//60} min)", flush=True)
    print(f"Connected as {finish_device_flow(flow)}. Tokens saved to {TOKEN_PATH}.", flush=True)
