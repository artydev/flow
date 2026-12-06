"""Tests des images envoyées par les visiteurs publics (public_images.py + routes /api/public/upload et /result).

    python -m unittest tests.test_public_images -v

Aucun workflow n'est lancé : app.py est remplacé par le double de tests.test_public.
"""

import io
import json
import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

try:
    from PIL import Image
    HAVE_PIL = True
except ImportError:
    HAVE_PIL = False

try:
    from fastapi.testclient import TestClient
    import api as fp_api
    from tests.test_public import TOKEN, engine, make_public
    HAVE_FASTAPI = True
except ImportError:
    HAVE_FASTAPI = False

if HAVE_PIL:
    import public_images as pi


def image_bytes(size=(64, 48), fmt="PNG", mode="RGB", **save_args):
    buffer = io.BytesIO()
    Image.new(mode, size, (200, 30, 30, 255) if mode == "RGBA" else (200, 30, 30)).save(buffer, fmt, **save_args)
    return buffer.getvalue()


@unittest.skipUnless(HAVE_PIL, "Pillow requis")
class StoreUploadTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.images = pi.PublicImages(Path(self._tmp.name), max_bytes=2_000_000, max_side=100,
                                      max_source_pixels=1_000_000, ttl=60)

    def test_large_image_is_downscaled_and_reencoded_as_jpeg(self):
        info = self.images.store_upload(image_bytes((400, 200), "JPEG"))
        self.assertEqual((info["width"], info["height"]), (100, 50))      # plus grand côté borné, proportions gardées
        stored = self.images.upload_file(info["id"])
        self.assertEqual(stored.suffix, ".jpg")
        with Image.open(stored) as img:
            self.assertEqual((img.format, img.size), ("JPEG", (100, 50)))

    def test_transparency_is_kept_as_png(self):
        info = self.images.store_upload(image_bytes((40, 40), "PNG", "RGBA"))
        self.assertEqual(self.images.upload_file(info["id"]).suffix, ".png")

    def test_exif_orientation_is_applied(self):
        exif = Image.Exif()
        exif[0x0112] = 6                                                   # à tourner de 90°
        info = self.images.store_upload(image_bytes((80, 40), "JPEG", exif=exif))
        self.assertEqual((info["width"], info["height"]), (40, 80))

    def test_identifier_is_random_and_well_formed(self):
        first = self.images.store_upload(image_bytes())["id"]
        second = self.images.store_upload(image_bytes())["id"]
        self.assertNotEqual(first, second)
        for ident in (first, second):
            self.assertRegex(ident, r"^[A-Za-z0-9_-]{22}$")

    def test_refuses_what_is_not_a_plain_image(self):
        cases = {
            "empty": b"",
            "text": b"ceci n'est pas une image",
            "html": b"<html><script>alert(1)</script></html>",
            "truncated": image_bytes((50, 50), "JPEG")[:40],
            "tiff": image_bytes((20, 20), "TIFF"),                         # format reconnu mais non accepté
        }
        for label, data in cases.items():
            with self.assertRaises(pi.ImageRefused, msg=label):
                self.images.store_upload(data)
        self.assertEqual(list(self.images.uploads.iterdir()), [])

    def test_refuses_oversized_bytes_and_pixels_with_413(self):
        with self.assertRaises(pi.ImageRefused) as heavy:
            self.images.store_upload(b"\0" * (self.images.max_bytes + 1))
        self.assertEqual(heavy.exception.status, 413)
        with self.assertRaises(pi.ImageRefused) as huge:                    # 1200 x 1000 > 1 000 000 pixels
            self.images.store_upload(image_bytes((1200, 1000), "PNG"))
        self.assertEqual(huge.exception.status, 413)

    def test_messages_never_leak_paths_or_internals(self):
        with self.assertRaises(pi.ImageRefused) as caught:
            self.images.store_upload(b"garbage")
        message = str(caught.exception)
        self.assertNotIn(self._tmp.name, message)
        self.assertNotIn("Traceback", message)


