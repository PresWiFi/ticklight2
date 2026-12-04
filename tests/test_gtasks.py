import asyncio
from urllib.parse import parse_qs, urlsplit

import httpx

from .test_api import make_client


class FakeGoogle:
    def __init__(self):
        self.tasks = {"t1": {"id": "t1", "title": "Call the dentist", "due": "2030-03-05T00:00:00.000Z"},
                      "t2": {"id": "t2", "title": "wish: new headphones", "notes": ""},
                      "t3": {"id": "t3", "title": "done already", "status": "completed"}}
        self.refresh_ok = True
        self.deleted = []

    def __call__(self, req: httpx.Request) -> httpx.Response:
        url = str(req.url)
        if url.startswith("https://oauth2.googleapis.com/token"):
            form = parse_qs(req.content.decode())
            if form["grant_type"] == ["authorization_code"]:
                assert form["code"] == ["good"] and form["redirect_uri"] == ["https://tl.example.com/api/google/callback"]
                return httpx.Response(200, json={"access_token": "A", "expires_in": 3600, "refresh_token": "R"})
            if not self.refresh_ok:
                return httpx.Response(400, json={"error": "invalid_grant"})
            return httpx.Response(200, json={"access_token": "A2", "expires_in": 3600})
        if url.startswith("https://oauth2.googleapis.com/revoke"):
            return httpx.Response(200)
        assert req.headers["authorization"].startswith("Bearer A")
        path = req.url.path
        if path == "/tasks/v1/users/@me/lists":
            return httpx.Response(200, json={"items": [{"id": "L1", "title": "My Tasks"}, {"id": "L2", "title": "Ticklight"}]})
        if req.method == "GET" and path == "/tasks/v1/lists/@default/tasks":
            return httpx.Response(200, json={"items": list(self.tasks.values())})
        if req.method == "DELETE":
            tid = path.rsplit("/", 1)[1]
            self.deleted.append(tid)
            self.tasks.pop(tid, None)
            return httpx.Response(204)
        return httpx.Response(404)


def setup(tmp_path, monkeypatch):
    c, m = make_client(tmp_path, monkeypatch, BASE_URL="https://tl.example.com",
                       GOOGLE_CLIENT_ID="cid", GOOGLE_CLIENT_SECRET="secret")
    g = FakeGoogle()
    real = httpx.AsyncClient
    monkeypatch.setattr("app.gtasks.httpx.AsyncClient", lambda **kw: real(transport=httpx.MockTransport(g), **kw))
    monkeypatch.setattr(m.gtasks, "spawn", lambda coro: asyncio.ensure_future(coro))
    return c, m, g


def connect(c):
    url = c.post("/api/google/connect").json()["url"]
    q = parse_qs(urlsplit(url).query)
    assert q["access_type"] == ["offline"] and q["scope"] == ["https://www.googleapis.com/auth/tasks"]
    return q["state"][0]


def test_to_text():
    from app.gtasks import GTasks
    assert GTasks.to_text({"title": " Call  mum ", "due": "2030-12-05T00:00:00.000Z", "notes": "about xmas"}) == \
        "Call mum on 2030-12-05 (about xmas)"
    assert GTasks.to_text({"title": ""}) == ""


def test_not_configured(tmp_path, monkeypatch):
    c, _ = make_client(tmp_path, monkeypatch, GOOGLE_CLIENT_ID="", GOOGLE_CLIENT_SECRET="")
    with c:
        assert c.get("/api/google").json() == {"configured": False, "connected": False}
        assert c.post("/api/google/connect").status_code == 400


def test_connect_sync_and_disconnect(tmp_path, monkeypatch):
    c, m, g = setup(tmp_path, monkeypatch)
    with c:
        state = connect(c)
        assert c.get(f"/api/google/callback?state={state}&code=good").status_code == 200
        # The state works once
        assert c.get(f"/api/google/callback?state={state}&code=good").status_code == 400
        assert c.get("/api/google/callback?error=access_denied").status_code == 400
        assert c.get("/api/google").json()["connected"] is True
        assert [x["title"] for x in c.get("/api/google/lists").json()] == ["My Tasks", "Ticklight"]

        r = c.post("/api/google/sync").json()
        assert r["new"] == 2 and r["imported"] == 2 and r["last_error"] == ""
        assert sorted(g.deleted) == ["t1", "t2"]
        # Captures run in the background; let them finish
        for _ in range(50):
            if not m.db.one("SELECT 1 FROM captures WHERE status='pending'"):
                break
            c.get("/api/health")
        assert m.db.one("SELECT COUNT(*) FROM captures WHERE source='google'")[0] == 2
        titles = [t["title"] for t in m.tasks.open_tasks(1)]
        assert "Call the dentist" in titles
        assert m.tasks.open_tasks(1)[titles.index("Call the dentist")]["due_date"] == "2030-03-05"
        assert [w["title"] for w in c.get("/api/wishes").json()] == ["new headphones"]

        # Nothing new: nothing captured twice
        assert c.post("/api/google/sync").json()["new"] == 0

        # A revoked grant shows up and stops syncing until Connect again
        g.refresh_ok = False
        m.gtasks._tokens.clear()
        g.tasks["t4"] = {"id": "t4", "title": "later"}
        r = c.post("/api/google/sync").json()
        assert r["new"] == 0 and r["last_error"].startswith("Google access was revoked")

        assert c.put("/api/google/list", json={"list_id": "L2", "title": "Ticklight"}).json()["list_title"] == "Ticklight"
        assert c.delete("/api/google").json()["connected"] is False
