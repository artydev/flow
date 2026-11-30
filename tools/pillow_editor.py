"""tools/pillow_editor.py — petit éditeur d'images dans le navigateur, propulsé par Pillow.

    python tools/pillow_editor.py <image> [--out DOSSIER] [--port N] [--no-browser] [--idle MIN] [--detach]

Le serveur écoute uniquement sur 127.0.0.1. L'image à ouvrir est donnée en ligne de commande : le navigateur
ne peut jamais désigner un autre fichier. Les retouches sont non destructives : le navigateur garde la liste
des opérations, le serveur les rejoue sur l'original (un aperçu réduit pendant l'édition, la pleine taille
pour l'export). « Enregistrer » écrit dans le dossier --out uniquement (nom assaini). Le serveur s'arrête
tout seul après --idle minutes sans requête, ou quand on clique sur « Quitter ».

Avec --detach, l'éditeur démarre en arrière-plan et la commande se termine aussitôt en affichant l'adresse :
c'est ce que fait le workflow image-editor.yaml, pour ne pas occuper l'unique lancement du portail.
"""
import argparse
import io
import json
import os
import re
import sys
import threading
import time
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))   # image_editor_core.py est à la racine

from PIL import Image, ImageOps  # noqa: E402

from image_editor_core import (MAX_OPS, PAGE, PREVIEW_SIDE, BadOps, apply_ops, encode)  # noqa: E402,F401


class Editor:
    def __init__(self, path: Path, out_dir: Path, idle_s: float):
        self.path, self.out_dir, self.idle_s = path, out_dir, idle_s
        img = Image.open(path)
        img.load()
        img = ImageOps.exif_transpose(img)
        self.original = img.convert("RGBA") if "A" in img.getbands() else img.convert("RGB")
        self.preview = self.original.copy()
        self.preview.thumbnail((PREVIEW_SIDE, PREVIEW_SIDE), Image.LANCZOS)
        self.last = time.monotonic()
        self.quit = threading.Event()

    def render(self, ops, full: bool) -> Image.Image:
        return apply_ops((self.original if full else self.preview).copy(), ops)


def make_handler(ed: Editor, port_box: list):
    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def _send(self, code, body: bytes, ctype="application/json", extra=None):
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            for k, v in (extra or {}).items():
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(body)

        def _err(self, code, msg):
            self._send(code, json.dumps({"error": msg}).encode())

        def _guard(self) -> bool:
            """Refuse les Host inattendus (DNS rebinding) et les POST venus d'un autre site."""
            host = (self.headers.get("Host") or "").split(":")[0]
            if host not in ("127.0.0.1", "localhost"):
                self._err(403, "hôte refusé")
                return False
            origin = self.headers.get("Origin")
            if origin and origin not in (f"http://127.0.0.1:{port_box[0]}", f"http://localhost:{port_box[0]}"):
                self._err(403, "origine refusée")
                return False
            ed.last = time.monotonic()
            return True

        def do_GET(self):
            if not self._guard():
                return
            if self.path in ("/", "/index.html"):
                self._send(200, PAGE.encode(), "text/html; charset=utf-8")
            elif self.path == "/info":
                w, h = ed.original.size
                self._send(200, json.dumps({"name": ed.path.name, "width": w, "height": h}).encode())
            else:
                self._err(404, "introuvable")

        def do_POST(self):
            if not self._guard():
                return
            try:
                n = int(self.headers.get("Content-Length") or 0)
                if n > 100_000:
                    return self._err(413, "requête trop grande")
                data = json.loads(self.rfile.read(n) or b"{}")
                ops = data.get("ops", [])
                if self.path == "/quit":
                    self._send(200, b"{}")
                    ed.quit.set()
                    return
                if self.path == "/render":
                    img = ed.render(ops, full=False)
                    body, ctype = encode(img, "png" if "A" in img.getbands() else "jpg", 85)
                    return self._send(200, body, ctype, {"X-Size": f"{img.width}×{img.height}"})
                if self.path in ("/export", "/save"):
                    fmt = data.get("format") if data.get("format") in ("jpg", "png", "webp") else "jpg"
                    q = int(min(100, max(40, data.get("quality", 88))))
                    img = ed.render(ops, full=True)
                    body, ctype = encode(img, fmt, q)
                    if self.path == "/export":
                        return self._send(200, body, ctype, {"X-Size": f"{img.width}×{img.height}"})
                    ed.out_dir.mkdir(parents=True, exist_ok=True)
                    stem = re.sub(r"[^A-Za-z0-9_-]+", "_", ed.path.stem).strip("_")[:40] or "image"
                    target = ed.out_dir / f"{stem}_edit_{time.strftime('%H%M%S')}.{fmt}"
                    n = 1
                    while target.exists():                         # ne jamais écraser un enregistrement précédent
                        n += 1
                        target = ed.out_dir / f"{stem}_edit_{time.strftime('%H%M%S')}_{n}.{fmt}"
                    target.write_bytes(body)
                    return self._send(200, json.dumps({"file": str(target)}).encode())
                self._err(404, "introuvable")
            except BadOps as exc:
                self._err(400, str(exc))
            except (ValueError, TypeError, AttributeError):
                self._err(400, "requête invalide")
            except MemoryError:
                self._err(500, "mémoire insuffisante")
    return H