@unittest.skipUnless(HAVE_PIL, "Pillow requis")
class LookupTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.now = [time.time()]
        self.images = pi.PublicImages(Path(self._tmp.name), ttl=60, clock=lambda: self.now[0])

    def test_upload_file_only_accepts_generated_identifiers(self):
        ident = self.images.store_upload(image_bytes())["id"]
        self.assertIsNotNone(self.images.upload_file(ident))
        for bad in ("../../etc/passwd", "..", "", "x" * 22 + "/..", ident[:-1], ident + "a", None, 12345,
                    ident.replace(ident[0], "/")):
            self.assertIsNone(self.images.upload_file(bad), repr(bad))

    def test_result_file_needs_a_random_name_with_an_image_extension(self):
        name = "A" * 22 + ".jpg"
        (self.images.results / name).write_bytes(b"x")
        self.assertIsNotNone(self.images.result_file(name))
        for bad in ("../app.py", "app.py", "A" * 22 + ".html", "A" * 22 + ".jpg/..", "A" * 21 + ".jpg", "", None):
            self.assertIsNone(self.images.result_file(bad), repr(bad))

    def test_page_file_needs_a_random_identifier_and_expires(self):
        ident = "P" * 22
        (self.images.pages / (ident + ".html")).write_text("<p>ok</p>", encoding="utf-8")
        self.assertIsNotNone(self.images.page_file(ident))
        for bad in ("../app", "..", "", "P" * 21, "P" * 23, ident + ".html", None, 12):
            self.assertIsNone(self.images.page_file(bad), repr(bad))
        self.assertEqual(self.images.sweep(), 0)
        self.now[0] += 61
        self.assertEqual(self.images.sweep(), 1)
        self.assertIsNone(self.images.page_file(ident))
        self.assertTrue(self.images.pages.is_dir())                      # le dossier lui-même est gardé

    def test_sweep_also_removes_left_over_run_folders(self):
        failed_run = Path(self._tmp.name) / "image-edit-public_2026-11-30_20-48-51"
        failed_run.mkdir()
        (failed_run / "args.json").write_text("{}", encoding="utf-8")
        self.assertEqual(self.images.sweep(), 0)                        # récent : gardé
        self.now[0] += 61
        self.assertEqual(self.images.sweep(), 1)
        self.assertFalse(failed_run.exists())
        self.assertTrue(self.images.uploads.is_dir() and self.images.results.is_dir())

    def test_sweep_removes_expired_files_only(self):
        ident = self.images.store_upload(image_bytes())["id"]
        (self.images.results / ("B" * 22 + ".png")).write_bytes(b"x")
        self.assertEqual(self.images.sweep(), 0)
        self.now[0] += 61
        self.assertEqual(self.images.sweep(), 2)
        self.assertIsNone(self.images.upload_file(ident))


