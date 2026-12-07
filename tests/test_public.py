"""Tests de l'accès public restreint (public_access.py + routes /api/public/*).

    python -m unittest tests.test_public -v

Aucun workflow n'est lancé : app.py est remplacé par un double (FakeApp).
"""

import json
import sys
import threading
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

try:
    from fastapi.testclient import TestClient
    import api as fp_api
    import fp_eel
    import public_access as pa
    HAVE_FASTAPI = True
except ImportError:
    HAVE_FASTAPI = False

TOKEN = "s3cret"
AUTH = {"Authorization": "Bearer " + TOKEN}


class FakePortal:
    cards = {
        "carte-lieu.yaml": {"title": "Carte lieu", "summary": "Affiche un lieu.", "ready": True, "error": ""},
        "hello-world.yaml": {"title": "Hello", "summary": "", "ready": True, "error": ""},
    }

    def card(self, filename):
        if filename not in self.cards:
            raise KeyError(filename)
        return self.cards[filename]


class FakeApp:
    """Double minimal d'app.py."""

    def __init__(self):
        self.PORTAL = FakePortal()
        self._run_busy = threading.Event()
        self.started, self.inputs, self.stops = [], [], 0
        self.fail_with = None

    def portal_run(self, filename, inputs=None):
        if self.fail_with:
            return {"ok": False, "error": self.fail_with}
        self.started.append(filename)
        self._run_busy.set()
        return {"ok": True}

    def submit_input(self, text, cancelled=False):
        self.inputs.append(text)
        return {"ok": True}

    def portal_stop(self):
        self.stops += 1
        self._run_busy.clear()
        return {"ok": True}


def make_public(**kwargs):
    app = FakeApp()
    kwargs.setdefault("workflows", ["carte-lieu.yaml"])
    public = pa.PublicAccess(app, fp_eel.EventHub(), **kwargs)
    return app, public


def engine(public, app, event):
    """Un événement du moteur ; la fin du lancement libère aussi le verrou « occupé »."""
    public.on_engine_event(event)
    if event.get("type") in ("workflow_done", "workflow_error", "workflow_cancelled"):
        app._run_busy.clear()


class PagePositionTests(unittest.TestCase):
    def test_position_card_never_sends_the_position_to_the_server(self):
        page = (ROOT / "ui" / "public.html").read_text(encoding="utf-8")
        debut = page.index("function locate(card)")
        fin = page.index('fetch("/api/public/workflows")')
        code = page[debut:fin]
        self.assertIn("getCurrentPosition", code)
        for interdit in ("fetch(", "post(", "XMLHttpRequest", "sendBeacon", "EventSource", "localStorage"):
            self.assertNotIn(interdit, code)                  # ni envoi réseau, ni mémorisation de la position


class PageStatsTests(unittest.TestCase):
    def test_public_page_loads_goatcounter_and_portal_does_not(self):
        public = (ROOT / "ui" / "public.html").read_text(encoding="utf-8")
        portal = (ROOT / "ui" / "portal.html").read_text(encoding="utf-8")
        self.assertIn('data-goatcounter="https://artydev.goatcounter.com/count"', public)
        self.assertIn('id="visits"', public)             # emplacement du compteur visible
        self.assertIn("/counter/TOTAL.json", public)
        self.assertNotIn("goatcounter", portal)          # les visites du propriétaire ne sont pas comptées


@unittest.skipUnless(HAVE_FASTAPI, "fastapi et httpx requis")
class CategoryTests(unittest.TestCase):
    def test_list_carries_a_bounded_category_and_is_sorted_by_it(self):
        app, public = make_public(workflows=["carte-lieu.yaml", "hello-world.yaml", "troisieme.yaml"])
        app.PORTAL.cards = {
            "carte-lieu.yaml": {"title": "Carte lieu", "ready": True, "category": "  Cartes   et territoire "},
            "hello-world.yaml": {"title": "Hello", "ready": True},                       # sans catégorie
            "troisieme.yaml": {"title": "Alpha", "ready": True, "category": "X" * 100},
        }
        items = public.list_workflows()
        self.assertEqual([i["category"] for i in items], ["Autres", "Cartes et territoire", "X" * 40])
        self.assertEqual([i["filename"] for i in items], ["hello-world.yaml", "carte-lieu.yaml", "troisieme.yaml"])


