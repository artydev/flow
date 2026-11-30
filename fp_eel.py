"""fp_eel.py — remplaçant minimal d'`eel` pour le serveur FastAPI (api.py).

`app.py` écrit `@eel.expose` sur ses fonctions et appelle `eel.receiveEvent(event)` pour pousser les
événements vers la page. Ce module offre la même surface, sans navigateur ni gevent :

  - `expose`        enregistre la fonction dans REGISTRY (l'API ne peut appeler que celles-là) ;
  - `receiveEvent`  publie l'événement sur le HUB, que api.py diffuse en SSE (/api/events).

api.py l'installe sous le nom `eel` (sys.modules) avant d'importer app.py : app.py reste inchangé
et continue de fonctionner avec le vrai Eel (`python app.py`).
"""

from __future__ import annotations

import asyncio
import json
import threading
import time
from collections import deque

REGISTRY: dict = {}


def expose(fn=None, name=None):
    """Décorateur `@eel.expose` (avec ou sans argument)."""
    def _register(f):
        REGISTRY[name or f.__name__] = f
        return f
    return _register(fn) if callable(fn) else _register


def init(*_args, **_kwargs) -> None:
    """Sans objet ici : api.py sert lui-même le dossier ui/."""


def sleep(seconds: float) -> None:
    time.sleep(seconds)


class EventHub:
    """Diffuse les événements du moteur (threads) vers les abonnés SSE (boucle asyncio).

    Les derniers événements sont gardés avec un numéro : un client qui se reconnecte (en-tête
    `Last-Event-ID`, automatique avec EventSource) reçoit ceux qu'il a manqués.
    """

    def __init__(self, keep: int = 1000):
        self._lock = threading.Lock()
        self._seq = 0
        self._buffer: deque = deque(maxlen=keep)
        self._subs: set = set()                    # {(loop, queue)}
        self._listeners: list = []                 # fonctions appelées (dans le thread du moteur) à chaque événement

    def add_listener(self, fn) -> None:
        self._listeners.append(fn)

    def publish(self, event: dict) -> None:
        data = json.dumps(event, ensure_ascii=False, default=str)
        with self._lock:
            self._seq += 1
            item = (self._seq, data)
            self._buffer.append(item)
            subs = list(self._subs)
        for loop, queue in subs:
            try:
                loop.call_soon_threadsafe(queue.put_nowait, item)
            except RuntimeError:                   # boucle fermée : l'abonné disparaîtra à sa déconnexion
                pass
        for listener in list(self._listeners):
            try:
                listener(event)
            except Exception:                      # noqa: BLE001 — un écouteur ne doit jamais gêner le moteur
                pass

    def subscribe(self, last_id: int | None = None):
        """(file, rattrapage) — à appeler depuis la boucle asyncio du client."""
        queue: asyncio.Queue = asyncio.Queue()
        with self._lock:
            backlog = [it for it in self._buffer if last_id is not None and it[0] > last_id]
            self._subs.add((asyncio.get_running_loop(), queue))
        return queue, backlog

    def unsubscribe(self, queue) -> None:
        with self._lock:
            self._subs = {s for s in self._subs if s[1] is not queue}


HUB = EventHub()


def receiveEvent(event: dict) -> None:      # noqa: N802 — nom imposé par app.py (eel.receiveEvent)
    HUB.publish(event)
