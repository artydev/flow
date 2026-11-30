"""Tests du serveur FastAPI (api.py) : appels de fonctions, SSE, authentification, hôtes autorisés.

Lancement (depuis la racine) :
    python -m unittest tests.test_api -v

Les tests ne lancent aucun workflow et n'écrivent pas dans workflows/ ; CSAgent n'est pas démarré.
"""

import asyncio
import json
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

try:
    from fastapi.testclient import TestClient
    import api as fp_api
    import fp_eel
    HAVE_FASTAPI = True
except ImportError:                                   # fastapi / httpx absents : tests ignorés
    HAVE_FASTAPI = False


def _client(**kwargs):
    kwargs.setdefault("manage_agent", False)
    return TestClient(fp_api.create_app(**kwargs))


@unittest.skipUnless(HAVE_FASTAPI, "fastapi et httpx requis")
class CallTests(unittest.TestCase):
    def setUp(self):
        self.client = _client()

    def test_health(self):
        self.assertEqual(self.client.get("/api/health").json()["ok"], True)

    def test_root_redirects_to_portal(self):
        r = self.client.get("/", follow_redirects=False)
        self.assertEqual((r.status_code, r.headers["location"]), (307, "/portal.html"))

    def test_static_and_shim(self):
        self.assertIn("FlowPortal", self.client.get("/portal.html").text)
        shim = self.client.get("/eel.js")
        self.assertEqual(shim.status_code, 200)
        self.assertIn("/api/call/", shim.text)

    def test_portal_list(self):
        r = self.client.post("/api/call/portal_list", json={"args": []})
        self.assertEqual(r.status_code, 200)
        result = r.json()["result"]
        self.assertIn("cards", result)
        self.assertIn("busy", result)

    def test_none_result_is_wrapped(self):
        r = self.client.post("/api/call/portal_explain_failure", json={"args": ["rien de connu"]})
        self.assertEqual(r.status_code, 200)
        self.assertIn("result", r.json())

    def test_unknown_function_is_404(self):
        r = self.client.post("/api/call/os_system", json={"args": ["ls"]})
        self.assertEqual(r.status_code, 404)

    def test_only_exposed_functions(self):
        for name in fp_eel.REGISTRY:
            self.assertFalse(name.startswith("_"), name)
        self.assertNotIn("_start_run", fp_eel.REGISTRY)

    def test_bad_arguments_are_400(self):
        r = self.client.post("/api/call/portal_read", json={"args": []})
        self.assertEqual(r.status_code, 400)

    def test_args_must_be_list(self):
        r = self.client.post("/api/call/portal_list", json={"args": "x"})
        self.assertEqual(r.status_code, 400)

    def test_json_content_type_required(self):
        r = self.client.post("/api/call/portal_list", content='{"args": []}',
                             headers={"Content-Type": "text/plain"})
        self.assertEqual(r.status_code, 415)

    def test_open_file_disabled_by_default(self):
        r = self.client.post("/api/call/portal_open_file", json={"args": ["README.md"]})
        self.assertEqual(r.status_code, 404)

    def test_business_error_stays_in_result(self):
        r = self.client.post("/api/call/portal_run", json={"args": ["inexistant.yaml", {}]})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json()["result"]["ok"], False)