@unittest.skipUnless(HAVE_FASTAPI, "fastapi et httpx requis")
class PolicyTests(unittest.TestCase):
    def test_lists_only_public_and_ready_workflows(self):
        app, public = make_public()
        self.assertEqual([w["filename"] for w in public.list_workflows()], ["carte-lieu.yaml"])
        app.PORTAL.cards["carte-lieu.yaml"] = dict(app.PORTAL.cards["carte-lieu.yaml"], ready=False)
        self.assertEqual(public.list_workflows(), [])
        app.PORTAL.cards["carte-lieu.yaml"]["ready"] = True

    def test_refuses_non_public_workflow(self):
        app, public = make_public()
        for name in ("hello-world.yaml", "../app.py", "", "carte-lieu.yaml/../hello-world.yaml"):
            result = public.start("1.1.1.1", name)
            self.assertEqual((result["ok"], result["status"]), (False, 403), name)
        self.assertEqual(app.started, [])

    def test_one_run_at_a_time(self):
        app, public = make_public()
        first = public.start("1.1.1.1", "carte-lieu.yaml")
        self.assertTrue(first["ok"])
        second = public.start("2.2.2.2", "carte-lieu.yaml")
        self.assertEqual((second["ok"], second["status"]), (False, 409))
        self.assertTrue(second.get("busy"))         # la page publique réessaie seule quand le service est occupé
        engine(public, app, {"type": "workflow_done"})
        self.assertTrue(public.start("2.2.2.2", "carte-lieu.yaml")["ok"])

    def test_page_shows_the_usage_limit_from_the_server(self):
        page = (ROOT / "ui" / "public.html").read_text(encoding="utf-8")
        self.assertIn('id="limite"', page)
        self.assertIn("il est limité à", page)
        self.assertIn("data.per_hour", page)

    def test_page_retries_by_itself_when_busy(self):
        page = (ROOT / "ui" / "public.html").read_text(encoding="utf-8")
        self.assertIn("Un autre lancement est en cours, nouvelle tentative dans", page)
        self.assertIn("data.busy", page)

    def test_busy_when_an_admin_run_is_active(self):
        app, public = make_public()
        app._run_busy.set()
        self.assertEqual(public.start("1.1.1.1", "carte-lieu.yaml")["status"], 409)

    def test_rate_limit_per_ip_and_window(self):
        now = [1000.0]
        app, public = make_public(per_hour=2, clock=lambda: now[0])
        for _ in range(2):
            self.assertTrue(public.start("1.1.1.1", "carte-lieu.yaml")["ok"])
            engine(public, app, {"type": "workflow_done"})
        self.assertEqual(public.start("1.1.1.1", "carte-lieu.yaml")["status"], 429)
        self.assertTrue(public.start("9.9.9.9", "carte-lieu.yaml")["ok"])        # autre adresse : autorisée
        engine(public, app, {"type": "workflow_done"})
        now[0] += pa.WINDOW_SECONDS + 1
        self.assertTrue(public.start("1.1.1.1", "carte-lieu.yaml")["ok"])         # la fenêtre a expiré

    def test_rate_limit_message_tells_how_long_to_wait(self):
        now = [1000.0]
        app, public = make_public(per_hour=2, clock=lambda: now[0])
        for _ in range(2):
            self.assertTrue(public.start("1.1.1.1", "carte-lieu.yaml")["ok"])
            engine(public, app, {"type": "workflow_done"})
        now[0] += 600                                  # 10 minutes plus tard : il reste 50 minutes
        refused = public.start("1.1.1.1", "carte-lieu.yaml")
        self.assertEqual(refused["status"], 429)
        self.assertEqual(refused["error"], "Trop de lancements : réessayez dans 50 minutes.")
        now[0] += 3000 - 30                            # à 30 s de la fin
        self.assertEqual(public.start("1.1.1.1", "carte-lieu.yaml")["error"],
                         "Trop de lancements : réessayez dans moins d'une minute.")

    def test_delay_text(self):
        for seconds, text in ((5, "dans moins d'une minute"), (60, "dans 1 minute"), (61, "dans 2 minutes"),
                              (3000, "dans 50 minutes"), (3600, "dans 1 h 00"), (3900, "dans 1 h 05")):
            self.assertEqual(pa._delay_text(seconds), text, seconds)

    def test_failed_start_releases_the_slot_and_is_not_counted(self):
        app, public = make_public(per_hour=1)
        app.fail_with = "Prérequis manquants"
        self.assertFalse(public.start("1.1.1.1", "carte-lieu.yaml")["ok"])
        app.fail_with = None
        self.assertTrue(public.start("1.1.1.1", "carte-lieu.yaml")["ok"])

    def test_engine_error_details_are_never_returned_to_the_public(self):
        app, public = make_public()
        app.fail_with = "FileNotFoundError: /srv/flow/secret/path.yaml"
        result = public.start("1.1.1.1", "carte-lieu.yaml")
        self.assertFalse(result["ok"])
        self.assertEqual(result["error"], "Lancement impossible.")
        self.assertNotIn("/srv", str(result))

    def test_answer_needs_the_right_token(self):
        app, public = make_public()
        token = public.start("1.1.1.1", "carte-lieu.yaml")["token"]
        for bad in ("", "x", token + "x"):
            self.assertEqual(public.answer(bad, "Lyon")["status"], 404)
        self.assertEqual(public.answer(token, "  ")["status"], 400)
        self.assertEqual(public.answer(token, "x" * (pa.MAX_ANSWER + 1))["status"], 400)
        self.assertEqual(app.inputs, [])
        self.assertTrue(public.answer(token, "Lyon")["ok"])
        self.assertEqual(app.inputs, ["Lyon"])

    def test_events_are_filtered_and_sanitised(self):
        app, public = make_public()
        token = public.start("1.1.1.1", "carte-lieu.yaml")["token"]
        engine(public, app, {"type": "workflow_start", "name": "carte-lieu"})
        engine(public, app, {"type": "step_done", "step_id": "geocode", "output": "SECRET=abc /home/x"})
        engine(public, app, {"type": "user_input_required", "prompt": "Quel lieu ?", "default": "Tour Eiffel",
                             "required": True, "voice": False, "language": "fr"})
        engine(public, app, {"type": "step_done", "step_id": "open",
                             "output": "x\nFLOWPORTAL_OPEN=https://www.openstreetmap.org/?mlat=1&mlon=2\n"})
        engine(public, app, {"type": "workflow_done"})
        seen = [json.loads(data) for _, data in public.hub._buffer]
        self.assertEqual([e["type"] for e in seen], ["input", "open", "done"])
        self.assertTrue(all(e["token"] == token for e in seen))
        dump = json.dumps(seen)
        self.assertNotIn("SECRET", dump)
        self.assertNotIn("/home/x", dump)

    def test_only_https_links_are_forwarded(self):
        app, public = make_public()
        public.start("1.1.1.1", "carte-lieu.yaml")
        for url in ("javascript:alert(1)", "http://example.com", "file:///etc/passwd", "output/a/carte.html"):
            engine(public, app, {"type": "step_done", "output": "FLOWPORTAL_OPEN=" + url})
        self.assertEqual(len(public.hub._buffer), 0)

    def test_engine_events_are_ignored_without_a_public_run(self):
        app, public = make_public()
        engine(public, app, {"type": "user_input_required", "prompt": "admin"})
        engine(public, app, {"type": "step_done", "output": "FLOWPORTAL_OPEN=https://example.com"})
        self.assertEqual(len(public.hub._buffer), 0)

    def test_human_approval_stops_the_run(self):
        app, public = make_public()
        public.start("1.1.1.1", "carte-lieu.yaml")
        engine(public, app, {"type": "human_approval_required", "message": "ok ?"})
        self.assertEqual(app.stops, 1)
        self.assertEqual(json.loads(public.hub._buffer[-1][1])["type"], "error")
        self.assertTrue(public.start("1.1.1.1", "carte-lieu.yaml")["ok"])

    def test_timeout_stops_the_run(self):
        app, public = make_public(run_seconds=5)
        token = public.start("1.1.1.1", "carte-lieu.yaml")["token"]
        public._expire(token)
        self.assertEqual(app.stops, 1)
        self.assertEqual(json.loads(public.hub._buffer[-1][1])["type"], "error")
        public._expire(token)                                                    # déjà terminé : sans effet
        self.assertEqual(app.stops, 1)

    def test_cancel(self):
        app, public = make_public()
        token = public.start("1.1.1.1", "carte-lieu.yaml")["token"]
        self.assertEqual(public.cancel("wrong")["status"], 404)
        self.assertTrue(public.cancel(token)["ok"])
        self.assertEqual(app.stops, 1)

    def test_client_ip_uses_the_last_forwarded_value(self):
        self.assertEqual(pa.client_ip({"x-forwarded-for": "6.6.6.6, 1.2.3.4"}, "10.0.0.1"), "1.2.3.4")
        self.assertEqual(pa.client_ip({}, "10.0.0.1"), "10.0.0.1")