@unittest.skipUnless(HAVE_PIL and HAVE_FASTAPI, "Pillow, fastapi et httpx requis")
class UploadRouteTests(unittest.TestCase):
    OCTET = {"Content-Type": "application/octet-stream"}

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.images = pi.PublicImages(Path(self._tmp.name), max_bytes=500_000, max_side=100)
        self.app, self.public = make_public(images=self.images)
        self.client = TestClient(fp_api.create_app(token=TOKEN, manage_agent=False, public=self.public))

    def start_run(self, awaiting=True):
        token = self.client.post("/api/public/run", json={"workflow": "carte-lieu.yaml"}).json()["token"]
        if awaiting:
            engine(self.public, self.app, {"type": "user_input_required", "prompt": "Votre image ?",
                                           "default": "ne pas montrer", "upload": "image"})
        return token

    def upload(self, token, data=None, headers=None):
        return self.client.post(f"/api/public/upload?token={token}", content=data if data is not None else image_bytes(),
                                headers=headers or self.OCTET)

    def last_public_event(self):
        return json.loads(self.public.hub._buffer[-1][1])

    def test_upload_prompt_is_published_without_the_default_text(self):
        token = self.start_run()
        event = self.last_public_event()
        self.assertEqual((event["type"], event["upload"], event["default"], event["token"]),
                         ("input", "image", "", token))

    def test_happy_path_answers_the_workflow_with_the_identifier(self):
        token = self.start_run()
        reply = self.upload(token)
        self.assertEqual(reply.status_code, 200)
        self.assertEqual(reply.json()["ok"], True)
        (ident,) = self.app.inputs
        self.assertRegex(ident, r"^[A-Za-z0-9_-]{22}$")
        self.assertTrue(self.images.upload_file(ident).is_file())

    def test_only_one_upload_per_question(self):
        token = self.start_run()
        self.assertEqual(self.upload(token).status_code, 200)
        self.assertEqual(self.upload(token).status_code, 409)
        self.assertEqual(len(self.app.inputs), 1)

    def test_no_upload_unless_the_workflow_asks_for_one(self):
        token = self.start_run(awaiting=False)
        self.assertEqual(self.upload(token).status_code, 409)
        self.assertEqual(self.upload("not-a-token").status_code, 409)
        self.assertEqual(self.upload("").status_code, 409)
        self.assertEqual(self.app.inputs, [])
        self.assertEqual(list(self.images.uploads.iterdir()), [])

    def test_upload_closes_when_the_run_ends(self):
        token = self.start_run()
        engine(self.public, self.app, {"type": "workflow_done"})
        self.assertEqual(self.upload(token).status_code, 409)

    def test_text_answers_are_refused_while_an_image_is_awaited(self):
        token = self.start_run()
        refused = self.client.post("/api/public/input", json={"token": token, "text": "A" * 22})
        self.assertEqual(refused.status_code, 400)
        self.assertEqual(self.app.inputs, [])
        self.assertEqual(self.upload(token).status_code, 200)             # la voie normale reste ouverte

    def test_a_bad_file_can_be_replaced(self):
        token = self.start_run()
        bad = self.upload(token, b"pas une image")
        self.assertEqual(bad.status_code, 400)
        self.assertNotIn("Traceback", bad.text)
        self.assertEqual(self.app.inputs, [])
        self.assertEqual(self.upload(token).status_code, 200)             # l'envoi est rouvert

    def test_too_heavy_is_refused_before_and_while_reading(self):
        token = self.start_run()
        big = b"\0" * (self.images.max_bytes + 10)
        self.assertEqual(self.upload(token, big).status_code, 413)
        self.assertEqual(self.upload(token).status_code, 200)

    def test_content_type_must_be_octet_stream(self):
        token = self.start_run()
        self.assertEqual(self.upload(token, headers={"Content-Type": "text/plain"}).status_code, 415)
        self.assertEqual(self.upload(token, headers={"Content-Type": "application/json"}).status_code, 415)
        self.assertEqual(self.upload(token).status_code, 200)

    def test_without_image_support_the_prompt_stays_a_text_question(self):
        app, public = make_public(images=None)
        client = TestClient(fp_api.create_app(token=TOKEN, manage_agent=False, public=public))
        token = client.post("/api/public/run", json={"workflow": "carte-lieu.yaml"}).json()["token"]
        engine(public, app, {"type": "user_input_required", "prompt": "Image ?", "default": "x", "upload": "image"})
        event = json.loads(public.hub._buffer[-1][1])
        self.assertNotIn("upload", event)
        self.assertEqual(client.post(f"/api/public/upload?token={token}", content=b"x",
                                     headers=self.OCTET).status_code, 404)

    def test_result_is_served_by_name_only(self):
        name = "C" * 22 + ".jpg"
        (self.images.results / name).write_bytes(image_bytes((10, 10), "JPEG"))
        ok = self.client.get(f"/api/public/result/{name}")
        self.assertEqual(ok.status_code, 200)
        self.assertEqual(ok.headers["content-type"], "image/jpeg")
        self.assertEqual(ok.headers["x-content-type-options"], "nosniff")
        for bad in ("../../app.py", "..%2F..%2Fapp.py", "app.py", "C" * 22 + ".html", "D" * 22 + ".jpg"):
            # « ../ » est normalisé par le client vers un autre chemin (refusé sans jeton) ; les autres noms : 404
            self.assertIn(self.client.get(f"/api/public/result/{bad}").status_code, (401, 404), bad)

    def test_page_is_served_in_a_sandbox_by_random_name_only(self):
        name = "Q" * 22
        (self.images.pages / (name + ".html")).write_text("<h1>Bonjour</h1>", encoding="utf-8")
        ok = self.client.get(f"/api/public/page/{name}")
        self.assertEqual(ok.status_code, 200)
        self.assertTrue(ok.headers["content-type"].startswith("text/html"))
        self.assertIn("sandbox", ok.headers["content-security-policy"])
        self.assertNotIn("allow-same-origin", ok.headers["content-security-policy"])
        self.assertIn("default-src 'none'", ok.headers["content-security-policy"])
        self.assertEqual(ok.headers["x-content-type-options"], "nosniff")
        for bad in ("app.py", "Q" * 21, "Q" * 22 + ".html", "R" * 22, "..%2Fapp"):
            self.assertIn(self.client.get(f"/api/public/page/{bad}").status_code, (401, 404), bad)

    def test_other_anonymous_paths_stay_closed(self):
        for url in ("/tmp/public/results/x.jpg", "/files/tmp/public/uploads/x.jpg", "/api/public/uploads"):
            self.assertIn(self.client.get(url).status_code, (401, 404), url)