@unittest.skipUnless(HAVE_FASTAPI, "fastapi et httpx requis")
class AuthTests(unittest.TestCase):
    def test_token_required(self):
        c = _client(token="s3cret")
        self.assertEqual(c.post("/api/call/portal_list", json={"args": []}).status_code, 401)
        self.assertEqual(c.get("/api/events").status_code, 401)

    def test_bearer_header(self):
        c = _client(token="s3cret")
        ok = c.post("/api/call/portal_list", json={"args": []}, headers={"Authorization": "Bearer s3cret"})
        bad = c.post("/api/call/portal_list", json={"args": []}, headers={"Authorization": "Bearer nope"})
        self.assertEqual((ok.status_code, bad.status_code), (200, 401))

    def test_health_is_public_but_reveals_little(self):
        c = _client(token="s3cret")
        anonymous = c.get("/api/health")
        self.assertEqual((anonymous.status_code, anonymous.json()), (200, {"ok": True}))
        known = c.get("/api/health", headers={"Authorization": "Bearer s3cret"}).json()
        self.assertIn("busy", known)

    def test_login_sets_cookie(self):
        c = _client(token="s3cret")
        self.assertEqual(c.get("/login?token=wrong").status_code, 401)
        r = c.get("/login?token=s3cret", follow_redirects=False)
        self.assertEqual(r.status_code, 303)
        self.assertIn("httponly", r.headers["set-cookie"].lower())
        self.assertIn("samesite=strict", r.headers["set-cookie"].lower())
        self.assertEqual(c.post("/api/call/portal_list", json={"args": []}).status_code, 200)   # cookie conservé

    def test_login_without_configured_token(self):
        self.assertEqual(_client().get("/login?token=").status_code, 401)

    def test_host_allowlist(self):
        c = _client(allowed_hosts=["localhost"])
        self.assertEqual(c.get("/api/health", headers={"Host": "evil.example"}).status_code, 400)
        self.assertEqual(c.get("/api/health", headers={"Host": "localhost:8000"}).status_code, 200)

    def test_loopback_detection(self):
        self.assertTrue(all(fp_api.is_loopback(h) for h in ("127.0.0.1", "localhost", "::1", "[::1]")))
        self.assertFalse(any(fp_api.is_loopback(h) for h in ("0.0.0.0", "192.168.1.5", "example.com")))

    def test_main_refuses_public_bind_without_token(self):
        import os
        old = os.environ.pop("FLOWPORTAL_TOKEN", None)
        try:
            self.assertEqual(fp_api.main(["--host", "0.0.0.0"]), 2)
        finally:
            if old is not None:
                os.environ["FLOWPORTAL_TOKEN"] = old


@unittest.skipUnless(HAVE_FASTAPI, "fastapi et httpx requis")
class FilesTests(unittest.TestCase):
    """/files sert les fichiers produits (output/, tmp/) — et rien d'autre."""

    @classmethod
    def setUpClass(cls):
        import shutil
        cls.dir = fp_api.fp_app.APP_DIR / "output" / "_test_files"
        cls.dir.mkdir(parents=True, exist_ok=True)
        (cls.dir / "carte.html").write_text("<html><script>1</script></html>", encoding="utf-8")
        (cls.dir / "note.txt").write_text("bonjour", encoding="utf-8")
        (cls.dir / "binaire.exe").write_bytes(b"MZ")
        cls._cleanup = lambda: shutil.rmtree(cls.dir, ignore_errors=True)

    @classmethod
    def tearDownClass(cls):
        cls._cleanup()

    def setUp(self):
        self.client = _client()

    def test_html_is_served_sandboxed(self):
        r = self.client.get("/files/output/_test_files/carte.html")
        self.assertEqual(r.status_code, 200)
        self.assertIn("sandbox allow-scripts", r.headers["content-security-policy"])
        self.assertNotIn("allow-same-origin", r.headers["content-security-policy"])
        self.assertEqual(r.headers["x-content-type-options"], "nosniff")

    def test_text_file(self):
        r = self.client.get("/files/output/_test_files/note.txt")
        self.assertEqual((r.status_code, r.text), (200, "bonjour"))
        self.assertNotIn("content-security-policy", r.headers)

    def test_other_folders_and_secrets_are_refused(self):
        for path in ("api.py", "app.py", "mcp.json", "runs.jsonl", "workflows/hello-world.yaml",
                     "README.md", ".env", "ui/portal.html"):
            self.assertEqual(self.client.get("/files/" + path).status_code, 404, path)

    def test_traversal_is_refused(self):
        for path in ("output/../api.py", "output/%2e%2e/api.py", "output/_test_files/../../app.py",
                     "..%2fapi.py", "output//..//api.py"):
            self.assertEqual(self.client.get("/files/" + path).status_code, 404, path)

    def test_unlisted_extension_is_refused(self):
        self.assertEqual(self.client.get("/files/output/_test_files/binaire.exe").status_code, 404)

    def test_requires_token(self):
        c = _client(token="s3cret")
        self.assertEqual(c.get("/files/output/_test_files/note.txt").status_code, 401)
        ok = c.get("/files/output/_test_files/note.txt", headers={"Authorization": "Bearer s3cret"})
        self.assertEqual(ok.status_code, 200)


