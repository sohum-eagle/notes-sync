"""Sync Wispr Flow Notetaker notes to Attio (person + company) and email, like granola_sync.py.

Wispr has no webhook, so the in-app scheduler (main.py) calls sync() every 15 minutes. Each run
reads meetings from Wispr's MCP server, and for each one with a summary posts it through the same
_sync_note_to_people as Fathom and Granola. Roost's CRM then reads it from Attio.

Wispr's search filters by when the meeting happened, not when its summary was ready, so each run
looks back WISPR_LOOKBACK_HOURS (48). Meetings already handled are remembered in a state file next
to the token file, so a meeting is posted (and emailed) once.

  python wispr_sync.py                       # normal run
  python wispr_sync.py --since 2026-12-14    # backfill
  python wispr_sync.py --dry-run             # print what would post, write nothing

Until it is switched live (POST /wispr-sync?go=1, once the preview looks right), every run is a
preview: it reads Wispr and records counts and field names (no content) for /wispr/status, and
posts nothing.
"""
import fcntl, json, os, time
from datetime import datetime, timedelta, timezone

import httpx

from wispr_auth import MCP_URL, TOKEN_PATH, NotConnected, access_token

LOOKBACK_HOURS = int(os.environ.get("WISPR_LOOKBACK_HOURS", "48"))
STATE_PATH     = os.path.join(os.path.dirname(TOKEN_PATH) or ".", "wispr_state.json")
DEDUP_LOCK_TTL = 1800      # per-note file lock, same as Granola
KEEP_DONE_DAYS = 45        # forget handled meetings after this
MAX_PAGES      = 20


class RateLimited(Exception):
    pass


# ── Minimal MCP client (streamable HTTP, JSON-RPC) ───────────────────────────
class MCP:
    def __init__(self, token):
        self.http = httpx.Client(timeout=60, headers={
            "Authorization": f"Bearer {token}",
            "Accept": "application/json, text/event-stream",
            "Content-Type": "application/json",
        })
        self.sid = self.proto = None
        self.n = 0
        self.tools = {}

    def _post(self, msg):
        headers = {}
        if self.sid:
            headers["Mcp-Session-Id"] = self.sid
        if self.proto:
            headers["MCP-Protocol-Version"] = self.proto
        r = self.http.post(MCP_URL, json=msg, headers=headers)
        if r.status_code == 401:
            raise NotConnected("Wispr refused the access token (401).")
        if r.status_code == 429:
            raise RateLimited("Wispr rate limit (429); next run retries.")
        r.raise_for_status()
        self.sid = r.headers.get("mcp-session-id", self.sid)
        if "id" not in msg:
            return None
        if r.headers.get("content-type", "").startswith("text/event-stream"):
            for line in r.text.splitlines():
                if line.startswith("data:"):
                    d = json.loads(line[5:].strip())
                    if d.get("id") == msg["id"]:
                        return d
            raise RuntimeError(f"MCP: no reply to {msg.get('method')} in stream")
        return r.json()

    def rpc(self, method, params):
        self.n += 1
        d = self._post({"jsonrpc": "2.0", "id": self.n, "method": method, "params": params})
        if "error" in d:
            raise RuntimeError(f"MCP {method}: {d['error']}")
        return d.get("result", {})

    def open(self):
        res = self.rpc("initialize", {"protocolVersion": "2025-06-18", "capabilities": {},
                                      "clientInfo": {"name": "eagle-notes-sync", "version": "1"}})
        self.proto = res.get("protocolVersion")
        self._post({"jsonrpc": "2.0", "method": "notifications/initialized"})
        cursor = None
        while True:
            res = self.rpc("tools/list", {"cursor": cursor} if cursor else {})
            for t in res.get("tools", []):
                self.tools[t["name"]] = t
            cursor = res.get("nextCursor")
            if not cursor:
                return self

    def name(self, short):
        """Tool names may carry a prefix: find 'get_meeting', not 'get_meeting_by_calendar_id'."""
        for n in self.tools:
            if n == short or n.endswith("_" + short) or n.endswith("." + short):
                return n
        raise RuntimeError(f"Wispr MCP has no '{short}' tool (has: {sorted(self.tools)})")

    def call(self, short, args):
        res = self.rpc("tools/call", {"name": self.name(short), "arguments": args})
        text = "".join(c.get("text", "") for c in res.get("content", []) if c.get("type") == "text")
        if res.get("isError"):
            if "rate" in text.lower() and "limit" in text.lower():
                raise RateLimited(text[:200])
            raise RuntimeError(f"{short}: {text[:300]}")
        if isinstance(res.get("structuredContent"), dict):
            return res["structuredContent"]
        try:
            return json.loads(text)
        except ValueError:
            return {"text": text}

    def close(self):
        if self.sid:
            try:
                self.http.delete(MCP_URL, headers={"Mcp-Session-Id": self.sid})
            except Exception:
                pass
        self.http.close()


