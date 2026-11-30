"""tools/pillow_editor.py — petit éditeur d'images dans le navigateur, propulsé par Pillow.

    python tools/pillow_editor.py <image> [--out DOSSIER] [--port N] [--no-browser] [--idle MIN]

Le serveur écoute uniquement sur 127.0.0.1. L'image à ouvrir est donnée en ligne de commande : le navigateur
ne peut jamais désigner un autre fichier. Les retouches sont non destructives : le navigateur garde la liste
des opérations, le serveur les rejoue sur l'original (un aperçu réduit pendant l'édition, la pleine taille
pour l'export). « Enregistrer » écrit dans le dossier --out uniquement (nom assaini). Le serveur s'arrête
tout seul après --idle minutes sans requête, ou quand on clique sur « Quitter ».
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

from PIL import Image, ImageEnhance, ImageFilter, ImageOps

Image.MAX_IMAGE_PIXELS = 60_000_000
PREVIEW_SIDE = 1200
MAX_OPS = 60
SIMPLE = {
    "grayscale": lambda im: ImageOps.grayscale(im).convert("RGB"),
    "sepia": lambda im: ImageOps.colorize(ImageOps.grayscale(im), "#2b1a0a", "#f4e3c0"),
    "invert": lambda im: ImageOps.invert(im),
    "autocontrast": lambda im: ImageOps.autocontrast(im),
    "equalize": lambda im: ImageOps.equalize(im),
    "edges": lambda im: im.filter(ImageFilter.FIND_EDGES),
    "emboss": lambda im: im.filter(ImageFilter.EMBOSS),
    "contour": lambda im: im.filter(ImageFilter.CONTOUR),
    "smooth": lambda im: im.filter(ImageFilter.SMOOTH_MORE),
    "unsharp": lambda im: im.filter(ImageFilter.UnsharpMask(radius=2, percent=150, threshold=3)),
}


class BadOps(ValueError):
    pass


def _num(op, key, lo, hi, default):
    try:
        v = float(op.get(key, default))
    except (TypeError, ValueError):
        raise BadOps(f"« {key} » doit être un nombre")
    if not lo <= v <= hi:
        raise BadOps(f"« {key} » doit être entre {lo} et {hi}")
    return v


def apply_ops(img: Image.Image, ops) -> Image.Image:
    """Rejoue la liste d'opérations (valeurs relatives : indépendantes de la taille de l'image)."""
    if not isinstance(ops, list) or len(ops) > MAX_OPS:
        raise BadOps(f"liste d'opérations invalide (au plus {MAX_OPS})")
    for op in ops:
        kind = op.get("op") if isinstance(op, dict) else None
        if kind in SIMPLE:
            img = SIMPLE[kind](img)
        elif kind == "adjust":
            for key, cls in (("brightness", ImageEnhance.Brightness), ("contrast", ImageEnhance.Contrast),
                             ("color", ImageEnhance.Color), ("sharpness", ImageEnhance.Sharpness)):
                f = _num(op, key, 0, 3, 1)
                if f != 1:
                    img = cls(img).enhance(f)
        elif kind == "blur":
            img = img.filter(ImageFilter.GaussianBlur(_num(op, "radius", 0, 30, 2) * max(img.size) / 1200))
        elif kind == "rotate":
            deg = _num(op, "deg", -360, 360, 0)
            img = img.rotate(-deg, expand=True, resample=Image.BICUBIC, fillcolor=(255, 255, 255))
        elif kind == "flip":
            img = ImageOps.mirror(img) if op.get("dir") == "h" else ImageOps.flip(img)
        elif kind == "crop":
            x, y = _num(op, "x", 0, 99, 0), _num(op, "y", 0, 99, 0)
            w, h = _num(op, "w", 1, 100, 100), _num(op, "h", 1, 100, 100)
            W, H = img.size
            box = (round(W * x / 100), round(H * y / 100), round(W * min(100, x + w) / 100), round(H * min(100, y + h) / 100))
            if box[2] - box[0] < 1 or box[3] - box[1] < 1:
                raise BadOps("zone de recadrage vide")
            img = img.crop(box)
        elif kind == "resize":
            pct = _num(op, "pct", 1, 400, 100)
            size = (max(1, round(img.width * pct / 100)), max(1, round(img.height * pct / 100)))
            if size[0] * size[1] > 60_000_000:
                raise BadOps("image résultante trop grande")
            img = img.resize(size, Image.LANCZOS)
        else:
            raise BadOps(f"opération inconnue : {kind!r}")
    return img


def encode(img: Image.Image, fmt: str, quality: int = 88) -> tuple[bytes, str]:
    out = io.BytesIO()
    if fmt == "png":
        img.save(out, "PNG", optimize=True)
        return out.getvalue(), "image/png"
    if fmt == "webp":
        img.save(out, "WEBP", quality=quality)
        return out.getvalue(), "image/webp"
    img.convert("RGB").save(out, "JPEG", quality=quality, optimize=True)
    return out.getvalue(), "image/jpeg"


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


PAGE = r"""<!doctype html><html lang="fr"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Éditeur Pillow</title>
<style>
:root{color-scheme:light dark;--b:#8884;--a:#2f6fed}body{margin:0;font:14px system-ui,sans-serif;display:flex;height:100vh}
aside{width:290px;overflow:auto;padding:12px;border-right:1px solid var(--b);box-sizing:border-box}
main{flex:1;display:flex;align-items:center;justify-content:center;padding:12px;min-width:0;position:relative}
main img{max-width:100%;max-height:100%;object-fit:contain;background:repeating-conic-gradient(#8883 0 25%,#0000 0 50%) 0 0/16px 16px}
h2{font-size:12px;text-transform:uppercase;letter-spacing:.06em;margin:16px 0 6px;color:#888}
button,select,input{font:inherit}button{padding:5px 9px;margin:2px 2px 2px 0;border:1px solid var(--b);border-radius:6px;background:#8881;cursor:pointer}
button:hover{border-color:var(--a)}button.p{background:var(--a);color:#fff;border-color:var(--a)}
label{display:grid;grid-template-columns:78px 1fr 34px;align-items:center;gap:6px;margin:3px 0}label span:last-child{text-align:right;color:#888}
input[type=number]{width:60px}#st{position:absolute;left:14px;bottom:10px;color:#888;font-size:12px}#err{color:#d33;min-height:1em}
ol{padding-left:18px;margin:4px 0;color:#888;font-size:12px}
</style>
<aside>
<b>Éditeur Pillow</b> <small id="name"></small>
<h2>Effets</h2><div id="fx"></div>
<h2>Réglages (aperçu direct)</h2><div id="adj"></div><button class="p" id="apadj">Appliquer</button> <button id="rsadj">Remettre</button>
<h2>Flou</h2><label><span>Rayon</span><input type="range" id="blur" min="0" max="20" step="0.5" value="0"><span id="blurv">0</span></label><button id="apblur">Appliquer</button>
<h2>Géométrie</h2>
<button data-op='{"op":"rotate","deg":-90}'>⟲ 90°</button><button data-op='{"op":"rotate","deg":90}'>⟳ 90°</button><button data-op='{"op":"flip","dir":"h"}'>Miroir ↔</button><button data-op='{"op":"flip","dir":"v"}'>Miroir ↕</button>
<div>Rotation libre <input type="number" id="deg" value="15" min="-360" max="360"> ° <button id="aprot">OK</button></div>
<div>Redimensionner <input type="number" id="pct" value="50" min="1" max="400"> % <button id="aprs">OK</button></div>
<div>Recadrer (en % de l'image)<br>x <input type="number" id="cx" value="10" min="0" max="99"> y <input type="number" id="cy" value="10" min="0" max="99"><br>largeur <input type="number" id="cw" value="80" min="1" max="100"> hauteur <input type="number" id="ch" value="80" min="1" max="100"> <button id="apcr">OK</button></div>
<h2>Historique</h2><button id="undo">Annuler</button><button id="redo">Rétablir</button><button id="reset">Tout effacer</button><ol id="hist"></ol>
<h2>Export</h2><select id="fmt"><option value="jpg">JPEG</option><option value="png">PNG</option><option value="webp">WebP</option></select>
<input type="range" id="q" min="40" max="100" value="88" title="Qualité"> <br>
<button class="p" id="dl">Télécharger</button><button id="save">Enregistrer dans le dossier de sortie</button>
<div id="err"></div><button id="quit">Quitter l'éditeur</button>
</aside><main><img id="img" alt="aperçu"><div id="st"></div></main>
<script>
const $=id=>document.getElementById(id), FX={grayscale:"Noir et blanc",sepia:"Sépia",invert:"Négatif",autocontrast:"Auto-contraste",equalize:"Égaliser",edges:"Contours",emboss:"Relief",contour:"Trait",smooth:"Lisser",unsharp:"Netteté"};
const ADJ={brightness:"Luminosité",contrast:"Contraste",color:"Saturation",sharpness:"Netteté"};
let ops=[],redo=[],busy=false,again=false,timer=null;
$("fx").innerHTML=Object.entries(FX).map(([k,v])=>`<button data-op='{"op":"${k}"}'>${v}</button>`).join("");
$("adj").innerHTML=Object.entries(ADJ).map(([k,v])=>`<label><span>${v}</span><input type="range" min="0" max="2" step="0.05" value="1" data-adj="${k}"><span>1</span></label>`).join("");
function pending(){const o={op:"adjust"};let ch=false;document.querySelectorAll("[data-adj]").forEach(i=>{o[i.dataset.adj]=+i.value;i.nextElementSibling.textContent=i.value;if(+i.value!==1)ch=true});return ch?o:null}
function cur(){const p=pending(),b=+$("blur").value;$("blurv").textContent=b;return ops.concat(p?[p]:[],b>0?[{op:"blur",radius:b}]:[])}
async function render(){if(busy){again=true;return}busy=true;$("st").textContent="…";
 try{const r=await fetch("/render",{method:"POST",body:JSON.stringify({ops:cur()})});
  if(!r.ok){$("err").textContent=(await r.json()).error;}else{$("err").textContent="";const u=URL.createObjectURL(await r.blob());$("img").onload=()=>URL.revokeObjectURL(u);$("img").src=u;$("st").textContent=r.headers.get("X-Size")+" px (aperçu)"}}
 catch(e){$("err").textContent="Serveur arrêté ?"}busy=false;if(again){again=false;render()}}
function soon(){clearTimeout(timer);timer=setTimeout(render,120)}
function push(op){ops.push(op);redo=[];hist();render()}
function hist(){$("hist").innerHTML=ops.map(o=>`<li>${FX[o.op]||({adjust:"Réglages",blur:"Flou "+o.radius,rotate:"Rotation "+o.deg+"°",flip:"Miroir",crop:"Recadrage",resize:"Taille "+o.pct+"%"})[o.op]}</li>`).join("")}
function resetSliders(){document.querySelectorAll("[data-adj]").forEach(i=>i.value=1);$("blur").value=0}
document.querySelectorAll("[data-op]").forEach(b=>b.onclick=()=>push(JSON.parse(b.dataset.op)));
document.addEventListener("click",e=>{if(e.target.closest("#fx")&&e.target.dataset.op)push(JSON.parse(e.target.dataset.op))});
document.querySelectorAll("[data-adj],#blur").forEach(i=>i.oninput=soon);
$("apadj").onclick=()=>{const p=pending();if(p){resetSliders2("adj");push(p)}};$("rsadj").onclick=()=>{resetSliders2("adj");render()};
function resetSliders2(w){if(w==="adj")document.querySelectorAll("[data-adj]").forEach(i=>{i.value=1;i.nextElementSibling.textContent=1})}
$("apblur").onclick=()=>{const b=+$("blur").value;if(b>0){$("blur").value=0;push({op:"blur",radius:b})}};
$("aprot").onclick=()=>push({op:"rotate",deg:+$("deg").value});$("aprs").onclick=()=>push({op:"resize",pct:+$("pct").value});
$("apcr").onclick=()=>push({op:"crop",x:+$("cx").value,y:+$("cy").value,w:+$("cw").value,h:+$("ch").value});
$("undo").onclick=()=>{if(ops.length){redo.push(ops.pop());hist();render()}};$("redo").onclick=()=>{if(redo.length){ops.push(redo.pop());hist();render()}};
$("reset").onclick=()=>{ops=[];redo=[];resetSliders();resetSliders2("adj");hist();render()};
async function exp(url){const r=await fetch(url,{method:"POST",body:JSON.stringify({ops:cur(),format:$("fmt").value,quality:+$("q").value})});
 if(!r.ok){$("err").textContent=(await r.json()).error;return null}return r}
$("dl").onclick=async()=>{$("st").textContent="export…";const r=await exp("/export");if(!r)return;const a=document.createElement("a");a.href=URL.createObjectURL(await r.blob());a.download="image-retouchee."+$("fmt").value;a.click();$("st").textContent="téléchargé"};
$("save").onclick=async()=>{$("st").textContent="enregistrement…";const r=await exp("/save");if(r){const j=await r.json();$("st").textContent="enregistré : "+j.file}};
$("quit").onclick=async()=>{await fetch("/quit",{method:"POST"});document.body.innerHTML="<p style='margin:2em'>Éditeur fermé. Vous pouvez fermer cet onglet.</p>"};
fetch("/info").then(r=>r.json()).then(j=>{$("name").textContent=j.name+" — "+j.width+"×"+j.height;render()});
</script></html>"""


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


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Éditeur d'images (Pillow) dans le navigateur")
    ap.add_argument("image")
    ap.add_argument("--out", default="output")
    ap.add_argument("--port", type=int, default=0, help="0 = port libre choisi par le système")
    ap.add_argument("--no-browser", action="store_true")
    ap.add_argument("--idle", type=float, default=30, help="minutes sans requête avant arrêt (défaut 30)")
    ap.add_argument("--ready-file", help="fichier où écrire l'adresse une fois prêt")
    a = ap.parse_args(argv)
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