class AbandonTests(unittest.TestCase):
    """Un visiteur qui part (onglet fermé) ne doit pas bloquer les autres jusqu'à la durée maximale."""

    GRACE = 0.2

    def test_run_nobody_connects_to_is_released(self):
        app, public = make_public(abandon_seconds=self.GRACE)
        self.assertTrue(public.start("1.1.1.1", "carte-lieu.yaml")["ok"])
        time.sleep(self.GRACE * 3)
        self.assertEqual(app.stops, 1)
        self.assertIsNone(public._active)

    def test_connected_visitor_keeps_the_slot(self):
        app, public = make_public(abandon_seconds=self.GRACE)
        token = public.start("1.1.1.1", "carte-lieu.yaml")["token"]
        public.watch(token)
        time.sleep(self.GRACE * 3)
        self.assertEqual(app.stops, 0)
        self.assertEqual(public._active, token)
        public.cancel(token)

    def test_closing_the_tab_releases_the_slot(self):
        app, public = make_public(abandon_seconds=self.GRACE)
        token = public.start("1.1.1.1", "carte-lieu.yaml")["token"]
        public.watch(token)
        public.unwatch(token)                       # onglet fermé
        time.sleep(self.GRACE * 3)
        self.assertEqual(app.stops, 1)
        self.assertTrue(public.start("9.9.9.9", "carte-lieu.yaml")["ok"])      # un autre visiteur peut lancer

    def test_quick_reconnect_keeps_the_run(self):
        app, public = make_public(abandon_seconds=self.GRACE)
        token = public.start("1.1.1.1", "carte-lieu.yaml")["token"]
        public.watch(token)
        public.unwatch(token)                       # coupure réseau…
        time.sleep(self.GRACE / 4)
        public.watch(token)                         # …le navigateur se reconnecte seul
        time.sleep(self.GRACE * 3)
        self.assertEqual(app.stops, 0)
        public.cancel(token)

    def test_unknown_or_finished_tokens_are_ignored(self):
        app, public = make_public(abandon_seconds=self.GRACE)
        public.watch("inconnu"); public.unwatch("inconnu")
        token = public.start("1.1.1.1", "carte-lieu.yaml")["token"]
        public.watch(token)
        engine(public, app, {"type": "workflow_done"})
        public.unwatch(token)                       # le flux se ferme après la fin : rien à arrêter
        time.sleep(self.GRACE * 3)
        self.assertEqual(app.stops, 0)
        self.assertEqual(dict(public._watchers), {})


