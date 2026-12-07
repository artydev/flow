"""public_access.py — accès anonyme restreint : lancer certains workflows, rien d'autre.

Sur un portail hébergé, les visiteurs sans jeton peuvent seulement :
  - voir la liste des workflows déclarés publics (FLOWPORTAL_PUBLIC_WORKFLOWS) ;
  - en lancer un, répondre à sa question (étape user_input) et recevoir le lien à ouvrir ou un court résultat.

Ils n'ont accès ni à l'éditeur, ni à l'historique, ni aux fichiers, ni aux événements du moteur : ils ne
reçoivent qu'une version filtrée de leur propre lancement (publiée sur un second EventHub, avec un jeton
secret propre à chaque lancement). Garde-fous : un seul lancement à la fois, limite par adresse IP et par
heure, durée maximale d'un lancement, lancement abandonné (onglet fermé) libéré après un court délai,
workflows exigeant une validation humaine arrêtés.
"""

from __future__ import annotations

import json
import re
import secrets
import threading
import time
from collections import defaultdict, deque

OPEN_MARKER = re.compile(r"^FLOWPORTAL_OPEN=(https://\S+)\s*$", re.M)
# Résultat à afficher : une ligne JSON {"title":…, "rows":[[libellé, valeur],…], "note":…, "link":{"label":…, "url":https}}.
RESULT_MARKER = re.compile(r"^FLOWPORTAL_RESULT=(\{.*\})\s*$", re.M)
MAX_ANSWER = 200
WINDOW_SECONDS = 3600
MAX_ROWS = 30


def _text(value, limit: int) -> str:
    return " ".join(str(value if value is not None else "").split())[:limit]


def clean_result(raw: str):
    """Résultat d'un workflow → forme sûre et bornée pour le public (texte seul, lien https seul), ou None."""
    try:
        data = json.loads(raw)
    except ValueError:
        return None
    if not isinstance(data, dict):
        return None
    rows = []
    for row in (data.get("rows") if isinstance(data.get("rows"), list) else [])[:MAX_ROWS]:
        if isinstance(row, (list, tuple)) and len(row) == 2:
            rows.append([_text(row[0], 80), _text(row[1], 300)])
    out = {"title": _text(data.get("title"), 160), "rows": rows, "note": _text(data.get("note"), 300)}
    link = data.get("link")
    if isinstance(link, dict) and re.match(r"^https://\S{1,500}$", str(link.get("url") or "")):
        out["link"] = {"label": _text(link.get("label") or "Ouvrir", 60), "url": str(link["url"])}
    return out if (out["title"] or rows or out["note"] or "link" in out) else None


