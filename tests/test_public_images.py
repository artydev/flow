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

    def test_other_anonymous_paths_stay_closed(self):
        for url in ("/tmp/public/results/x.jpg", "/files/tmp/public/uploads/x.jpg", "/api/public/uploads"):
            self.assertIn(self.client.get(url).status_code, (401, 404), url)


if __name__ == "__main__":
    unittest.main()