if __name__ == "__main__":
    unittest.main()


@unittest.skipUnless(HAVE_PIL, "Pillow requis")
class EditorStoreTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.now = [1000.0]
        self.images = pi.PublicImages(Path(self._tmp.name), ttl=60, editor_ttl=600, editor_max_pixels=1_000_000,
                                      clock=lambda: self.now[0])
        self.sid = "S" * 22
        self.path = self.images.editor / (self.sid + ".jpg")
        Image.new("RGB", (200, 100), (10, 120, 200)).save(self.path, "JPEG")

    def test_lookup_requires_a_well_formed_identifier(self):
        self.assertEqual(self.images.editor_file(self.sid), self.path)
        for bad in ("", "short", "../../app", "S" * 21, "S" * 23, None, 5):
            self.assertIsNone(self.images.editor_file(bad), repr(bad))

    def test_session_outlives_uploads_and_is_extended_by_use(self):
        import os
        os.utime(self.path, (1000.0, 1000.0))
        self.now[0] = 1000.0 + 500
        self.assertEqual(self.images.editor_file(self.sid), self.path)     # < editor_ttl : gardée, et prolongée
        self.assertGreater(self.path.stat().st_mtime, 1000.0)
        os.utime(self.path, (1000.0, 1000.0))
        self.now[0] = 1000.0 + 601
        self.assertIsNone(self.images.editor_file(self.sid))                # > editor_ttl : balayée
        self.assertFalse(self.path.exists())

    def test_sweep_keeps_the_editor_folder_itself(self):
        self.now[0] += 100_000
        self.images.sweep()
        self.assertTrue(self.images.editor.is_dir())

    def test_render_and_export(self):
        body, mime, w, h = self.images.editor_render(self.path, [{"op": "crop", "x": 0, "y": 0, "w": 50, "h": 100}], fmt="png")
        self.assertEqual((mime, w, h), ("image/png", 100, 100))
        Image.open(io.BytesIO(body)).load()

    def test_render_refuses_oversized_and_unknown_operations(self):
        import image_editor_core as core
        with self.assertRaises(core.BadOps):
            self.images.editor_render(self.path, [{"op": "resize", "pct": 400}, {"op": "resize", "pct": 400}])
        with self.assertRaises(core.BadOps):
            self.images.editor_render(self.path, [{"op": "rm"}])

    def test_render_is_refused_when_two_edits_are_already_running(self):
        self.assertTrue(self.images._slots.acquire(blocking=False))
        self.assertTrue(self.images._slots.acquire(blocking=False))
        try:
            with self.assertRaises(pi.ImageRefused) as cm:
                self.images.editor_render(self.path, [])
            self.assertEqual(cm.exception.status, 503)
        finally:
            self.images._slots.release()
            self.images._slots.release()
        self.images.editor_render(self.path, [])                            # les places sont rendues


