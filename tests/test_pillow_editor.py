"""Tests de tools/pillow_editor.py et du workflow image-editor.yaml.

    python -m unittest tests.test_pillow_editor -v
"""
import io
import json
import os
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tools"))

from PIL import Image  # noqa: E402

import pillow_editor as pe  # noqa: E402
from engine import WorkflowEngine  # noqa: E402
from http.server import ThreadingHTTPServer  # noqa: E402


def sample(size=(400, 200), mode="RGB", color=(200, 40, 40)):
    return Image.new(mode, size, color)


class ApplyOpsTests(unittest.TestCase):
    def test_crop_is_relative(self):
        out = pe.apply_ops(sample((400, 200)), [{"op": "crop", "x": 25, "y": 0, "w": 50, "h": 100}])
        self.assertEqual(out.size, (200, 200))

    def test_resize_percent_and_rotate_expand(self):
        out = pe.apply_ops(sample((400, 200)), [{"op": "resize", "pct": 50}, {"op": "rotate", "deg": 90}])
        self.assertEqual(out.size, (100, 200))

    def test_flip_and_filters_keep_size(self):
        names = ["grayscale", "sepia", "invert", "autocontrast", "equalize", "edges", "emboss", "contour", "smooth", "unsharp"]
        out = pe.apply_ops(sample((64, 48)), [{"op": n} for n in names] + [{"op": "flip", "dir": "h"}])
        self.assertEqual(out.size, (64, 48))

    def test_adjust_and_blur(self):
        out = pe.apply_ops(sample(), [{"op": "adjust", "brightness": 1.5, "contrast": 0.5}, {"op": "blur", "radius": 3}])
        self.assertEqual(out.size, (400, 200))

    def test_grayscale_makes_equal_channels(self):
        px = pe.apply_ops(sample(), [{"op": "grayscale"}]).getpixel((5, 5))
        self.assertEqual(len(set(px)), 1)

    def test_rejects_bad_input(self):
        for bad in ([{"op": "nope"}], [{"op": "blur", "radius": 999}], [{"op": "resize", "pct": 0}],
                    [{"op": "crop", "x": "a"}], ["x"], "x", [{"op": "resize", "pct": 400}] * 4 + [{"op": "resize", "pct": 400}] * 4,
                    [{"op": "grayscale"}] * (pe.MAX_OPS + 1)):
            with self.assertRaises(pe.BadOps, msg=repr(bad)[:60]):
                pe.apply_ops(sample((300, 300)), bad)

    def test_encode_formats(self):
        for fmt, mime in (("jpg", "image/jpeg"), ("png", "image/png"), ("webp", "image/webp")):
            body, ctype = pe.encode(sample((20, 20), "RGBA", (1, 2, 3, 100)), fmt)
            self.assertEqual(ctype, mime)
            Image.open(io.BytesIO(body)).load()


class ServerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        src = Path(self.tmp.name) / "my photo (1).jpg"
        Image.radial_gradient("L").resize((2000, 1000)).convert("RGB").save(src, "JPEG")
        self.out = Path(self.tmp.name) / "out"
        self.ed = pe.Editor(src, self.out, 1800)
        box = [0]
        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), pe.make_handler(self.ed, box))
        box[0] = self.port = self.srv.server_address[1]
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.addCleanup(self.srv.server_close)
        self.addCleanup(self.srv.shutdown)

    def call(self, path, body=None, headers=None):
        req = urllib.request.Request(f"http://127.0.0.1:{self.port}{path}", method="POST" if body is not None else "GET",
                                     data=None if body is None else json.dumps(body).encode(), headers=headers or {})
        try:
            with urllib.request.urlopen(req, timeout=10) as r:
                return r.status, r.headers, r.read()
        except urllib.error.HTTPError as e:
            return e.code, e.headers, e.read()

    def test_page_and_info(self):
        code, h, body = self.call("/")
        self.assertEqual(code, 200)
        self.assertIn("text/html", h["Content-Type"])
        self.assertEqual(h["X-Content-Type-Options"], "nosniff")
        self.assertEqual(json.loads(self.call("/info")[2])["width"], 2000)

    def test_preview_is_downscaled_and_export_is_full_size(self):
        _, h, body = self.call("/render", {"ops": []})
        self.assertEqual(max(Image.open(io.BytesIO(body)).size), pe.PREVIEW_SIDE)
        _, h, body = self.call("/export", {"ops": [{"op": "crop", "x": 0, "y": 0, "w": 50, "h": 100}], "format": "png"})
        self.assertEqual(Image.open(io.BytesIO(body)).size, (1000, 1000))
        self.assertEqual(h["Content-Type"], "image/png")

    def test_bad_ops_give_400_with_message(self):
        code, _, body = self.call("/render", {"ops": [{"op": "rm -rf"}]})
        self.assertEqual(code, 400)
        self.assertIn("inconnue", json.loads(body)["error"])
        self.assertEqual(self.call("/render", {"ops": 5})[0], 400)

    def test_garbage_body_is_400_not_500(self):
        req = urllib.request.Request(f"http://127.0.0.1:{self.port}/render", data=b"{not json", method="POST")
        with self.assertRaises(urllib.error.HTTPError) as cm:
            urllib.request.urlopen(req)
        self.assertEqual(cm.exception.code, 400)

    def test_oversized_request_refused(self):
        self.assertEqual(self.call("/render", {"ops": [], "pad": "x" * 200_000})[0], 413)

    def test_save_writes_only_inside_out_dir_with_safe_name(self):
        code, _, body = self.call("/save", {"ops": [{"op": "grayscale"}], "format": "webp", "quality": 70,
                                            "name": "../../evil", "path": "/tmp/x"})
        self.assertEqual(code, 200)
        saved = Path(json.loads(body)["file"])
        self.assertEqual(saved.parent.resolve(), self.out.resolve())
        self.assertTrue(saved.name.startswith("my_photo_1_edit_") and saved.suffix == ".webp")
        self.assertEqual(Image.open(saved).size, (2000, 1000))
        again = Path(json.loads(self.call("/save", {"ops": [], "format": "webp"})[2])["file"])
        self.assertNotEqual(again, saved)
        self.assertTrue(saved.exists() and again.exists())

    def test_foreign_host_and_origin_refused(self):
        self.assertEqual(self.call("/info", headers={"Host": "evil.example"})[0], 403)
        self.assertEqual(self.call("/render", {"ops": []}, {"Origin": "https://evil.example"})[0], 403)
        self.assertEqual(self.call("/render", {"ops": []}, {"Origin": f"http://localhost:{self.port}"})[0], 200)

    def test_unknown_routes_and_quit(self):
        self.assertEqual(self.call("/etc/passwd")[0], 404)
        self.assertEqual(self.call("/nope", {})[0], 404)
        self.assertFalse(self.ed.quit.is_set())
        self.assertEqual(self.call("/quit", {})[0], 200)
        self.assertTrue(self.ed.quit.is_set())


