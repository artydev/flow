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

  function startEvents() {
    if (source || typeof EventSource === "undefined") return;
    source = new EventSource("/api/events");          // se reconnecte seul ; Last-Event-ID rejoue les manqués
    source.onmessage = function (message) {
      var handler = handlers.receiveEvent;
      if (!handler) return;
      try {
        handler(JSON.parse(message.data));
      } catch (error) {
        console.error("[eel-shim] événement illisible", error);
      }
    };
  }

  async function call(name, args) {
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