def detach(argv: list, ready_file: str | None) -> int:
    """Relance l'éditeur en arrière-plan (sans --detach), attend qu'il soit prêt, affiche l'adresse et rend la main."""
    import subprocess
    import tempfile

    ready = Path(ready_file) if ready_file else Path(tempfile.mkdtemp(prefix="pillow_editor_")) / "url.txt"
    ready.parent.mkdir(parents=True, exist_ok=True)
    ready.unlink(missing_ok=True)
    log = ready.with_name(ready.name + ".log")
    args = [a for a in argv if a != "--detach"]
    if not ready_file:
        args += ["--ready-file", str(ready)]
    frozen = bool(getattr(sys, "frozen", False)) or "__compiled__" in globals()
    cmd = [sys.executable] + (["--csflow-python"] if frozen else []) + [os.path.abspath(__file__)] + args
    extra = {}
    if sys.platform == "win32":
        extra["creationflags"] = (getattr(subprocess, "DETACHED_PROCESS", 8) | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 512)
                                  | getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000))
    else:
        extra["start_new_session"] = True
    with open(log, "wb") as sink:        # ni tube ni console hérités : le nœud du workflow ne doit pas attendre ce processus
        child = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=sink, stderr=sink, close_fds=True, **extra)
    deadline = time.monotonic() + 20
    while time.monotonic() < deadline:
        if ready.is_file() and ready.read_text(encoding="utf-8").strip():
            print(f"Éditeur ouvert sur {ready.read_text(encoding='utf-8').strip()}  "
                  "(« Quitter l'éditeur » dans la page l'arrête ; arrêt automatique après inactivité)", flush=True)
            return 0
        if child.poll() is not None:
            break
        time.sleep(0.1)
    try:
        detail = log.read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        detail = ""
    print(detail or "L'éditeur n'a pas démarré.", file=sys.stderr)
    if child.poll() is None:
        child.kill()
    return child.returncode if child.returncode else 2


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Éditeur d'images (Pillow) dans le navigateur")
    ap.add_argument("image")
    ap.add_argument("--out", default="output")
    ap.add_argument("--port", type=int, default=0, help="0 = port libre choisi par le système")
    ap.add_argument("--no-browser", action="store_true")
    ap.add_argument("--idle", type=float, default=30, help="minutes sans requête avant arrêt (défaut 30)")
    ap.add_argument("--ready-file", help="fichier où écrire l'adresse une fois prêt")
    ap.add_argument("--detach", action="store_true", help="démarre en arrière-plan et rend la main dès que l'éditeur est prêt")
    raw = list(sys.argv[1:] if argv is None else argv)
    a = ap.parse_args(raw)
    if a.detach:
        return detach(raw, a.ready_file)
    path = Path(a.image.strip().strip('"')).expanduser()
    if not path.is_file():
        print(f"Image introuvable : {path}", file=sys.stderr)
        return 2
    try:
        ed = Editor(path, Path(a.out), a.idle * 60)
    except Exception as exc:
        print(f"Impossible d'ouvrir l'image ({type(exc).__name__}) : {exc}", file=sys.stderr)
        return 2
    box = [0]
    srv = ThreadingHTTPServer(("127.0.0.1", a.port), make_handler(ed, box))
    box[0] = srv.server_address[1]
    url = f"http://127.0.0.1:{box[0]}/"
    if a.ready_file:
        Path(a.ready_file).parent.mkdir(parents=True, exist_ok=True)
        Path(a.ready_file).write_text(url, encoding="utf-8")
    print(f"Éditeur ouvert sur {url}  (Quitter dans la page, ou Ctrl+C)", flush=True)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    if not a.no_browser:
        try:
            webbrowser.open(url)
        except Exception:
            pass
    try:
        while not ed.quit.is_set():
            if time.monotonic() - ed.last > ed.idle_s:
                print("Arrêt : inactivité.", flush=True)
                break
            time.sleep(0.5)
    except KeyboardInterrupt:
        pass
    srv.shutdown()
    print("Éditeur fermé.", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