class MainTests(unittest.TestCase):
    def test_missing_and_invalid_image(self):
        with tempfile.TemporaryDirectory() as t:
            bad = Path(t) / "x.jpg"
            bad.write_text("pas une image")
            self.assertEqual(pe.main([str(Path(t) / "absent.jpg"), "--no-browser"]), 2)
            self.assertEqual(pe.main([str(bad), "--no-browser"]), 2)

    def test_idle_timeout_stops_the_server(self):
        with tempfile.TemporaryDirectory() as t:
            src = Path(t) / "a.png"
            sample((10, 10)).save(src)
            started = time.monotonic()
            self.assertEqual(pe.main([str(src), "--no-browser", "--idle", "0.01"]), 0)
            self.assertLess(time.monotonic() - started, 10)


class WorkflowTests(unittest.TestCase):
    def test_workflow_ends_at_once_and_the_editor_keeps_running_until_quit(self):
        with tempfile.TemporaryDirectory() as t:
            src = Path(t) / "photo.png"
            sample((50, 30)).save(src)
            engine = WorkflowEngine(str(ROOT / "workflows" / "image-editor.yaml"),
                                    inputs={"image": str(src), "out_dir": str(Path(t) / "out"), "idle_minutes": "1"})
            started = time.time()
            engine.run()                                   # rend la main : le portail reste libre pour d'autres lancements
            self.assertLess(time.time() - started, 30)
            self.assertEqual(engine.ctx["editeur"]["status"], "ok")
            self.assertIn("http://127.0.0.1:", engine.ctx["fin"]["output"] if "fin" in engine.ctx else engine.ctx["editeur"]["output"])
            base = Path(os.getcwd()) / "tmp" / "image-editor"
            files = [f for f in base.glob("*/url.txt") if f.stat().st_mtime >= started]
            self.assertEqual(len(files), 1, "adresse de l'éditeur absente")
            url = files[0].read_text().strip()
            try:
                self.assertEqual(json.loads(urllib.request.urlopen(url + "info", timeout=10).read())["width"], 50)   # toujours vivant
                urllib.request.urlopen(urllib.request.Request(url + "save", data=json.dumps(
                    {"ops": [{"op": "sepia"}], "format": "jpg"}).encode(), method="POST"), timeout=10).read()
            finally:
                urllib.request.urlopen(urllib.request.Request(url + "quit", data=b"{}", method="POST"), timeout=10).read()
            self.assertEqual(len(list((Path(t) / "out").glob("photo_edit_*.jpg"))), 1)
            for _ in range(50):                            # « Quitter » arrête vraiment le processus
                try:
                    urllib.request.urlopen(url + "info", timeout=1)
                except OSError:
                    break
                time.sleep(0.2)
            else:
                self.fail("l'éditeur tourne encore après « Quitter »")

    def test_detach_reports_an_unreadable_image_instead_of_hanging(self):
        with tempfile.TemporaryDirectory() as t:
            bad = Path(t) / "x.png"
            bad.write_text("pas une image")
            started = time.time()
            self.assertEqual(pe.main([str(bad), "--no-browser", "--detach", "--ready-file", str(Path(t) / "u.txt")]), 2)
            self.assertLess(time.time() - started, 15)


if __name__ == "__main__":
    unittest.main()