# ── Field helpers (Wispr's JSON, read defensively) ───────────────────────────
def _first(d, *keys):
    for k in keys:
        v = d.get(k) if isinstance(d, dict) else None
        if v not in (None, "", [], {}):
            return v
    return None


def _items(res, *keys):
    v = _first(res, *keys)
    return v if isinstance(v, list) else []


def _text(v):
    """A summary may be a string, or {'markdown'|'text'|'content': ...}."""
    if isinstance(v, str):
        return v.strip()
    if isinstance(v, dict):
        return _text(_first(v, "markdown", "text", "content", "summary"))
    if isinstance(v, list):
        return "\n".join(t for t in (_text(x) for x in v) if t).strip()
    return ""


def meeting_id(m):
    return str(_first(m, "meeting_id", "id", "recording_id") or "")


def _iso(dt):
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def search(mcp, since):
    """Every recorded meeting since `since`, following cursors."""
    out, cursor = [], None
    for _ in range(MAX_PAGES):
        args = {"since": since}
        if cursor:
            args["cursor"] = cursor
        res = mcp.call("search_meetings", args)
        out += _items(res, "meetings", "results", "items")
        cursor = _first(res, "next_cursor", "cursor")
        if not cursor or res.get("has_more") is False:
            break
    return out


def _looks_like_name(name):
    """Two or more words, not a placeholder like 'Speaker 2' or an email."""
    n = name.lower()
    return len(name.split()) >= 2 and "@" not in n and "speaker" not in n and "unknown" not in n


def attendees(mcp, mid, preview=None, missing=None):
    """[{'email','name'}] from the enriched participants (get_meeting has no emails).
    Wispr often has no email for someone it only heard speak: then use the one Attio person
    with that exact full name. Names still unmatched go into `missing`."""
    res = mcp.call("get_meeting_participants_enriched", {"meeting_id": mid})
    parts = _items(res, "participants", "attendees", "people")
    if preview is not None:
        preview["shapes"].setdefault("participants_result", _shape(res))
        if parts:
            preview["shapes"].setdefault("participant", _shape(parts[0]))
    me = ((res.get("user") or {}).get("name") or "").strip().lower() if isinstance(res, dict) else ""
    out, seen = [], set()
    for p in parts:
        emails = p.get("emails") or ([p["email"]] if p.get("email") else [])
        name = (_first(p, "name", "display_name") or "").strip()
        found = ""
        for e in emails:
            if isinstance(e, dict):
                e = e.get("email") or e.get("address") or ""
            if e and "@" in e:
                found = e
                break
        if found:
            out.append({"email": found, "name": name})
            continue
        if (name.lower() in seen or name.lower() == me or not _looks_like_name(name)
                or (p.get("relationship") or "").lower() in ("self", "colleague")):
            continue
        seen.add(name.lower())
        from main import _attio_email_by_name
        email = _attio_email_by_name(name)
        if email:
            out.append({"email": email, "name": name})
            if preview is not None:
                preview["matched_by_name"] = preview.get("matched_by_name", 0) + 1
        else:
            if missing is not None:
                missing.append(name)
            if preview is not None:
                preview["unmatched_names"] = preview.get("unmatched_names", 0) + 1
    return out


# ── State: meetings already handled, and the last run ────────────────────────
def _load_state():
    try:
        with open(STATE_PATH) as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return {"done": {}}


def _save_state(state):
    cutoff = time.time() - KEEP_DONE_DAYS * 86400
    done = state.setdefault("done", {})  # prune in place: sync() holds a reference to this dict
    for k in [k for k, v in done.items() if v.get("at", 0) <= cutoff]:
        del done[k]
    tmp = STATE_PATH + ".tmp"
    with open(tmp, "w") as f:
        json.dump(state, f)
    os.replace(tmp, STATE_PATH)


def last_run():
    st = _load_state()
    return {"live": bool(st.get("live")), "last_run": st.get("last_run"), "preview": st.get("preview"),
            "meetings_handled": len(st.get("done", {}))}


