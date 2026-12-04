"""Google Tasks bridge: "Hey Google, add a task: …" lands in Google Tasks; Ticklight picks it up
every minute, captures it like a brain dump, and removes it from Google Tasks."""

from __future__ import annotations

import asyncio
import logging
import secrets
import time
from datetime import date, timedelta
from urllib.parse import quote, urlencode

import httpx

from .capture import Capture
from .config import Settings
from .db import DB

log = logging.getLogger("ticklight.gtasks")

AUTH = "https://accounts.google.com/o/oauth2/v2/auth"
TOKEN = "https://oauth2.googleapis.com/token"
REVOKE = "https://oauth2.googleapis.com/revoke"
API = "https://tasks.googleapis.com/tasks/v1"
SCOPE = "https://www.googleapis.com/auth/tasks"
INTERVAL = 60
STATE_TTL = 15 * 60


class Revoked(Exception):
    pass


class GTasks:
    def __init__(self, s: Settings, db: DB, capture: Capture, spawn=None):
        self.s = s
        self.db = db
        self.capture = capture
        self.tasks = capture.tasks
        self.spawn = spawn or (lambda coro: asyncio.create_task(coro))
        self._tokens: dict[int, tuple[str, float]] = {}
        self._task: asyncio.Task | None = None
        self._lock = asyncio.Lock()

    @property
    def configured(self) -> bool:
        return bool(self.s.google_client_id and self.s.google_client_secret and self.s.base_url)

    @property
    def redirect_uri(self) -> str:
        return self.s.base_url + "/api/google/callback"

    def _row(self, uid: int):
        return self.db.one("SELECT * FROM google_links WHERE user_id=?", (uid,))

    # ---------- connect ----------
    def auth_url(self, uid: int) -> str:
        if not self.configured:
            raise ValueError("Google isn't set up on this server (GOOGLE_CLIENT_ID / GOOGLE_CLIENT_SECRET)")
        state = secrets.token_urlsafe(24)
        self.db.set_meta(f"gstate:{state}", f"{uid}:{int(time.time())}")
        return AUTH + "?" + urlencode({
            "client_id": self.s.google_client_id, "redirect_uri": self.redirect_uri,
            "response_type": "code", "scope": SCOPE, "state": state,
            "access_type": "offline", "prompt": "consent", "include_granted_scopes": "true"})

    def _take_state(self, state: str) -> int:
        raw = self.db.get_meta(f"gstate:{state}") if state else None
        if raw:
            with self.db.tx() as c:
                c.execute("DELETE FROM meta WHERE key=?", (f"gstate:{state}",))
        if not raw or time.time() - int(raw.split(":")[1]) > STATE_TTL:
            raise ValueError("that link expired; tap Connect again")
        return int(raw.split(":")[0])

    async def finish(self, state: str, code: str) -> int:
        uid = self._take_state(state)
        try:
            async with httpx.AsyncClient(timeout=20) as client:
                r = await client.post(TOKEN, data={
                    "code": code, "client_id": self.s.google_client_id,
                    "client_secret": self.s.google_client_secret,
                    "redirect_uri": self.redirect_uri, "grant_type": "authorization_code"})
        except httpx.HTTPError:
            raise ValueError("couldn't reach Google; try Connect again")
        data = r.json() if r.content else {}
        if r.status_code != 200 or not data.get("refresh_token"):
            log.warning("google token exchange failed: %s %s", r.status_code, data.get("error"))
            raise ValueError("Google didn't give access; try Connect again")
        self._tokens[uid] = (data["access_token"], time.time() + int(data.get("expires_in", 3600)) - 60)
        stamp = self.tasks._stamp()
        with self.db.tx() as c:
            c.execute("INSERT INTO google_links(user_id, refresh_token, connected_at) VALUES(?,?,?)"
                      " ON CONFLICT(user_id) DO UPDATE SET refresh_token=excluded.refresh_token,"
                      " connected_at=excluded.connected_at, last_error=''", (uid, data["refresh_token"], stamp))
        return uid

    async def disconnect(self, uid: int) -> dict:
        row = self._row(uid)
        if row:
            try:
                async with httpx.AsyncClient(timeout=10) as client:
                    await client.post(REVOKE, data={"token": row["refresh_token"]})
            except httpx.HTTPError:
                pass
            with self.db.tx() as c:
                c.execute("DELETE FROM google_links WHERE user_id=?", (uid,))
        self._tokens.pop(uid, None)
        return self.status(uid)

    def status(self, uid: int) -> dict:
        row = self._row(uid)
        out = {"configured": self.configured, "connected": bool(row)}
        if row:
            out.update(list_id=row["list_id"], list_title=row["list_title"], last_sync=row["last_sync"],
                       last_error=row["last_error"], imported=row["imported"])
        return out

    # ---------- API ----------
    async def _access(self, client: httpx.AsyncClient, uid: int) -> str:
        tok = self._tokens.get(uid)
        if tok and tok[1] > time.time():
            return tok[0]
        row = self._row(uid)
        if not row:
            raise Revoked("not connected")
        r = await client.post(TOKEN, data={
            "refresh_token": row["refresh_token"], "client_id": self.s.google_client_id,
            "client_secret": self.s.google_client_secret, "grant_type": "refresh_token"})
        if r.status_code in (400, 401):
            raise Revoked("Google access was revoked or expired. Tap Connect again")
        r.raise_for_status()
        data = r.json()
        self._tokens[uid] = (data["access_token"], time.time() + int(data.get("expires_in", 3600)) - 60)
        return data["access_token"]

    async def _call(self, client: httpx.AsyncClient, uid: int, method: str, path: str, **kw) -> httpx.Response:
        headers = {"Authorization": f"Bearer {await self._access(client, uid)}"}
        r = await client.request(method, API + path, headers=headers, **kw)
        if r.status_code == 401:  # token expired early: refresh once
            self._tokens.pop(uid, None)
            headers = {"Authorization": f"Bearer {await self._access(client, uid)}"}
            r = await client.request(method, API + path, headers=headers, **kw)
        if r.status_code >= 400 and r.status_code != 404:
            raise httpx.HTTPStatusError(f"Google Tasks said {r.status_code}", request=r.request, response=r)
        return r

    async def lists(self, uid: int) -> list[dict]:
        async with httpx.AsyncClient(timeout=20) as client:
            r = await self._call(client, uid, "GET", "/users/@me/lists", params={"maxResults": 100})
        return [{"id": x["id"], "title": x.get("title", "")} for x in r.json().get("items", [])]

    def set_list(self, uid: int, list_id: str, title: str = "") -> dict:
        if not self._row(uid):
            raise ValueError("connect Google first")
        with self.db.tx() as c:
            c.execute("UPDATE google_links SET list_id=?, list_title=? WHERE user_id=?",
                      (list_id or "@default", (title or "")[:100], uid))
        return self.status(uid)

    # ---------- sync ----------
    @staticmethod
    def to_text(t: dict) -> str:
        """A Google task as capture text: title, its date (Google keeps only the day), notes."""
        text = " ".join((t.get("title") or "").split())
        due = (t.get("due") or "")[:10]
        if text and due:
            text += f" on {date.fromisoformat(due).isoformat()}"
        notes = " ".join((t.get("notes") or "").split())
        if text and notes:
            text += f" ({notes[:500]})"
        return text

    async def sync(self, uid: int) -> int:
        """Capture every open task in the chosen list, then delete it from Google."""
        row = self._row(uid)
        if not row:
            return 0
        lst = quote(row["list_id"] or "@default", safe="@")
        n = 0
        try:
            async with httpx.AsyncClient(timeout=20) as client:
                r = await self._call(client, uid, "GET", f"/lists/{lst}/tasks",
                                     params={"showCompleted": "false", "showHidden": "false", "maxResults": 100})
                if r.status_code == 404:
                    raise ValueError("the chosen Google Tasks list is gone; pick another")
                for t in r.json().get("items", []):
                    if t.get("status") == "completed":
                        continue
                    seen = self.db.one("SELECT 1 FROM google_seen WHERE user_id=? AND gtask_id=?", (uid, t["id"]))
                    text = self.to_text(t)
                    if not seen and text:
                        cid = self.capture.record(uid, text, "google")
                        with self.db.tx() as c:
                            c.execute("INSERT OR IGNORE INTO google_seen(user_id, gtask_id, at) VALUES(?,?,?)",
                                      (uid, t["id"], self.tasks._stamp()))
                        self.spawn(self._process(uid, cid))
                        n += 1
                    await self._call(client, uid, "DELETE", f"/lists/{lst}/tasks/{quote(t['id'], safe='')}")
            error = ""
        except Revoked as e:
            error = str(e)
        except (ValueError, httpx.HTTPError) as e:
            log.warning("google sync for user %s failed: %s", uid, e)
            error = str(e) or "couldn't reach Google"
        cutoff = (self.tasks.now() - timedelta(days=30)).isoformat(timespec="seconds")
        with self.db.tx() as c:
            c.execute("UPDATE google_links SET last_sync=?, last_error=?, imported=imported+? WHERE user_id=?",
                      (self.tasks._stamp(), error, n, uid))
            c.execute("DELETE FROM google_seen WHERE at < ?", (cutoff,))
        return n

    async def _process(self, uid: int, cid: int) -> None:
        try:
            await self.capture.process(uid, cid)
        except Exception:
            pass  # logged and marked failed in Capture.process

    async def sync_now(self, uid: int) -> dict:
        async with self._lock:
            n = await self.sync(uid)
        return {**self.status(uid), "new": n}

    async def sync_all(self) -> None:
        async with self._lock:
            for r in self.db.query("SELECT user_id, last_error FROM google_links"):
                if r["last_error"].startswith("Google access was revoked"):
                    continue  # waits for Connect again
                await self.sync(r["user_id"])

    def start(self) -> None:
        if self.configured:
            self._task = asyncio.create_task(self._loop())

    async def stop(self) -> None:
        if self._task:
            self._task.cancel()

    async def _loop(self) -> None:
        while True:
            try:
                await self.sync_all()
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("google sync failed")
            await asyncio.sleep(INTERVAL)