@unittest.skipUnless(HAVE_FASTAPI, "fastapi et httpx requis")
class HttpTests(unittest.TestCase):
    def setUp(self):
        self.fake, self.public = make_public()
        self.client = TestClient(fp_api.create_app(token=TOKEN, manage_agent=False, public=self.public))

    def post(self, url, body, headers=None):
        return self.client.post(url, json=body, headers=headers or {})

    def test_public_page_uses_the_site_stylesheet(self):
        page = self.client.get("/public.html")
        self.assertIn('href="/portal.css"', page.text)
        css = self.client.get("/portal.css")
        self.assertEqual(css.status_code, 200)
        self.assertIn("--accent", css.text)
        # la page n'a besoin d'aucun autre fichier : scripts du portail et pages d'administration restent fermés
        for path in ("/core.js", "/state.js", "/main.js", "/eel-shim.js", "/yaml-editor.js"):
            self.assertEqual(self.client.get(path).status_code, 401, path)

    def test_anonymous_gets_the_public_page_and_list(self):
        self.assertEqual(self.client.get("/public.html").status_code, 200)
        r = self.client.get("/api/public/workflows")
        self.assertEqual([w["filename"] for w in r.json()["workflows"]], ["carte-lieu.yaml"])
        self.assertIsInstance(r.json()["per_hour"], int)         # la page en tire la phrase sur les limites d'usage
        self.assertGreaterEqual(r.json()["per_hour"], 1)

    def test_root_redirects_anonymous_to_public_page_and_admin_to_portal(self):
        anonymous = self.client.get("/", follow_redirects=False)
        self.assertEqual(anonymous.headers["location"], "/public.html")
        admin = self.client.get("/", headers=AUTH, follow_redirects=False)
        self.assertEqual(admin.headers["location"], "/portal.html")

    def test_anonymous_cannot_reach_anything_else(self):
        for method, url in (("post", "/api/call/portal_list"), ("post", "/api/call/portal_save"),
                            ("post", "/api/call/portal_delete"), ("post", "/api/call/portal_run"),
                            ("post", "/api/call/portal_assist"), ("get", "/api/events"),
                            ("get", "/portal.html"), ("get", "/index.html"), ("get", "/chat.html"),
                            ("get", "/files/output/x.html"), ("get", "/api/docs"), ("get", "/openapi.json"),
                            ("get", "/eel.js"), ("get", "/api/public"), ("get", "/publicX")):
            r = self.client.request(method.upper(), url, json={"args": []} if method == "post" else None)
            self.assertIn(r.status_code, (401, 404), url)
            self.assertNotEqual(r.status_code, 200, url)
        self.assertEqual(self.fake.started, [])

    def test_admin_token_still_works(self):
        r = self.post("/api/call/portal_list", {"args": []}, AUTH)
        self.assertEqual(r.status_code, 200)

    def test_run_input_and_refusals(self):
        refused = self.post("/api/public/run", {"workflow": "hello-world.yaml"})
        self.assertEqual(refused.status_code, 403)
        self.assertEqual(self.post("/api/public/run", {"workflow": "../app.py"}).status_code, 403)
        ok = self.post("/api/public/run", {"workflow": "carte-lieu.yaml"})
        self.assertEqual(ok.status_code, 200)
        token = ok.json()["token"]
        self.assertEqual(self.fake.started, ["carte-lieu.yaml"])
        self.assertEqual(self.post("/api/public/input", {"token": "nope", "text": "Lyon"}).status_code, 404)
        self.assertEqual(self.post("/api/public/input", {"token": token, "text": "Lyon"}).status_code, 200)
        self.assertEqual(self.fake.inputs, ["Lyon"])
        self.assertEqual(self.post("/api/public/run", {"workflow": "carte-lieu.yaml"}).status_code, 409)

    def test_json_content_type_required(self):
        r = self.client.post("/api/public/run", content='{"workflow": "carte-lieu.yaml"}',
                             headers={"Content-Type": "text/plain"})
        self.assertEqual(r.status_code, 415)
        self.assertEqual(self.fake.started, [])

    def test_garbage_bodies_do_not_crash(self):
        for raw in ("", "[]", "null", "{bad"):
            r = self.client.post("/api/public/run", content=raw, headers={"Content-Type": "application/json"})
            self.assertEqual(r.status_code, 403, raw)

    def test_public_access_needs_a_token_and_workflows(self):
        no_token = TestClient(fp_api.create_app(manage_agent=False, public=self.public))
        self.assertEqual(no_token.get("/api/public/workflows").status_code, 404)    # route absente
        _, empty = make_public(workflows=[])
        off = TestClient(fp_api.create_app(token=TOKEN, manage_agent=False, public=empty))
        self.assertEqual(off.get("/public.html").status_code, 401)
        self.assertEqual(off.get("/api/public/workflows").status_code, 401)


