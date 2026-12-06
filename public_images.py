"""public_images.py — images téléversées par les visiteurs publics, et résultats à leur rendre.

Un visiteur n'envoie jamais un chemin : il téléverse un fichier et reçoit un identifiant aléatoire (22 caractères) ;
le workflow ne retrouve le fichier que par cet identifiant, dans un dossier fixe. Chaque image est ouverte avec
Pillow, redimensionnée (plus grand côté borné), orientée d'après l'EXIF puis ré-encodée : un fichier qui n'est pas
une vraie image est refusé, et ce qui est stocké ne contient plus ni métadonnées ni charge utile cachée.
Les fichiers (envois, résultats, dossiers de lancements échoués) sont supprimés après `ttl` secondes.

    <base>/uploads/<id>.jpg | .png      images téléversées (déjà réduites)
    <base>/results/<nom>.jpg|png|webp   images retouchées, servies par GET /api/public/result/<nom>
"""

from __future__ import annotations

import io
import re
import os
import secrets
import shutil
import threading
import time
from pathlib import Path

ID_RE = re.compile(r"^[A-Za-z0-9_-]{22}$")                    # secrets.token_urlsafe(16)
RESULT_RE = re.compile(r"^[A-Za-z0-9_-]{22}\.(jpg|png|webp)$")
MIME = {".jpg": "image/jpeg", ".png": "image/png", ".webp": "image/webp"}
ACCEPTED_FORMATS = ("JPEG", "PNG", "WEBP", "GIF")


class ImageRefused(Exception):
    """Image refusée : le message est écrit pour le visiteur (jamais de chemin ni de détail interne)."""

    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.status = status


