#!/usr/bin/env python3
"""
api.py — FlowPortal en serveur FastAPI (alternative à Eel : `python app.py`)
────────────────────────────────────────────────────────────────────────────
Requirements:
    pip install fastapi "uvicorn[standard]" pyyaml

Usage (depuis le dossier de FlowPortal) :
    python api.py                                  http://127.0.0.1:8000  (portail)
    FLOWPORTAL_TOKEN=secret python api.py --host 0.0.0.0 --port 8000

Ce que fait ce module
  - Réutilise telle quelle la logique de app.py (portail, moteur, assistant) : app.py est importé avec
    un remplaçant d'Eel (fp_eel.py), les fonctions `@eel.expose` deviennent des appels `POST /api/call/<nom>`.
  - Les événements du moteur arrivent par SSE : `GET /api/events` (reprise avec Last-Event-ID).
  - Sert ui/ en statique ; `/eel.js` est remplacé par ui/eel-shim.js (l'interface ne change pas).

Sécurité — un workflow peut lancer des commandes `shell` et `python` : ce serveur est une exécution de
code à distance pour qui l'atteint.
  - Par défaut il n'écoute que sur 127.0.0.1 et refuse les autres noms d'hôte (anti DNS rebinding).
  - Hors boucle locale, FLOWPORTAL_TOKEN est obligatoire (en-tête `Authorization: Bearer …`, ou cookie
    posé par `/login?token=…`). Mettez HTTPS devant (Caddy, nginx) : le micro l'exige aussi.
  - Un seul processus (`--workers 1`) : l'état d'un lancement (verrou, validations) est en mémoire.
"""

from __future__ import annotations

import argparse
import asyncio
import hmac
import ipaddress
import json
import os
import sys
from contextlib import asynccontextmanager
from pathlib import Path

# Modes « interpréteur » (nœud `python` de l'exe) et MCP : gérés par app.py à l'import.
# Sous uvicorn, sys.argv[1] est « api:app » : aucun ne se déclenche.

import fp_eel

sys.modules["eel"] = fp_eel                     # app.py fera `import eel` et obtiendra fp_eel

from fastapi import FastAPI, Request                                   # noqa: E402
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse, Response, StreamingResponse  # noqa: E402
from fastapi.staticfiles import StaticFiles                            # noqa: E402
from starlette.middleware.trustedhost import TrustedHostMiddleware     # noqa: E402

import app as fp_app                                                   # noqa: E402  (logique FlowPortal)
import public_access                                                   # noqa: E402  (accès anonyme restreint)
import public_images                                                   # noqa: E402  (images des visiteurs publics)
import image_editor_core                                               # noqa: E402  (éditeur d'images Pillow)

UI_DIR = fp_app.RES_DIR / "ui"
LOOPBACK_HOSTS = ["localhost", "127.0.0.1", "[::1]", "::1"]
HEARTBEAT_SECONDS = 15
_PAGES = {"": "portal.html", "classic": "index.html", "chat": "chat.html"}
FILE_ROOTS = ("output", "tmp")                 # seuls dossiers servis par /files (jamais mcp.json, le code, workflows/…)
SANDBOXED = {".html", ".htm", ".svg"}


def public_file(relative: str):
    """Fichier produit par un workflow (output/ ou tmp/, types usuels), ou None. Résout les liens et les « .. »."""
    try:
        target = (fp_app.APP_DIR / relative).resolve()
        parts = target.relative_to(fp_app.APP_DIR.resolve()).parts
    except (ValueError, OSError):
        return None
    if not parts or parts[0] not in FILE_ROOTS:
        return None
    if target.suffix.lower() not in fp_app._OPEN_EXT or not target.is_file():
        return None
    return target


def is_loopback(host: str) -> bool:
    if host in ("localhost", ""):
        return True
    try:
        return ipaddress.ip_address(host.strip("[]")).is_loopback
    except ValueError:
        return False


def _json(payload, status: int = 200) -> Response:
    return Response(json.dumps(payload, ensure_ascii=False, default=str), status_code=status,
                    media_type="application/json")


