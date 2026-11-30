/* eel-shim.js — remplace /eel.js quand la page est servie par api.py (FastAPI).
 *
 * Même surface qu'Eel pour l'interface, qui n'a donc pas à changer :
 *   eel.portal_list()()            →  POST /api/call/portal_list  (renvoie une promesse)
 *   eel.expose(receiveEvent, ...)  →  les événements du moteur arrivent en SSE (/api/events)
 */
(function () {
  "use strict";
  var handlers = {};
  var source = null;

  // Un workflow demande l'ouverture d'un fichier produit en imprimant « FLOWPORTAL_OPEN=output/<run>/carte.html ».
  // Le navigateur peut bloquer une ouverture automatique : un lien cliquable reste alors affiché.
  var OPEN_MARKER = /^FLOWPORTAL_OPEN=(.+?)\s*$/m;

  function fileUrl(path) {
    return "/files/" + String(path).split("/").map(encodeURIComponent).join("/");
  }

  function targetUrl(value) {                  // lien https complet (carte externe) ou fichier produit servi par /files
    return /^https:\/\//i.test(value) ? value : fileUrl(value);
  }

  function openInNewTab(path) {
    var opened = window.open(targetUrl(path), "_blank");
    if (opened) opened.opener = null;
    return !!opened;
  }

  function showOpenLink(path) {
    var box = document.getElementById("fp-open-toast");
    if (!box) {
      box = document.createElement("div");
      box.id = "fp-open-toast";
      box.setAttribute("role", "status");
      box.style.cssText = "position:fixed;right:16px;bottom:16px;z-index:99999;background:#1e293b;color:#fff;" +
        "padding:12px 16px;border-radius:8px;box-shadow:0 4px 16px rgba(0,0,0,.35);font:14px system-ui,sans-serif";
      document.body.appendChild(box);
    }
    box.textContent = "";
    var link = document.createElement("a");
    link.href = targetUrl(path);
    link.target = "_blank";
    link.rel = "noopener";
    link.textContent = /^https:\/\//i.test(path) ? "Ouvrir la carte ↗" : "Ouvrir " + path.split("/").pop() + " ↗";
    link.style.cssText = "color:#7dd3fc;font-weight:600";
    link.onclick = function () { box.remove(); };
    box.appendChild(link);
  }

  function autoOpen(event) {
    if (!event || event.type !== "step_done" || typeof event.output !== "string") return;
    var found = OPEN_MARKER.exec(event.output);
    if (found && !openInNewTab(found[1])) showOpenLink(found[1]);
  }

  function startEvents() {
    if (source || typeof EventSource === "undefined") return;
    source = new EventSource("/api/events");          // se reconnecte seul ; Last-Event-ID rejoue les manqués
    source.onmessage = function (message) {
      var handler = handlers.receiveEvent;
      try {
        var event = JSON.parse(message.data);
        try { autoOpen(event); } catch (openError) { console.error("[eel-shim] ouverture impossible", openError); }
        if (handler) handler(event);
      } catch (error) {
        console.error("[eel-shim] événement illisible", error);
      }
    };
  }

  async function call(name, args) {
    if (name === "portal_open_file") {          // « Ouvrir » : sur un serveur, le fichier s'ouvre chez l'utilisateur
      var ok = openInNewTab(args[0]);
      return ok ? { ok: true, message: "Ouvert dans un nouvel onglet." }
                : { ok: false, error: "Le navigateur a bloqué la nouvelle fenêtre : autorisez-la pour ce site." };
    }
    var response = await fetch("/api/call/" + encodeURIComponent(name), {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      credentials: "same-origin",
      body: JSON.stringify({ args: args }),
    });
    var data = null;
    try { data = await response.json(); } catch (error) { /* corps vide */ }
    if (!response.ok) {
      throw new Error((data && (data.error || data.detail)) || "HTTP " + response.status);
    }
    return data ? data.result : null;
  }

  window.eel = new Proxy({}, {
    get: function (_target, prop) {
      if (typeof prop !== "string" || prop === "then") return undefined;
      if (prop === "expose") {
        return function (fn, name) {
          handlers[name || fn.name] = fn;
          startEvents();
        };
      }
      return function () {
        var args = Array.prototype.slice.call(arguments);
        return function () { return call(prop, args); };   // même forme qu'Eel : eel.f(a)()
      };
    },
  });
  startEvents();
})();