class PublicAccess:
    """Politique d'accès anonyme. `app_module` est app.py (ou un double de test)."""

    def __init__(self, app_module, public_hub, workflows, per_hour: int = 10, run_seconds: int = 120,
                 clock=time.time, abandon_seconds: float = 15, images=None):
        self.app = app_module
        self.images = images                        # public_images.PublicImages ou None (téléversement désactivé)
        self.hub = public_hub                       # EventHub des événements filtrés (jamais ceux du moteur)
        self.workflows = frozenset(w.strip() for w in workflows if w and w.strip())
        self.per_hour = max(1, int(per_hour))
        self.run_seconds = max(5, int(run_seconds))
        self.abandon_seconds = max(0.05, float(abandon_seconds))   # délai sans visiteur connecté avant libération
        self._clock = clock
        self._lock = threading.Lock()
        self._active: str | None = None             # jeton du lancement anonyme en cours
        self._awaiting_upload: str | None = None    # jeton dont le workflow attend une image (une seule fois)
        self._timer: threading.Timer | None = None
        self._abandon_timer: threading.Timer | None = None
        self._watchers: dict = defaultdict(int)     # jeton actif → nombre de flux d'événements ouverts
        self._starts: dict = defaultdict(deque)     # ip → horodatages des lancements

    @property
    def enabled(self) -> bool:
        return bool(self.workflows)

    # ── liste ────────────────────────────────────────────────────────────────
    def list_workflows(self) -> list:
        items = []
        for filename in sorted(self.workflows):
            try:
                card = self.app.PORTAL.card(filename)
            except Exception:                       # noqa: BLE001 — fichier absent ou illisible : non proposé
                continue
            if card.get("error") or not card.get("ready"):
                continue
            text = (card.get("summary") or card.get("description") or "").strip()
            category = _text(card.get("category"), 40) or "Autres"
            items.append({"filename": filename, "title": card.get("title") or filename, "summary": text[:240],
                          "category": category})
        items.sort(key=lambda item: (item["category"].casefold(), str(item["title"]).casefold()))
        return items

    # ── lancement ────────────────────────────────────────────────────────────
    def _wait_seconds(self, ip: str) -> float:
        """Secondes à attendre avant le prochain lancement de cette adresse (0 : autorisé). La fenêtre est glissante :
        la place se libère quand le plus ancien des lancements comptés a plus d'une heure."""
        now = self._clock()
        recent = self._starts[ip]
        while recent and now - recent[0] > WINDOW_SECONDS:
            recent.popleft()
        if len(recent) < self.per_hour:
            return 0.0
        return max(1.0, WINDOW_SECONDS - (now - recent[0]))

    def _rate_limited(self, ip: str) -> bool:
        return self._wait_seconds(ip) > 0

    def start(self, ip: str, filename: str) -> dict:
        if filename not in self.workflows:
            return {"ok": False, "error": "Ce workflow n'est pas public.", "status": 403}
        with self._lock:
            wait = self._wait_seconds(ip)
            if wait > 0:
                return {"ok": False, "error": "Trop de lancements : réessayez " + _delay_text(wait) + ".",
                        "status": 429}
            if self._active is not None or self.app._run_busy.is_set():
                return {"ok": False, "error": "Un lancement est déjà en cours : réessayez dans un instant.",
                        "status": 409, "busy": True}        # busy : la page publique réessaie seule
            token = secrets.token_urlsafe(16)
            self._active = token                    # avant le lancement : on voit aussi ses premiers événements
            result = self.app.portal_run(filename)
            if not result.get("ok"):
                self._active = None
                # Le message du moteur peut contenir des chemins ou des détails internes : jamais renvoyé au public.
                return {"ok": False, "error": "Lancement impossible.", "status": 409}
            self._starts[ip].append(self._clock())
            self._timer = threading.Timer(self.run_seconds, self._expire, args=(token,))
            self._timer.daemon = True
            self._timer.start()
            self._arm_abandon(token)                # si personne ne se connecte aux événements, la place se libère
        return {"ok": True, "token": token}

    def answer(self, token: str, text: str) -> dict:
        text = str(text or "").strip()
        if not text or len(text) > MAX_ANSWER:
            return {"ok": False, "error": f"Saisie vide ou trop longue (max {MAX_ANSWER} caractères).", "status": 400}
        with self._lock:
            if not token or token != self._active:
                return {"ok": False, "error": "Lancement inconnu ou terminé.", "status": 404}
            if token == self._awaiting_upload:      # une image est attendue : seule la route d'envoi répond
                return {"ok": False, "error": "Une image est attendue : utilisez l'envoi de fichier.", "status": 400}
        return self.app.submit_input(text)

    def cancel(self, token: str) -> dict:
        with self._lock:
            if not token or token != self._active:
                return {"ok": False, "error": "Lancement inconnu ou terminé.", "status": 404}
        self.app.portal_stop()
        self._finish(token, {"type": "error", "message": "Lancement annulé."})
        return {"ok": True}

    # ── envoi d'une image : seulement quand le workflow le demande, une fois ─────
    def claim_upload(self, token: str) -> bool:
        """Réserve l'envoi attendu par ce lancement ; faux si le jeton est inconnu ou si aucun envoi n'est attendu."""
        with self._lock:
            if self.images is None or not token or token != self._active or token != self._awaiting_upload:
                return False
            self._awaiting_upload = None
            return True

    def reopen_upload(self, token: str) -> None:
        """L'envoi réservé a été refusé (fichier invalide) : le visiteur peut en choisir un autre."""
        with self._lock:
            if token and token == self._active:
                self._awaiting_upload = token

    # ── visiteur parti : on libère la place au lieu d'attendre la durée maximale ──
    def _arm_abandon(self, token: str) -> None:     # appelé avec le verrou pris
        if self._abandon_timer is not None:
            self._abandon_timer.cancel()
        self._abandon_timer = threading.Timer(self.abandon_seconds, self._abandon, args=(token,))
        self._abandon_timer.daemon = True
        self._abandon_timer.start()

    def watch(self, token: str) -> None:
        """Un flux d'événements s'ouvre pour ce lancement (le navigateur se reconnecte seul après une coupure)."""
        with self._lock:
            if token and token == self._active:
                self._watchers[token] += 1
                if self._abandon_timer is not None:
                    self._abandon_timer.cancel()
                    self._abandon_timer = None

    def unwatch(self, token: str) -> None:
        with self._lock:
            if not token or token != self._active or self._watchers.get(token, 0) <= 0:
                return
            self._watchers[token] -= 1
            if self._watchers[token] == 0:
                del self._watchers[token]
                self._arm_abandon(token)

    def _abandon(self, token: str) -> None:
        with self._lock:
            if token != self._active or self._watchers.get(token):
                return
        self.app.portal_stop()
        self._finish(token, {"type": "error", "message": "Lancement abandonné."})

    # ── événements du moteur → événements publics ───────────────────────────
    def on_engine_event(self, event: dict) -> None:
        """Écouteur du hub du moteur. Seuls l'invite de saisie, le lien à ouvrir et l'état final sortent."""
        token = self._active
        if token is None or not isinstance(event, dict):
            return
        kind = event.get("type")
        if kind == "user_input_required":
            if event.get("upload") == "image" and self.images is not None:
                with self._lock:
                    if token == self._active:
                        self._awaiting_upload = token
                self.hub.publish({"token": token, "type": "input", "upload": "image",
                                  "prompt": str(event.get("prompt") or "")[:300], "default": ""})
                return
            self.hub.publish({"token": token, "type": "input", "prompt": str(event.get("prompt") or "")[:300],
                              "default": str(event.get("default") or "")[:MAX_ANSWER]})
        elif kind == "step_done" and isinstance(event.get("output"), str):
            found = OPEN_MARKER.search(event["output"])
            if found:
                self.hub.publish({"token": token, "type": "open", "url": found.group(1)})
            shown = RESULT_MARKER.search(event["output"])
            clean = clean_result(shown.group(1)) if shown else None
            if clean:
                self.hub.publish({"token": token, "type": "result", **clean})
        elif kind == "workflow_done":
            self._finish(token, {"type": "done"})
        elif kind in ("workflow_error", "workflow_cancelled"):
            self._finish(token, {"type": "error", "message": "Le lancement a échoué."})
        elif kind == "human_approval_required":     # personne ne peut valider côté public : on arrête
            self.app.portal_stop()
            self._finish(token, {"type": "error", "message": "Ce workflow demande une validation : non disponible."})

    def _finish(self, token: str, event: dict) -> None:
        with self._lock:
            if token != self._active:
                return
            self._active = None
            self._awaiting_upload = None
            self._watchers.pop(token, None)
            for name in ("_timer", "_abandon_timer"):
                timer = getattr(self, name)
                if timer is not None:
                    timer.cancel()
                    setattr(self, name, None)
        self.hub.publish({"token": token, **event})

    def _expire(self, token: str) -> None:
        if token == self._active:
            self.app.portal_stop()
            self._finish(token, {"type": "error", "message": "Délai dépassé : lancement arrêté."})


def _delay_text(seconds: float) -> str:
    """« dans moins d'une minute », « dans 1 minute », « dans 12 minutes », « dans 1 h 05 »."""
    minutes = int(-(-seconds // 60))                # arrondi au-dessus : on n'annonce jamais trop tôt
    if minutes <= 1:
        return "dans moins d'une minute" if seconds < 60 else "dans 1 minute"
    if minutes < 60:
        return "dans " + str(minutes) + " minutes"
    return "dans " + str(minutes // 60) + " h " + format(minutes % 60, "02d")


def client_ip(headers, peer: str) -> str:
    """Adresse du visiteur. Derrière le proxy de l'hébergeur, la dernière valeur de X-Forwarded-For est celle
    qu'il a ajoutée lui-même (les valeurs précédentes peuvent être inventées par le client)."""
    forwarded = headers.get("x-forwarded-for", "")
    parts = [p.strip() for p in forwarded.split(",") if p.strip()]
    return parts[-1] if parts else (peer or "?")
