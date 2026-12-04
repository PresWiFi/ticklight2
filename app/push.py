"""Notifications to devices: Web Push for browsers (keys generated on first start), and an
inbox the Android app long-polls, so the phone needs no push service."""

from __future__ import annotations

import asyncio
import base64
import json
import logging
from datetime import timedelta
from urllib.parse import urlsplit

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec
from py_vapid import Vapid
from pywebpush import WebPushException, webpush

from .db import DB

log = logging.getLogger("ticklight.push")

APP_ACTIVE = timedelta(days=7)   # an app that polled within this gets notifications queued
INBOX_KEEP = timedelta(days=2)   # a phone offline longer than this misses older ones


class Push:
    def __init__(self, db: DB, subject: str, now):
        self.db = db
        self.subject = subject
        self.now = now
        pem = db.get_meta("vapid_private_pem")
        if not pem:
            key = ec.generate_private_key(ec.SECP256R1())
            pem = key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                    serialization.NoEncryption()).decode()
            db.set_meta("vapid_private_pem", pem)
        self.vapid = Vapid.from_pem(pem.encode())
        raw = self.vapid.public_key.public_bytes(serialization.Encoding.X962,
                                                 serialization.PublicFormat.UncompressedPoint)
        self.public_key = base64.urlsafe_b64encode(raw).rstrip(b"=").decode()
        self._waiters: dict[int, asyncio.Event] = {}
        self._loop: asyncio.AbstractEventLoop | None = None

    def subscribe(self, uid: int, sub: dict, label: str = "") -> None:
        keys = sub.get("keys") or {}
        endpoint = sub.get("endpoint") or ""
        # http is allowed: UnifiedPush distributors like a self-hosted ntfy often use it on a LAN
        if not (urlsplit(endpoint).scheme in ("http", "https") and urlsplit(endpoint).hostname):
            log.info("rejected push subscription with endpoint %r", endpoint[:40])
            raise ValueError("the push address isn't a web address")
        if not (keys.get("p256dh") and keys.get("auth")):
            raise ValueError("the push app gave no encryption keys")
        with self.db.tx() as c:
            c.execute("INSERT INTO push_subs(user_id, endpoint, p256dh, auth, label, created_at)"
                      " VALUES(?,?,?,?,?,?) ON CONFLICT(endpoint) DO UPDATE SET user_id=excluded.user_id,"
                      " p256dh=excluded.p256dh, auth=excluded.auth, label=excluded.label",
                      (uid, sub["endpoint"], keys["p256dh"], keys["auth"], label[:60],
                       self.now().isoformat(timespec="seconds")))

    def unsubscribe(self, uid: int, endpoint: str) -> None:
        with self.db.tx() as c:
            c.execute("DELETE FROM push_subs WHERE user_id=? AND endpoint=?", (uid, endpoint))

    def count(self, uid: int) -> int:
        return self.db.one("SELECT COUNT(*) FROM push_subs WHERE user_id=?", (uid,))[0]

    def _send_one(self, row, data: str) -> bool:
        try:
            webpush({"endpoint": row["endpoint"], "keys": {"p256dh": row["p256dh"], "auth": row["auth"]}},
                    data, vapid_private_key=self.vapid, vapid_claims={"sub": self.subject},
                    ttl=3600, timeout=10)
            return True
        except WebPushException as e:
            status = getattr(e.response, "status_code", None)
            if status in (404, 410):  # subscription is gone
                with self.db.tx() as c:
                    c.execute("DELETE FROM push_subs WHERE id=?", (row["id"],))
            else:
                log.warning("push failed (%s): %s", status, e)
        except Exception as e:
            log.warning("push failed: %s", e)
        return False

    async def send(self, uid: int, payload: dict) -> int:
        rows = self.db.query("SELECT * FROM push_subs WHERE user_id=?", (uid,))
        data = json.dumps(payload)
        results = await asyncio.gather(*(asyncio.to_thread(self._send_one, r, data) for r in rows))
        n = sum(results)
        if self.app_active(uid):
            self.inbox_add(uid, data)
            n += 1
        return n

    # ---------- Android app inbox ----------
    def app_seen(self, uid: int) -> None:
        self.db.set_meta(f"app_seen:{uid}", self.now().isoformat(timespec="seconds"))

    def app_active(self, uid: int) -> bool:
        seen = self.db.get_meta(f"app_seen:{uid}")
        return bool(seen) and seen >= (self.now() - APP_ACTIVE).isoformat(timespec="seconds")

    def inbox_add(self, uid: int, data: str) -> None:
        now = self.now()
        with self.db.tx() as c:
            c.execute("INSERT INTO app_inbox(user_id, payload, created_at) VALUES(?,?,?)",
                      (uid, data, now.isoformat(timespec="seconds")))
            c.execute("DELETE FROM app_inbox WHERE created_at < ?",
                      ((now - INBOX_KEEP).isoformat(timespec="seconds"),))
        ev = self._waiters.pop(uid, None)
        if ev and self._loop:
            self._loop.call_soon_threadsafe(ev.set)

    def _last_id(self) -> int:
        row = self.db.one("SELECT seq FROM sqlite_sequence WHERE name='app_inbox'")
        return row[0] if row else 0

    async def inbox_wait(self, uid: int, after: int | None, timeout: float) -> dict:
        """Notifications newer than `after`, waiting up to `timeout` seconds for one.
        Without `after` (a phone just connecting) returns where to start, not the backlog."""
        if after is None:
            return {"last": self._last_id(), "items": []}
        self._loop = asyncio.get_running_loop()
        ev = self._waiters.setdefault(uid, asyncio.Event())  # before the query, so no add is missed
        rows = self.db.query("SELECT id, payload FROM app_inbox WHERE user_id=? AND id>? ORDER BY id LIMIT 20",
                             (uid, after))
        if not rows and timeout > 0:
            try:
                await asyncio.wait_for(ev.wait(), timeout)
            except asyncio.TimeoutError:
                pass
            rows = self.db.query("SELECT id, payload FROM app_inbox WHERE user_id=? AND id>? ORDER BY id LIMIT 20",
                                 (uid, after))
        items = [{"id": r["id"], "payload": json.loads(r["payload"])} for r in rows]
        # min(): a cursor from before a database reset starts over at the current end
        return {"last": items[-1]["id"] if items else min(after, self._last_id()), "items": items}