@unittest.skipUnless(HAVE_FASTAPI, "fastapi et httpx requis")
class IsolationTests(unittest.TestCase):
    """Flux SSE réel : un visiteur ne reçoit que les événements de son propre jeton."""

    @classmethod
    def setUpClass(cls):
        import socket
        import uvicorn
        cls.fake, cls.public = make_public()
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            cls.port = s.getsockname()[1]
        app = fp_api.create_app(token=TOKEN, manage_agent=False, public=cls.public)
        cls.server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=cls.port, log_level="warning"))
        cls.thread = threading.Thread(target=cls.server.run, daemon=True)
        cls.thread.start()
        for _ in range(100):
            if cls.server.started:
                break
            time.sleep(0.05)
        assert cls.server.started

    @classmethod
    def tearDownClass(cls):
        cls.server.should_exit = True
        cls.thread.join(5)

    def read(self, token, needle, headers=None):
        import httpx
        buf, deadline = "", time.time() + 4
        try:
            with httpx.stream("GET", f"http://127.0.0.1:{self.port}/api/public/events", params={"token": token},
                              headers=headers or {}, timeout=2) as r:
                self.assertEqual(r.status_code, 200)
                for chunk in r.iter_text():
                    buf += chunk
                    if needle in buf or time.time() > deadline:
                        break
        except httpx.ReadTimeout:                  # rien à recevoir : le serveur ne renvoie que des signes de vie
            pass
        return buf

    def test_each_visitor_only_sees_their_own_events(self):
        self.public.hub.publish({"token": "tok-A", "type": "input", "prompt": "pour A"})
        self.public.hub.publish({"token": "tok-B", "type": "open", "url": "https://example.com/b-only"})
        seen_a = self.read("tok-A", "pour A")
        self.assertIn("pour A", seen_a)
        self.assertNotIn("b-only", seen_a)
        self.assertNotIn("tok-A", seen_a)                                         # le jeton n'est pas renvoyé
        seen_b = self.read("tok-B", "b-only")
        self.assertIn("b-only", seen_b)
        self.assertNotIn("pour A", seen_b)

    def test_no_or_wrong_token_receives_nothing(self):
        self.public.hub.publish({"token": "tok-C", "type": "input", "prompt": "secret-c"})
        self.assertNotIn("secret-c", self.read("", "secret-c"))
        self.assertNotIn("secret-c", self.read("tok-X", "secret-c"))

    def test_the_admin_stream_is_not_open_to_anonymous_visitors(self):
        import httpx
        r = httpx.get(f"http://127.0.0.1:{self.port}/api/events", timeout=5)
        self.assertEqual(r.status_code, 401)


if __name__ == "__main__":
    unittest.main()