PUBLIC_PAGES = ("/", "/public.html", "/portal.css")   # accessibles sans jeton quand l'accès public est activé (la feuille de style du site, rien d'autre)


def create_app(token: str | None = None, allowed_hosts: list | None = None,
               manage_agent: bool = True, allow_open_files: bool = False,
               public: "public_access.PublicAccess | None" = None) -> FastAPI:
    """Fabrique l'application. `token` : jeton d'accès (None = pas d'authentification, boucle locale seulement).

    `public` : accès anonyme restreint (voir public_access.py) ; sans effet s'il n'y a pas de jeton."""
    if public is not None and not (token and public.enabled):
        public = None

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        worker = None
        if manage_agent:                         # comme le `__main__` de app.py : CSAgent démarre en arrière-plan
            import csagent_worker
            worker = csagent_worker.AgentWorker(fp_app.APP_DIR, fp_app.RES_DIR)
            fp_app.WORKER = worker
            worker.start_async()
            if worker.managed or worker.state in ("missing", "failed"):
                print(f"CSAgent : {worker.message}", flush=True)
        try:
            yield
        finally:
            if worker is not None:
                worker.stop()

    api = FastAPI(title="FlowPortal", docs_url="/api/docs", redoc_url=None, lifespan=lifespan)
    if allowed_hosts:
        api.add_middleware(TrustedHostMiddleware, allowed_hosts=allowed_hosts)

    def authorized(request: Request) -> bool:
        if not token:
            return True
        header = request.headers.get("authorization", "")
        supplied = header[7:] if header.lower().startswith("bearer ") else request.cookies.get("fp_token", "")
        return hmac.compare_digest(supplied.encode(), token.encode())

    def anonymous_ok(path: str) -> bool:
        """Chemins ouverts sans jeton : connexion, sonde de santé, et — si activée — la page publique."""
        if path in ("/login", "/api/health"):
            return True
        return public is not None and (path in PUBLIC_PAGES or path.startswith("/api/public/"))

    @api.middleware("http")
    async def require_token(request: Request, call_next):
        if not anonymous_ok(request.url.path) and not authorized(request):
            return JSONResponse({"error": "Authentification requise : ouvrez /login?token=…"}, status_code=401)
        return await call_next(request)

    @api.get("/login")
    def login_page(request: Request):
        supplied = request.query_params.get("token", "")
        if not token or not hmac.compare_digest(supplied.encode(), token.encode()):
            return JSONResponse({"error": "Jeton invalide."}, status_code=401)
        response = RedirectResponse("/", status_code=303)
        response.set_cookie("fp_token", token, httponly=True, samesite="strict",
                            secure=request.url.scheme == "https")
        return response

    @api.post("/api/call/{name}")
    async def call_function(name: str, request: Request):
        """Appelle une fonction exposée par app.py : corps `{"args": [...]}`, réponse `{"result": ...}`."""
        if "application/json" not in request.headers.get("content-type", ""):
            return _json({"error": "Content-Type application/json requis."}, 415)    # force le preflight CORS
        func = fp_eel.REGISTRY.get(name)
        if func is None or (name == "portal_open_file" and not allow_open_files):
            return _json({"error": f"Fonction inconnue ou désactivée : {name}"}, 404)
        try:
            body = await request.json()
            args = body.get("args", []) if isinstance(body, dict) else []
            if not isinstance(args, list):
                raise ValueError("args doit être une liste")
        except ValueError as exc:
            return _json({"error": f"Requête invalide : {exc}"}, 400)
        try:
            result = await asyncio.to_thread(func, *args)    # les fonctions peuvent bloquer (E/S, CSAgent)
        except TypeError as exc:
            return _json({"error": f"Arguments invalides pour {name} : {exc}"}, 400)
        except Exception as exc:                             # noqa: BLE001
            return _json({"error": f"{type(exc).__name__}: {exc}"}, 500)
        return _json({"result": result})

    @api.get("/api/events")
    async def events(request: Request):
        """Flux SSE des événements du moteur (et de l'assistant)."""
        try:
            last = int(request.headers.get("last-event-id", ""))
        except ValueError:
            last = None
        queue, backlog = fp_eel.HUB.subscribe(last)

        async def stream():
            try:
                yield "retry: 2000\n\n"
                for seq, data in backlog:
                    yield f"id: {seq}\ndata: {data}\n\n"
                while True:
                    try:
                        seq, data = await asyncio.wait_for(queue.get(), HEARTBEAT_SECONDS)
                        yield f"id: {seq}\ndata: {data}\n\n"
                    except asyncio.TimeoutError:
                        yield ": ping\n\n"                     # garde la connexion vivante derrière un proxy
            finally:
                fp_eel.HUB.unsubscribe(queue)

        return StreamingResponse(stream(), media_type="text/event-stream",
                                 headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})

    @api.get("/api/health")
    def health(request: Request):
        """Sonde d'hébergeur (Render, Docker…) : publique ; l'état d'occupation n'est donné qu'aux clients autorisés."""
        info = {"ok": True}
        if authorized(request):
            info["busy"] = fp_app._run_busy.is_set()
        return info

    @api.get("/files/{path:path}")
    def serve_file(path: str):
        """Sert un fichier produit (carte HTML, rapport…) : réservé aux clients autorisés.

        Une page HTML générée est servie en « bac à sable » (sans l'origine du portail) : même si une étape
        d'agent y glisse du script, il ne peut pas utiliser votre session pour appeler /api/call."""
        target = public_file(path)
        if target is None:
            return _json({"error": "Fichier introuvable."}, 404)
        headers = {"X-Content-Type-Options": "nosniff", "Cache-Control": "no-store"}
        if target.suffix.lower() in SANDBOXED:
            headers["Content-Security-Policy"] = "sandbox allow-scripts allow-popups allow-popups-to-escape-sandbox"
        return FileResponse(target, headers=headers)

    @api.get("/eel.js")
    def eel_js():
        return FileResponse(UI_DIR / "eel-shim.js", media_type="text/javascript")

    @api.get("/")
    def root(request: Request, page: str = ""):
        if public is not None and not authorized(request):
            return RedirectResponse("/public.html")
        return RedirectResponse("/" + _PAGES.get(page, "portal.html"))

    if public is not None:
        _add_public_routes(api, public)

    api.mount("/", StaticFiles(directory=str(UI_DIR)), name="ui")
    return api