class PublicImages:
    def __init__(self, base, max_bytes: int = 5_000_000, max_side: int = 1280,
                 max_source_pixels: int = 40_000_000, ttl: int = 900, editor_ttl: int = 1800,
                 editor_max_pixels: int = 12_000_000, clock=time.time):
        self.base = Path(base)
        self.uploads = self.base / "uploads"
        self.results = self.base / "results"
        self.editor = self.base / "editor"
        self.pages = self.base / "pages"
        self.editor_ttl = max(60, int(editor_ttl))
        self.editor_max_pixels = max(1_000_000, int(editor_max_pixels))
        self._slots = threading.BoundedSemaphore(2)      # au plus 2 retouches en même temps
        self.max_bytes = max(1, int(max_bytes))
        self.max_side = max(16, int(max_side))
        self.max_source_pixels = max(1, int(max_source_pixels))
        self.ttl = max(30, int(ttl))
        self._clock = clock
        self.uploads.mkdir(parents=True, exist_ok=True)
        self.results.mkdir(parents=True, exist_ok=True)
        self.editor.mkdir(parents=True, exist_ok=True)
        self.pages.mkdir(parents=True, exist_ok=True)

    # ── envoi ────────────────────────────────────────────────────────────────
    def store_upload(self, data: bytes) -> dict:
        """Valide, réduit et ré-encode l'image ; renvoie {"id", "width", "height", "bytes"} ou lève ImageRefused."""
        from PIL import Image, ImageOps            # Pillow : seulement quand l'accès public reçoit des images

        if not data:
            raise ImageRefused("Fichier vide.")
        if len(data) > self.max_bytes:
            raise ImageRefused(f"Image trop lourde (maximum {self.max_bytes / 1_000_000:.0f} Mo).", 413)
        try:
            img = Image.open(io.BytesIO(data))
            fmt = img.format
            width, height = img.size
        except Exception:                          # noqa: BLE001 — Pillow lève des types variés sur un fichier corrompu
            raise ImageRefused("Fichier non reconnu : envoyez une image JPEG, PNG, WebP ou GIF.") from None
        if fmt not in ACCEPTED_FORMATS:
            raise ImageRefused("Format non accepté : envoyez une image JPEG, PNG, WebP ou GIF.")
        if width * height > self.max_source_pixels:
            raise ImageRefused("Image trop grande : réduisez-la avant de l'envoyer.", 413)

        try:
            img.load()                             # GIF animé : première image
            img = ImageOps.exif_transpose(img)     # le moteur d'édition ne lit pas l'orientation EXIF
            alpha = img.mode in ("RGBA", "LA") or (img.mode == "P" and "transparency" in img.info)
            img = img.convert("RGBA" if alpha else "RGB")
            img.thumbnail((self.max_side, self.max_side), Image.LANCZOS)
            out = io.BytesIO()
            if alpha:
                img.save(out, "PNG")
                ext = ".png"
            else:
                img.save(out, "JPEG", quality=90)
                ext = ".jpg"
        except ImageRefused:
            raise
        except Exception:                          # noqa: BLE001
            raise ImageRefused("Image illisible ou corrompue.") from None

        self.sweep()
        ident = secrets.token_urlsafe(16)
        (self.uploads / (ident + ext)).write_bytes(out.getvalue())
        return {"id": ident, "width": img.width, "height": img.height, "bytes": len(out.getvalue())}

    def upload_file(self, upload_id: str):
        """Chemin d'une image téléversée d'après son identifiant, ou None (identifiant invalide ou fichier expiré)."""
        if not isinstance(upload_id, str) or not ID_RE.match(upload_id):
            return None
        for ext in (".jpg", ".png"):
            candidate = self.uploads / (upload_id + ext)
            if candidate.is_file():
                return candidate
        return None

    # ── résultat ─────────────────────────────────────────────────────────────
    def result_file(self, name: str):
        """Chemin d'un résultat d'après son nom (22 caractères + extension), ou None."""
        if not isinstance(name, str) or not RESULT_RE.match(name):
            return None
        candidate = self.results / name
        return candidate if candidate.is_file() else None

    # ── pages HTML générées par un workflow public ──────────────────────────
    def page_file(self, page_id: str):
        """Page HTML d'après son identifiant (22 caractères aléatoires), ou None.

        Le workflow écrit `<base>/pages/<id>.html` ; la page est servie sans jeton mais dans un bac à sable
        (voir api.py) et supprimée après `ttl` secondes."""
        if not isinstance(page_id, str) or not ID_RE.match(page_id):
            return None
        candidate = self.pages / (page_id + ".html")
        return candidate if candidate.is_file() else None

    # ── ménage ───────────────────────────────────────────────────────────────
    def sweep(self) -> int:
        """Supprime les fichiers (envois, résultats) et les dossiers de lancement plus vieux que `ttl`.

        Un dossier `<base>/<run_id>/` est normalement effacé par le workflow ; il reste si le lancement a échoué
        (il peut alors contenir l'image en base64). Renvoie le nombre d'éléments supprimés."""
        removed = 0
        now = self._clock()
        try:
            run_dirs = [p for p in self.base.iterdir()
                        if p.is_dir() and p not in (self.uploads, self.results, self.editor, self.pages)]
        except OSError:
            run_dirs = []
        for path in run_dirs:
            try:
                if now - path.stat().st_mtime > self.ttl:
                    shutil.rmtree(path, ignore_errors=True)
                    removed += 1
            except OSError:
                pass
        for folder, ttl in ((self.uploads, self.ttl), (self.results, self.ttl), (self.editor, self.editor_ttl),
                            (self.pages, self.ttl)):
            try:
                entries = list(folder.iterdir())
            except OSError:
                continue
            for path in entries:
                try:
                    if path.is_file() and now - path.stat().st_mtime > ttl:
                        path.unlink()
                        removed += 1
                except OSError:
                    pass
        return removed


    # ── éditeur public ───────────────────────────────────────────────────────
    def editor_file(self, session_id: str):
        """Image d'une session d'éditeur d'après son identifiant (22 caractères aléatoires), ou None.

        Chaque accès prolonge la session de `editor_ttl` secondes."""
        if not isinstance(session_id, str) or not ID_RE.match(session_id):
            return None
        self.sweep()
        for ext in (".jpg", ".png"):
            candidate = self.editor / (session_id + ext)
            if candidate.is_file():
                try:
                    os.utime(candidate, None)
                except OSError:
                    pass
                return candidate
        return None

    def editor_info(self, path) -> dict:
        from PIL import Image
        with Image.open(path) as img:
            return {"name": "votre image", "width": img.width, "height": img.height, "public": True}

    def editor_render(self, path, ops, *, fmt: str = "jpg", quality: int = 85):
        """Rejoue `ops` sur l'image de la session ; renvoie (octets, type MIME, largeur, hauteur).

        Lève image_editor_core.BadOps (opération refusée) ou ImageRefused (serveur occupé)."""
        from PIL import Image
        import image_editor_core as core

        if not self._slots.acquire(blocking=False):
            raise ImageRefused("Serveur occupé, réessayez dans un instant.", 503)
        try:
            with Image.open(path) as src:
                src.load()
                work = src.copy()
            out = core.apply_ops(work, ops, max_pixels=self.editor_max_pixels)
            if out.width * out.height > self.editor_max_pixels:
                raise core.BadOps("image résultante trop grande")
            if "A" in out.getbands() and fmt == "jpg":
                fmt = "png"
            body, mime = core.encode(out, fmt if fmt in ("jpg", "png", "webp") else "jpg", int(min(100, max(40, quality))))
            return body, mime, out.width, out.height
        finally:
            self._slots.release()