@unittest.skipUnless(HAVE_PIL and HAVE_FASTAPI, "Pillow et FastAPI requis")
class EditorRouteTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.images = pi.PublicImages(Path(self._tmp.name), editor_max_pixels=1_000_000)
        self.app, self.public = make_public(images=self.images)
        self.client = TestClient(fp_api.create_app(token=TOKEN, manage_agent=False, public=self.public))
        self.sid = "E" * 22
        Image.new("RGB", (300, 200), (200, 30, 30)).save(self.images.editor / (self.sid + ".jpg"), "JPEG")
        self.base = f"/api/public/editor/{self.sid}"

    def test_page_is_served_without_token_with_a_strict_policy(self):
        r = self.client.get(self.base + "/")
        self.assertEqual(r.status_code, 200)
        self.assertIn("text/html", r.headers["content-type"])
        self.assertIn("default-src 'none'", r.headers["content-security-policy"])
        self.assertIn("frame-ancestors 'none'", r.headers["content-security-policy"])
        self.assertEqual(r.headers["x-content-type-options"], "nosniff")
        self.assertIn('fetch("render"', r.text)                      # URLs relatives : fonctionne sous /api/public/editor/<id>/

    def test_slashless_url_redirects_to_the_slash_form(self):
        r = self.client.get(self.base, follow_redirects=False)
        self.assertEqual((r.status_code, r.headers["location"]), (307, self.base + "/"))

    def test_info_render_and_export(self):
        info = self.client.get(self.base + "/info").json()
        self.assertEqual((info["width"], info["height"], info["public"]), (300, 200, True))
        r = self.client.post(self.base + "/render", json={"ops": [{"op": "rotate", "deg": 90}]})
        self.assertEqual((r.status_code, r.headers["x-size"]), (200, "200x300"))
        r = self.client.post(self.base + "/export", json={"ops": [], "format": "webp", "quality": 70})
        self.assertEqual((r.status_code, r.headers["content-type"]), (200, "image/webp"))

    def test_unknown_malformed_and_traversal_sessions_are_404(self):
        for sid in ("A" * 22, "..%2F..%2Fapp.py", "x", "E" * 21):
            self.assertEqual(self.client.get(f"/api/public/editor/{sid}/").status_code, 404, sid)
            self.assertIn(self.client.post(f"/api/public/editor/{sid}/render", json={}).status_code, (404, 405), sid)

    def test_bad_requests_are_400_or_413_never_500(self):
        for body in ({"ops": [{"op": "nope"}]}, {"ops": 5}, {"ops": [{"op": "blur", "radius": 999}]}):
            self.assertEqual(self.client.post(self.base + "/render", json=body).status_code, 400, body)
        r = self.client.post(self.base + "/render", content=b"{not json")
        self.assertEqual(r.status_code, 400)
        r = self.client.post(self.base + "/render", content=b'{"ops":[],"pad":"' + b"x" * 200_000 + b'"}')
        self.assertEqual(r.status_code, 413)

    def test_no_editor_routes_without_public_images(self):
        public = make_public()[1]
        client = TestClient(fp_api.create_app(token=TOKEN, manage_agent=False, public=public))
        self.assertEqual(client.get(self.base + "/").status_code, 404)

    def test_workflow_is_checked_by_the_engine(self):
        from engine import WorkflowEngine
        eng = WorkflowEngine(str(ROOT / "workflows" / "image-editor-public.yaml"))
        self.assertEqual([s["id"] for s in eng.wf["steps"]], ["image", "session", "menage"])