def _add_public_routes(api: FastAPI, public) -> None:
    """Routes anonymes : liste, lancement, réponse, annulation et flux d'événements filtré."""

    def json_only(request: Request):
        if "application/json" not in request.headers.get("content-type", ""):
            return _json({"error": "Content-Type application/json requis."}, 415)
        return None

    async def body_of(request: Request) -> dict:
        try:
            body = await request.json()
        except ValueError:
            return {}
        return body if isinstance(body, dict) else {}

    def reply(result: dict) -> Response:
        status = result.pop("status", 200) if not result.get("ok") else 200
        return _json(result, status)

    @api.get("/api/public/workflows")
    def public_workflows():
        return _json({"workflows": public.list_workflows(), "per_hour": public.per_hour})

    @api.post("/api/public/run")
    async def public_run(request: Request):
        refused = json_only(request)
        if refused:
            return refused
        data = await body_of(request)
        ip = public_access.client_ip(request.headers, request.client.host if request.client else "")
        return reply(await asyncio.to_thread(public.start, ip, str(data.get("workflow", ""))))

    @api.post("/api/public/input")
    async def public_input(request: Request):
        refused = json_only(request)
        if refused:
            return refused
        data = await body_of(request)
        return reply(await asyncio.to_thread(public.answer, str(data.get("token", "")), data.get("text", "")))

    @api.post("/api/public/cancel")
    async def public_cancel(request: Request):
        refused = json_only(request)
        if refused:
            return refused
        data = await body_of(request)
        return reply(await asyncio.to_thread(public.cancel, str(data.get("token", ""))))

    @api.post("/api/public/upload")
    async def public_upload(request: Request, token: str = ""):
        """Image du visiteur (corps brut, application/octet-stream) pour un lancement qui l'attend (`upload: image`).

        Le fichier est validé et réduit (public_images), puis son identifiant devient la réponse du workflow."""
        images = public.images
        if images is None:
            return _json({"error": "Envoi d'images indisponible."}, 404)
        if request.headers.get("content-type", "").split(";")[0].strip().lower() != "application/octet-stream":
            return _json({"error": "Content-Type application/octet-stream requis."}, 415)
        if not public.claim_upload(token):
            return _json({"error": "Aucune image n'est attendue pour ce lancement."}, 409)
        too_big = {"error": f"Image trop lourde (maximum {images.max_bytes / 1_000_000:.0f} Mo)."}
        try:
            declared = int(request.headers.get("content-length") or 0)
        except ValueError:
            declared = 0
        if declared > images.max_bytes:
            public.reopen_upload(token)
            return _json(too_big, 413)
        try:
            chunks, size = [], 0
            async for chunk in request.stream():
                size += len(chunk)
                if size > images.max_bytes:
                    public.reopen_upload(token)
                    return _json(too_big, 413)
                chunks.append(chunk)
            info = await asyncio.to_thread(images.store_upload, b"".join(chunks))
        except public_images.ImageRefused as exc:
            public.reopen_upload(token)
            return _json({"error": str(exc)}, exc.status)
        except Exception:                           # noqa: BLE001 — jamais de détail interne vers le public
            public.reopen_upload(token)
            return _json({"error": "Envoi impossible."}, 500)
        answered = await asyncio.to_thread(public.answer, token, info["id"])
        if not answered.get("ok"):
            return reply(answered)
        return _json({"ok": True, "width": info["width"], "height": info["height"]})

    @api.get("/api/public/result/{name}")
    def public_result(name: str):
        """Image retouchée rendue au visiteur : seulement dans le dossier des résultats, nom aléatoire exigé."""
        if public.images is not None:
            public.images.sweep()
        target = public.images.result_file(name) if public.images is not None else None
        if target is None:
            return _json({"error": "Résultat introuvable ou expiré."}, 404)
        return FileResponse(target, media_type=public_images.MIME[target.suffix.lower()],
                            headers={"X-Content-Type-Options": "nosniff", "Cache-Control": "private, max-age=300",
                                     "Content-Disposition": "inline"})

    # ── pages HTML publiques : un workflow public écrit tmp/public/pages/<id>.html (id aléatoire de 22 caractères)
    #    et donne au visiteur le lien https /api/public/page/<id>. Page servie dans un bac à sable sans script externe.
    @api.get("/api/public/page/{page_id}")
    def public_page(page_id: str):
        if public.images is not None:
            public.images.sweep()
        target = public.images.page_file(page_id) if public.images is not None else None
        if target is None:
            return Response("Page introuvable ou expirée.", status_code=404, media_type="text/plain; charset=utf-8",
                            headers={"X-Content-Type-Options": "nosniff", "Cache-Control": "no-store"})
        csp = ("sandbox allow-scripts allow-popups allow-popups-to-escape-sandbox; default-src 'none'; "
               "script-src 'unsafe-inline'; style-src 'unsafe-inline'; img-src data:; base-uri 'none'; "
               "form-action 'none'; frame-ancestors 'none'")
        extra = {}
        try:
            with open(target, "rb") as f:
                head = f.read(2048)
        except OSError:
            head = b""
        if b"<!-- flowportal:camera -->" in head:  # la caméra est refusée dans un bac à sable (origine opaque) : cette page n'en a pas
            connect = " connect-src https://world.openfoodfacts.org;" if b"<!-- flowportal:openfoodfacts -->" in head else ""
            csp = ("default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; img-src data:; "
                   "media-src blob:;" + connect + " base-uri 'none'; form-action 'none'; frame-ancestors 'none'")
            extra = {"Permissions-Policy": "camera=(self)"}
        return FileResponse(target, media_type="text/html; charset=utf-8",
                            headers={"X-Content-Type-Options": "nosniff", "Cache-Control": "no-store",
                                     "Referrer-Policy": "no-referrer", "Content-Security-Policy": csp, **extra})

    # ── éditeur d'images public : la session est l'identifiant aléatoire de l'URL (créée par un workflow) ──
    editor_headers = {"X-Content-Type-Options": "nosniff", "Cache-Control": "no-store"}

    def editor_path(session_id: str):
        return public.images.editor_file(session_id) if public.images is not None else None

    @api.get("/api/public/editor/{session_id}")
    def public_editor_slash(session_id: str):
        return RedirectResponse(f"/api/public/editor/{session_id}/", status_code=307)

    @api.get("/api/public/editor/{session_id}/")
    def public_editor_page(session_id: str):
        if editor_path(session_id) is None:
            return Response("Session d'édition introuvable ou expirée.", status_code=404, media_type="text/plain; charset=utf-8",
                            headers=editor_headers)
        csp = ("default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; "
               "img-src blob: data:; connect-src 'self'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'")
        return Response(image_editor_core.PAGE, media_type="text/html; charset=utf-8",
                        headers={**editor_headers, "Content-Security-Policy": csp, "Referrer-Policy": "no-referrer"})

    @api.get("/api/public/editor/{session_id}/info")
    async def public_editor_info(session_id: str):
        path = editor_path(session_id)
        if path is None:
            return _json({"error": "Session d'édition introuvable ou expirée."}, 404)
        return JSONResponse(await asyncio.to_thread(public.images.editor_info, path), headers=editor_headers)

    async def editor_work(request: Request, session_id: str, export: bool):
        path = editor_path(session_id)
        if path is None:
            return _json({"error": "Session d'édition introuvable ou expirée."}, 404)
        try:
            declared = int(request.headers.get("content-length") or 0)
        except ValueError:
            declared = 0
        if declared > 100_000:
            return _json({"error": "Requête trop grande."}, 413)
        raw = await request.body()
        if len(raw) > 100_000:
            return _json({"error": "Requête trop grande."}, 413)
        try:
            data = json.loads(raw or b"{}")
            ops = data.get("ops", [])
            fmt = data.get("format") if export and data.get("format") in ("jpg", "png", "webp") else "jpg"
            quality = int(data.get("quality", 88 if export else 85))
            body, mime, width, height = await asyncio.to_thread(public.images.editor_render, path, ops, fmt=fmt, quality=quality)
        except image_editor_core.BadOps as exc:
            return _json({"error": str(exc)}, 400)
        except public_images.ImageRefused as exc:
            return _json({"error": str(exc)}, exc.status)
        except (ValueError, TypeError, AttributeError):
            return _json({"error": "Requête invalide."}, 400)
        except Exception:                           # noqa: BLE001 — jamais de détail interne vers le public
            return _json({"error": "Retouche impossible."}, 500)
        return Response(body, media_type=mime, headers={**editor_headers, "X-Size": f"{width}x{height}"})

    @api.post("/api/public/editor/{session_id}/render")
    async def public_editor_render(request: Request, session_id: str):
        return await editor_work(request, session_id, export=False)

    @api.post("/api/public/editor/{session_id}/export")
    async def public_editor_export(request: Request, session_id: str):
        return await editor_work(request, session_id, export=True)

    @api.get("/api/public/events")
    async def public_events(request: Request, token: str = ""):
        """Événements filtrés du seul lancement dont on connaît le jeton (rejoués à la reconnexion)."""
        try:
            last = int(request.headers.get("last-event-id", ""))
        except ValueError:
            last = 0
        queue, backlog = public.hub.subscribe(last)

        def mine(data: str):
            try:
                event = json.loads(data)
            except ValueError:
                return None
            if not token or event.get("token") != token:
                return None
            event.pop("token", None)
            return json.dumps(event, ensure_ascii=False)

        async def stream():
            public.watch(token)
            try:
                yield "retry: 2000\n\n"
                for seq, data in backlog:
                    shown = mine(data)
                    if shown:
                        yield f"id: {seq}\ndata: {shown}\n\n"
                while True:
                    try:
                        seq, data = await asyncio.wait_for(queue.get(), HEARTBEAT_SECONDS)
                    except asyncio.TimeoutError:
                        yield ": ping\n\n"
                        continue
                    shown = mine(data)
                    if shown:
                        yield f"id: {seq}\ndata: {shown}\n\n"
            finally:
                public.hub.unsubscribe(queue)
                public.unwatch(token)

        return StreamingResponse(stream(), media_type="text/event-stream",
                                 headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


def _env_public() -> "public_access.PublicAccess | None":
    """Accès public d'après l'environnement : FLOWPORTAL_PUBLIC_WORKFLOWS=carte-lieu.yaml,… (vide = désactivé)."""
    names = [n for n in os.environ.get("FLOWPORTAL_PUBLIC_WORKFLOWS", "").split(",") if n.strip()]
    if not names:
        return None
    images = public_images.PublicImages(
        fp_app.APP_DIR / "tmp" / "public",
        max_bytes=int(os.environ.get("FLOWPORTAL_PUBLIC_IMAGE_MAX_BYTES") or 5_000_000),
        max_side=int(os.environ.get("FLOWPORTAL_PUBLIC_IMAGE_MAX_SIDE") or 1280),
        ttl=int(os.environ.get("FLOWPORTAL_PUBLIC_IMAGE_TTL") or 900),
        editor_ttl=int(os.environ.get("FLOWPORTAL_PUBLIC_EDITOR_TTL") or 1800),
        editor_max_pixels=int(os.environ.get("FLOWPORTAL_PUBLIC_EDITOR_MAX_PIXELS") or 12_000_000))
    public = public_access.PublicAccess(
        fp_app, fp_eel.EventHub(), names,
        per_hour=int(os.environ.get("FLOWPORTAL_PUBLIC_PER_HOUR") or 10),
        run_seconds=int(os.environ.get("FLOWPORTAL_PUBLIC_RUN_SECONDS") or 120),
        abandon_seconds=float(os.environ.get("FLOWPORTAL_PUBLIC_ABANDON_SECONDS") or 15),
        images=images)
    fp_eel.HUB.add_listener(public.on_engine_event)
    return public


def _env_app() -> FastAPI:
    """Application construite d'après l'environnement : `uvicorn api:app`."""
    token = os.environ.get("FLOWPORTAL_TOKEN", "").strip() or None
    hosts = [h.strip() for h in os.environ.get("FLOWPORTAL_ALLOWED_HOSTS", "").split(",") if h.strip()]
    if not hosts and not token:
        hosts = LOOPBACK_HOSTS
    return create_app(token=token, allowed_hosts=hosts or None,
                      manage_agent=os.environ.get("CSFLOW_NO_AGENT") != "1",
                      allow_open_files=is_loopback(os.environ.get("FLOWPORTAL_HOST", "127.0.0.1")) and not token,
                      public=_env_public() if token else None)


app = _env_app()


def main(argv: list | None = None) -> int:
    parser = argparse.ArgumentParser(description="FlowPortal — serveur FastAPI")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=int(os.environ.get("CSFLOW_PORT") or 8000))
    options = parser.parse_args(argv)
    if not is_loopback(options.host) and not os.environ.get("FLOWPORTAL_TOKEN", "").strip():
        print("Refusé : hors de la boucle locale, définissez FLOWPORTAL_TOKEN "
              "(un workflow peut exécuter des commandes).", file=sys.stderr)
        return 2
    os.environ["FLOWPORTAL_HOST"] = options.host
    import uvicorn
    print(f"FlowPortal : http://{options.host}:{options.port}/", flush=True)
    uvicorn.run(_env_app(), host=options.host, port=options.port, workers=1, log_level="info")
    return 0


if __name__ == "__main__":
    sys.exit(main())