# ── The sync ─────────────────────────────────────────────────────────────────
def _shape(d):
    return {k: type(v).__name__ for k, v in d.items()} if isinstance(d, dict) else type(d).__name__


def go_live():
    state = _load_state()
    state["live"] = True
    _save_state(state)


def sync(since=None, dry_run=None):
    """Returns (posted, skipped). One run at a time across workers (file lock).
    dry_run None means: preview until switched live."""
    if since is None:
        since = _iso(datetime.now(timezone.utc) - timedelta(hours=LOOKBACK_HOURS))
    elif len(since) == 10:  # YYYY-MM-DD
        since += "T00:00:00Z"
    lock = open(STATE_PATH + ".lock", "a")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        print("[wispr] another sync is running; skipped", flush=True)
        return 0, 0
    started = time.time()
    state = _load_state()
    if dry_run is None:
        dry_run = not state.get("live")
    done = state.setdefault("done", {})
    preview = {"meetings": 0, "with_summary": 0, "with_external_email": 0, "shapes": {}}
    posted = skipped = waiting = 0
    error = None
    mcp = None
    try:
        mcp = MCP(access_token()).open()
        preview["tools"] = sorted(mcp.tools)
        found = search(mcp, since)
        preview["meetings"] = len(found)
        if found:
            preview["shapes"]["search_item"] = _shape(found[0])
        for m in found:
            mid = meeting_id(m)
            if not mid or (mid in done and not dry_run):
                continue
            title = (_first(m, "title", "name") or "Meeting").strip()
            full = mcp.call("get_meeting", {"meeting_id": mid})
            preview["shapes"].setdefault("meeting", _shape(full))
            summary = _text(_first(full, "summary", "summary_markdown", "ai_summary"))
            if not summary:
                waiting += 1  # still processing: try again next run
                continue
            title = (_first(full, "title", "name") or title).strip()
            url = _first(full, "share_link", "url", "web_url") or _first(m, "share_link") or ""
            missing = []
            people = attendees(mcp, mid, preview, missing)
            if dry_run:
                ext = [p["email"] for p in people if "eagleeng.com" not in p["email"].lower()]
                preview["with_summary"] += 1
                preview["with_external_email"] += bool(ext)
                preview.setdefault("has_link", 0)
                preview["has_link"] += bool(url)
                print(f"[preview] {title} | {len(summary)} chars | external: {ext} | {url}", flush=True)
                continue
            from main import _sync_note_to_people
            names = _sync_note_to_people(people, title, summary, url,
                                         source="Wispr", dedup_ttl=DEDUP_LOCK_TTL)
            done[mid] = {"at": time.time(), "posted": len(names)}
            _save_state(state)  # after each meeting, so a crash never re-emails
            if missing:
                from main import _wispr_unmatched_email
                _wispr_unmatched_email(title, missing, url)
            if names:
                posted += 1
                print(f"[wispr] posted: {title} -> {', '.join(names)}".encode("ascii", "replace").decode(), flush=True)
            else:
                skipped += 1
                print(f"[wispr] skip (no external attendee): {title}".encode("ascii", "replace").decode(), flush=True)
    except Exception as e:
        error = f"{type(e).__name__}: {e}"[:300]
        if isinstance(e, NotConnected):
            raise
        print(f"[wispr] error: {error}", flush=True)
    finally:
        if mcp:
            mcp.close()
        run = {"at": _iso(datetime.now(timezone.utc)), "since": since, "mode": "preview" if dry_run else "live",
               "posted": posted, "skipped": skipped, "waiting": waiting,
               "seconds": round(time.time() - started), "error": error}
        if dry_run:
            preview.update(at=run["at"], since=since, error=error, waiting=waiting)
            state["preview"] = preview
        state["last_run"] = run
        _save_state(state)
        fcntl.flock(lock, fcntl.LOCK_UN)
        lock.close()
    print(f"[wispr] done: {posted} posted, {skipped} skipped, {waiting} waiting for a summary", flush=True)
    return posted, skipped


if __name__ == "__main__":
    import argparse
    ap = argparse.ArgumentParser()
    ap.add_argument("--since", help="YYYY-MM-DD or ISO time (default: last WISPR_LOOKBACK_HOURS)")
    ap.add_argument("--dry-run", action="store_true")
    a = ap.parse_args()
    sync(since=a.since, dry_run=True if a.dry_run else None)
