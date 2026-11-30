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


def create_app(token: str | None = None, allowed_hosts: list | None = None,
               manage_agent: bool = True, allow_open_files: bool = False) -> FastAPI:
    """Fabrique l'application. `token` : jeton d'accès (None = pas d'authentification, boucle locale seulement)."""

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

    @api.middleware("http")
    async def require_token(request: Request, call_next):
        if request.url.path not in ("/login", "/api/health") and not authorized(request):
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
    def root(page: str = ""):
        return RedirectResponse("/" + _PAGES.get(page, "portal.html"))

    api.mount("/", StaticFiles(directory=str(UI_DIR)), name="ui")
    return api


def _env_app() -> FastAPI:
    """Application construite d'après l'environnement : `uvicorn api:app`."""
    token = os.environ.get("FLOWPORTAL_TOKEN", "").strip() or None
    hosts = [h.strip() for h in os.environ.get("FLOWPORTAL_ALLOWED_HOSTS", "").split(",") if h.strip()]
    if not hosts and not token:
        hosts = LOOPBACK_HOSTS
    return create_app(token=token, allowed_hosts=hosts or None,
                      manage_agent=os.environ.get("CSFLOW_NO_AGENT") != "1",
                      allow_open_files=is_loopback(os.environ.get("FLOWPORTAL_HOST", "127.0.0.1")) and not token)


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