@unittest.skipUnless(HAVE_FASTAPI, "fastapi et httpx requis")
class HubTests(unittest.TestCase):
    def test_live_delivery_from_thread(self):
        async def scenario():
            hub = fp_eel.EventHub()
            queue, backlog = hub.subscribe()
            self.assertEqual(backlog, [])
            await asyncio.to_thread(hub.publish, {"type": "step_start", "id": "a"})
            seq, data = await asyncio.wait_for(queue.get(), 2)
            self.assertEqual((seq, json.loads(data)["id"]), (1, "a"))
            hub.unsubscribe(queue)
            hub.publish({"type": "late"})                         # plus d'abonné : aucune erreur
            self.assertTrue(queue.empty())
        asyncio.run(scenario())

    def test_replay_after_last_event_id(self):
        async def scenario():
            hub = fp_eel.EventHub()
            for i in range(5):
                hub.publish({"n": i})
            _queue, backlog = hub.subscribe(last_id=3)
            self.assertEqual([seq for seq, _ in backlog], [4, 5])
            _queue, none = hub.subscribe(last_id=None)
            self.assertEqual(none, [])
        asyncio.run(scenario())

    def test_buffer_is_bounded(self):
        hub = fp_eel.EventHub(keep=3)
        for i in range(10):
            hub.publish({"n": i})
        self.assertEqual(len(hub._buffer), 3)

    def test_non_json_values_do_not_break_publish(self):
        hub = fp_eel.EventHub()
        hub.publish({"path": Path("x"), "value": {1, 2}.__class__})


@unittest.skipUnless(HAVE_FASTAPI, "fastapi et httpx requis")
class SseTests(unittest.TestCase):
    """TestClient ne sait pas lire un flux sans fin : on démarre un vrai serveur uvicorn sur un port libre."""

    @classmethod
    def setUpClass(cls):
        import socket
        import threading
        import time
        import uvicorn
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            cls.port = s.getsockname()[1]
        cls.server = uvicorn.Server(uvicorn.Config(fp_api.create_app(manage_agent=False), host="127.0.0.1",
                                                   port=cls.port, log_level="warning"))
        cls.thread = threading.Thread(target=cls.server.run, daemon=True)
        cls.thread.start()
        for _ in range(100):
            if cls.server.started:
                break
            time.sleep(0.05)
        assert cls.server.started, "uvicorn n'a pas démarré"

    @classmethod
    def tearDownClass(cls):
        cls.server.should_exit = True
        cls.thread.join(5)

    def _read_until(self, headers, needle, timeout=5.0):
        import httpx
        import time
        buf, deadline = "", time.time() + timeout
        with httpx.stream("GET", f"http://127.0.0.1:{self.port}/api/events", headers=headers,
                          timeout=timeout) as r:
            self.assertEqual(r.status_code, 200)
            self.assertTrue(r.headers["content-type"].startswith("text/event-stream"))
            self.assertEqual(r.headers.get("x-accel-buffering"), "no")
            for chunk in r.iter_text():
                buf += chunk
                if needle in buf or time.time() > deadline:
                    break
        return buf

    def test_replays_missed_events(self):
        fp_eel.HUB.publish({"type": "probe", "marker": "sse-replay"})
        last = fp_eel.HUB._seq - 1
        buf = self._read_until({"Last-Event-ID": str(last)}, "sse-replay")
        self.assertIn("retry: 2000", buf)
        self.assertIn(f"id: {last + 1}", buf)
        payload = [ln[6:] for ln in buf.splitlines() if ln.startswith("data: ")][-1]
        self.assertEqual(json.loads(payload)["marker"], "sse-replay")

    def test_live_event_from_engine_thread(self):
        import threading
        import time
        threading.Timer(0.5, lambda: fp_eel.receiveEvent({"type": "probe", "marker": "sse-live"})).start()
        buf = self._read_until({}, "sse-live")
        self.assertIn('"marker": "sse-live"', buf.replace('"marker":"sse-live"', '"marker": "sse-live"'))


if __name__ == "__main__":
    unittest.main()
