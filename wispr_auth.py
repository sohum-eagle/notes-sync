"""Wispr Flow sign-in for notes-sync.

Wispr has no API key or webhook: Notetaker notes are readable only through its MCP server, which
uses OAuth. This module keeps ONE signed-in Wispr account's tokens in a JSON file and refreshes
them. The file lives on a Railway volume (its mount path, or WISPR_TOKEN_PATH) so it
survives redeploys, and Wispr may hand out a new refresh token each time the old one is used.

One-time sign-in: open https://<app>/wispr/connect, sign in to Wispr, approve. Wispr sends you back
to /wispr/callback, which saves the tokens. (`python wispr_auth.py` does a device-code sign-in instead.)
Only WISPR_ALLOWED_EMAIL's Wispr account is accepted, so a stranger can't swap in theirs.
"""
import base64, fcntl, hashlib, json, os, secrets, time
from urllib.parse import urlencode
from contextlib import contextmanager

import httpx

MCP_URL       = "https://api.wisprflow.ai/connect/mcp"
AUTH          = "https://mcp-auth.wisprflow.com/oauth2"
SCOPE         = "openid offline_access email profile"
DEVICE_GRANT  = "urn:ietf:params:oauth:grant-type:device_code"
TOKEN_PATH    = os.environ.get("WISPR_TOKEN_PATH") or os.path.join(
    os.environ.get("RAILWAY_VOLUME_MOUNT_PATH", "/data"), "wispr_token.json")  # Railway sets this
ALLOWED_EMAIL = os.environ.get("WISPR_ALLOWED_EMAIL", "sohum@eagleeng.com").strip().lower()
PUBLIC_URL    = f"https://{os.environ.get('RAILWAY_PUBLIC_DOMAIN', 'notes-sync-production.up.railway.app')}"
REDIRECT_URI  = os.environ.get("WISPR_REDIRECT_URI") or f"{PUBLIC_URL}/wispr/callback"
PENDING_PATH  = os.path.join(os.path.dirname(TOKEN_PATH) or ".", "wispr_pending.json")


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
    """Our registered OAuth client (dynamic registration, public client, no secret).
    Re-registers if the stored one was made for another redirect URI."""
    env = os.environ.get("WISPR_CLIENT_ID")
    if env:
        return env
    data = load()
    if data.get("client_id") and data.get("client_redirect") == REDIRECT_URI:
        return data["client_id"]
    r = httpx.post(f"{AUTH}/register", timeout=30, json={
        "client_name": "Eagle Notes Sync",
        "grant_types": ["authorization_code", "refresh_token", DEVICE_GRANT],
        "response_types": ["code"],
        "redirect_uris": [REDIRECT_URI],
        "token_endpoint_auth_method": "none",
        "scope": SCOPE,
    })
    r.raise_for_status()
    cid = r.json()["client_id"]
    with _locked():
        data = load()
        data["client_id"], data["client_redirect"] = cid, REDIRECT_URI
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
        return _accept(flow["client_id"], body)
    raise NotConnected("The sign-in code expired (5 minutes). Start again.")


def _accept(client_id, body):
    """Check whose account the tokens are for, then save them. Returns the email."""
    email = _email_from_id_token(body.get("id_token", ""))
    if ALLOWED_EMAIL and email != ALLOWED_EMAIL:
        raise NotConnected(f"Signed in as {email or 'unknown'}, expected {ALLOWED_EMAIL}. Not saved.")
    if not body.get("refresh_token"):
        raise NotConnected("Wispr gave no refresh token (offline_access refused). Not saved.")
    with _locked():
        old = load()
        _save({"client_id": client_id, "client_redirect": old.get("client_redirect"), "email": email,
               "refresh_token": body["refresh_token"], "access_token": body["access_token"],
               "expires_at": time.time() + int(body.get("expires_in", 3600)),
               "connected_at": time.time(), "refreshes": 0, "rotations": 0})
    return email


def start_browser_flow():
    """Sign-in step 1 (what /wispr/connect does): the Wispr sign-in URL, with PKCE."""
    cid = _client_id()
    verifier = secrets.token_urlsafe(48)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    state = secrets.token_urlsafe(16)
    with _locked():
        try:
            with open(PENDING_PATH) as f:
                pending = json.load(f)
        except (FileNotFoundError, json.JSONDecodeError):
            pending = {}
        pending = {k: v for k, v in pending.items() if v["at"] > time.time() - 900}  # 15 min
        pending[state] = {"verifier": verifier, "client_id": cid, "at": time.time()}
        with open(PENDING_PATH, "w") as f:
            json.dump(pending, f)
    return f"{AUTH}/authorize?" + urlencode({
        "response_type": "code", "client_id": cid, "redirect_uri": REDIRECT_URI, "scope": SCOPE,
        "state": state, "code_challenge": challenge, "code_challenge_method": "S256", "resource": MCP_URL})


def finish_browser_flow(state, code):
    """Sign-in step 2 (/wispr/callback): trade the code for tokens and save them. Returns the email."""
    with _locked():
        try:
            with open(PENDING_PATH) as f:
                pending = json.load(f)
        except (FileNotFoundError, json.JSONDecodeError):
            pending = {}
        entry = pending.pop(state, None)
        with open(PENDING_PATH, "w") as f:
            json.dump(pending, f)
    if not entry or entry["at"] < time.time() - 900:
        raise NotConnected("This sign-in link is old or was already used. Open /wispr/connect again.")
    r = httpx.post(f"{AUTH}/token", timeout=30, data={
        "grant_type": "authorization_code", "code": code, "redirect_uri": REDIRECT_URI,
        "client_id": entry["client_id"], "code_verifier": entry["verifier"], "resource": MCP_URL})
    body = r.json() if r.headers.get("content-type", "").startswith("application/json") else {}
    if r.status_code >= 400 or "access_token" not in body:
        raise NotConnected(f"Wispr refused the sign-in: {body.get('error') or r.status_code} {body.get('error_description', '')}")
    return _accept(entry["client_id"], body)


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
