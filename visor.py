"""Visor de fotos local: por años, con versiones de cada foto y RAW sin JPG.

Nunca escribe, mueve ni borra nada en tus carpetas de fotos. La caché (miniaturas
y base de datos) se guarda aparte.
"""
import argparse
import hashlib
import io
import json
import os
import re
import shlex
import sqlite3
import subprocess
import sys
import threading
import time
import webbrowser
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse

import exifread
from PIL import Image, ImageOps

try:
    import rawpy
except ImportError:  # sin rawpy no hay vista previa de los RAW
    rawpy = None

Image.MAX_IMAGE_PIXELS = None  # panorámicas grandes: son tus propias fotos

RAW_EXT = {".cr2", ".cr3", ".crw", ".nef", ".nrw", ".arw", ".srf", ".sr2", ".dng",
           ".orf", ".rw2", ".raf", ".pef", ".srw", ".3fr", ".iiq", ".x3f"}
IMG_EXT = {".jpg", ".jpeg", ".png", ".tif", ".tiff", ".psd"}
SKIP_DIRS = {"$recycle.bin", "system volume information", ".trash", ".trashes",
             ".spotlight-v100", ".thumbnails", "@eadir", "lost+found",
             ".venv", "site-packages", "node_modules"}  # imágenes de programas, no fotos

APP_DIR = Path(__file__).resolve().parent


def data_dir():
    if os.environ.get("VISOR_DATA"):
        return Path(os.environ["VISOR_DATA"])
    if sys.platform == "win32":
        base = os.environ.get("LOCALAPPDATA") or Path.home() / "AppData" / "Local"
    elif sys.platform == "darwin":
        base = Path.home() / "Library" / "Application Support"
    else:
        base = os.environ.get("XDG_DATA_HOME") or Path.home() / ".local" / "share"
    return Path(base) / "VisorFotos"


DATA_DIR = data_dir()
THUMBS = DATA_DIR / "miniaturas"
VIEWS = DATA_DIR / "vistas"
DB = DATA_DIR / "indice.sqlite"
CONFIG = DATA_DIR / "config.json"
RESULT = DATA_DIR / "resultado.json"  # emparejado ya calculado, para abrir rápido

PORT = 8765
PARTIAL_EVERY = 20  # segundos entre avances visibles durante la lectura
state = {"scanning": False, "done": 0, "total": 0, "errors": 0, "version": 0, "message": ""}
library = {"list": b"[]", "shots": {}, "files": {}}
lock = threading.Lock()
picking = threading.Lock()  # un solo selector de carpetas a la vez


# int.bit_count no existe en Python 3.9 (el que trae macOS)
bit_count = getattr(int, "bit_count", lambda v: bin(v).count("1"))


# ---------------------------------------------------------------- lectura ----

def parse_date(value):
    m = re.match(r"\s*(\d{4})[:\-](\d\d)[:\-](\d\d)[ T](\d\d):(\d\d):(\d\d)", str(value or ""))
    if not m:
        return None
    try:
        d = datetime(*map(int, m.groups()))
    except ValueError:
        return None
    return d.strftime("%Y-%m-%d %H:%M:%S") if d.year >= 1990 else None


def clean_subsec(value):
    digits = re.sub(r"\D", "", str(value or ""))
    return digits.ljust(3, "0")[:3] if digits else ""


def exif_from_pillow(im):
    ex = im.getexif()
    sub = ex.get_ifd(0x8769)
    return {"date": parse_date(sub.get(36867) or sub.get(36868)),
            "subsec": clean_subsec(sub.get(37521)),
            "model": str(ex.get(272) or "").strip("\x00 ")}


def tags_to_meta(tags):
    def get(*names):
        for n in names:
            if n in tags:
                return str(tags[n]).strip("\x00 ")
        return ""
    return {"date": parse_date(get("EXIF DateTimeOriginal", "Image DateTimeOriginal",
                                   "EXIF DateTimeDigitized")),
            "subsec": clean_subsec(get("EXIF SubSecTimeOriginal", "Image SubSecTimeOriginal")),
            "model": get("Image Model")}


def cr3_meta(path):
    """Canon CR3: los datos EXIF van en bloques TIFF llamados CMT1 y CMT2."""
    with open(path, "rb") as f:
        head = f.read(1024 * 1024)
    out = {}
    for box in (b"CMT1", b"CMT2"):
        i = head.find(box)
        if i < 4:
            continue
        size = int.from_bytes(head[i - 4:i], "big")
        meta = tags_to_meta(exifread.process_file(io.BytesIO(head[i + 4:i - 4 + size]), details=False))
        out.update({k: v for k, v in meta.items() if v})
    return out


def raw_meta(path):
    meta = {"date": None, "subsec": "", "model": ""}
    try:
        if path.lower().endswith(".cr3"):
            meta.update(cr3_meta(path))
        else:
            with open(path, "rb") as f:
                meta.update(tags_to_meta(exifread.process_file(f, details=False)))
    except Exception:
        pass
    return meta


def raw_preview(path):
    """Imagen incrustada en el RAW (rápido); si no la hay, revelado a media resolución.
    Devuelve (imagen ya girada, exif de la vista previa)."""
    if rawpy is None:
        return None, {}
    with rawpy.imread(path) as raw:
        flip = raw.sizes.flip
        try:
            t = raw.extract_thumb()
            if t.format == rawpy.ThumbFormat.JPEG:
                im = Image.open(io.BytesIO(t.data))
            else:
                im = Image.fromarray(t.data)
            meta = exif_from_pillow(im)
            if im.getexif().get(274, 1) != 1:
                return ImageOps.exif_transpose(im), meta
            turn = {3: Image.Transpose.ROTATE_180, 5: Image.Transpose.ROTATE_90,
                    6: Image.Transpose.ROTATE_270}.get(flip)
            im.load()
            return (im.transpose(turn) if turn is not None else im), meta
        except (rawpy.LibRawNoThumbnailError, rawpy.LibRawUnsupportedThumbnailError):
            return Image.fromarray(raw.postprocess(half_size=True, use_camera_wb=True)), {}


def dhash(im):
    """Huella visual de 64 bits: fotos parecidas dan huellas parecidas."""
    g = im.convert("L").resize((9, 8), Image.Resampling.LANCZOS)
    px = g.tobytes()
    bits = 0
    for y in range(8):
        for x in range(8):
            bits = (bits << 1) | (px[y * 9 + x] > px[y * 9 + x + 1])
    return f"{bits:016x}"


def file_id(path):
    return hashlib.sha1(path.encode("utf-8", "surrogatepass")).hexdigest()[:16]


def save_jpeg(im, dest, side, quality):
    im = im.copy()
    im.thumbnail((side, side), Image.Resampling.LANCZOS)
    if im.mode not in ("RGB", "L"):
        im = im.convert("RGB")
    dest.parent.mkdir(parents=True, exist_ok=True)
    im.save(dest, "JPEG", quality=quality)


def thumb_path(fid):
    return THUMBS / fid[:2] / f"{fid}.jpg"


def read_file(path, size, mtime):
    ext = os.path.splitext(path)[1].lower()
    fid = file_id(path)
    rec = {"id": fid, "path": path, "size": size, "mtime": mtime, "raw": ext in RAW_EXT,
           "date": None, "subsec": "", "model": "", "w": 0, "h": 0, "hash": "", "error": ""}
    try:
        if rec["raw"]:
            rec.update(raw_meta(path))
            im, extra = raw_preview(path)
            for k, v in extra.items():
                rec[k] = rec[k] or v
            if im is not None:
                rec["w"], rec["h"] = im.size
        else:
            with Image.open(path) as src:
                rec.update(exif_from_pillow(src))
                w, h = src.size
                if src.getexif().get(274, 1) >= 5:
                    w, h = h, w
                rec["w"], rec["h"] = w, h
                src.draft("RGB", (800, 800))  # decodifica JPG mucho más rápido
                im = ImageOps.exif_transpose(src)
                im.load()
        if im is not None:
            save_jpeg(im, thumb_path(fid), 480, 82)
            rec["hash"] = dhash(im)
    except Exception as e:
        rec["error"] = f"{type(e).__name__}: {e}"[:200]
    return rec


# ---------------------------------------------------------------- índice -----

def open_db():
    db = sqlite3.connect(DB)
    db.execute("CREATE TABLE IF NOT EXISTS files (path TEXT PRIMARY KEY, data TEXT)")
    return db


def walk(roots):
    for root in roots:
        for folder, dirs, names in os.walk(root):
            dirs[:] = [d for d in dirs if d.lower() not in SKIP_DIRS
                       and not d.lower().endswith(".photoslibrary")]
            for n in names:
                if n.startswith("._"):
                    continue
                if os.path.splitext(n)[1].lower() in RAW_EXT | IMG_EXT:
                    p = os.path.join(folder, n)
                    try:
                        p.encode("utf-8")  # Linux: nombres con codificación rota
                        st = os.stat(p)
                    except (OSError, UnicodeError):
                        continue
                    yield p, st.st_size, int(st.st_mtime)


def scan(roots):
    state.update(scanning=True, done=0, total=0, errors=0, message="Buscando fotos…")
    try:
        missing = [r for r in roots if not os.path.isdir(r)]
        if missing:  # disco desconectado: no vaciar el índice
            state["message"] = "No encuentro: " + ", ".join(missing)
            return
        db = open_db()
        old = {p: json.loads(d) for p, d in db.execute("SELECT path, data FROM files")}
        found = list(walk(roots))
        state.update(total=len(found), message="Leyendo fotos…")
        records, pending = [], []
        for p, size, mtime in found:
            o = old.get(p)
            if o and o["size"] == size and o["mtime"] == mtime and not o["error"]:
                records.append(o)
                state["done"] += 1
            else:
                pending.append((p, size, mtime))
        removed = set(old) - {p for p, _, _ in found}
        if removed:
            RESULT.unlink(missing_ok=True)  # si se corta a medias, se recalcula
        due = time.monotonic() + PARTIAL_EVERY
        with ThreadPoolExecutor(max_workers=min(4, os.cpu_count() or 2)) as pool:
            for i, rec in enumerate(pool.map(lambda a: read_file(*a), pending), 1):
                records.append(rec)
                if rec != old.get(rec["path"]):
                    RESULT.unlink(missing_ok=True)  # si se corta a medias, se recalcula
                db.execute("INSERT OR REPLACE INTO files VALUES (?, ?)", (rec["path"], json.dumps(rec)))
                state["done"] += 1
                if i % 100 == 0:
                    db.commit()
                if i < len(pending) and time.monotonic() >= due:
                    start_at = time.monotonic()
                    show_records(records, roots)  # sin guardar: RESULT solo vale completo
                    # emparejar muchas fotos tarda: que no pase del 10 % del tiempo
                    due = time.monotonic() + max(PARTIAL_EVERY, 10 * (time.monotonic() - start_at))
        for p in removed:
            db.execute("DELETE FROM files WHERE path = ?", (p,))
        db.commit()
        db.close()
        state["errors"] = sum(1 for r in records if r["error"])
        if removed or not RESULT.exists() or any(r != old.get(r["path"]) for r in records):
            state["message"] = "Emparejando versiones…"
            publish(records, roots)
        state["message"] = ""
    except Exception as e:
        state["message"] = f"Error al escanear: {e}"
    finally:
        state["scanning"] = False


# ----------------------------------------------------------- emparejado ------

def distance(a, b):
    x, y = a["_h"], b["_h"]
    return 64 if x is None or y is None else bit_count(x ^ y)


def same_model(a, b):
    return not a["model"] or not b["model"] or a["model"].lower() == b["model"].lower()


def split_moment(group):
    """Archivos con la misma fecha y segundo: ¿una sola foto o una ráfaga?"""
    raws = sorted((f for f in group if f["raw"]), key=lambda f: (f["subsec"], f["path"]))
    imgs = sorted((f for f in group if not f["raw"]), key=lambda f: (-f["w"] * f["h"], f["path"]))
    shots = []

    def compatible(a, b):
        return same_model(a, b) and not (a["subsec"] and b["subsec"] and a["subsec"] != b["subsec"])

    for r in raws:
        # copias del mismo RAW (copia de seguridad, .CR2 + .DNG) van juntas
        twin = next((s for s in shots if compatible(s[0], r) and distance(s[0], r) <= 2), None)
        twin.append(r) if twin else shots.append([r])
    n_raw_shots = len(shots)
    for f in imgs:
        options = [s for s in shots if all(compatible(x, f) for x in s if x["raw"])
                   and same_model(s[0], f)]
        best = min(options, key=lambda s: min(distance(x, f) for x in s), default=None)
        if best is not None:
            d = min(distance(x, f) for x in best)
            exact = f["subsec"] and any(x["subsec"] == f["subsec"] for x in best)
            # con un único RAW en ese segundo aceptamos recortes y retoques fuertes
            if exact or d <= 18 or (n_raw_shots == 1 and len(options) == 1):
                best.append(f)
                continue
        shots.append([f])
    return shots


def inside(path, root):
    return path.startswith(os.path.join(root, ""))


def folder_year(path, roots):
    for root in roots:
        if inside(path, root):
            rel = os.path.basename(os.path.normpath(root)) + os.sep + os.path.relpath(path, root)
            years = re.findall(r"(?<!\d)(19[89]\d|20[0-4]\d)(?!\d)", os.path.dirname(rel))
            if years:
                return years[0]
    return None


def build_shots(records, roots):
    moments, undated = {}, []
    records = [dict(r, _h=int(r["hash"], 16) if r["hash"] else None) for r in records]
    for f in records:
        moments.setdefault(f["date"], []).append(f) if f["date"] else undated.append(f)
    shots, how = [], {}
    for date in sorted(moments):
        shots.extend(split_moment(moments[date]))

    # Sin fecha EXIF (export que borra metadatos): solo queda el parecido visual.
    # Índice por trozos de la huella: con distancia <= 6, al menos 1 de 8 bytes coincide.
    index = {}

    def add_to_index(f, shot):
        if f["hash"] and len(set(f["hash"])) > 2:  # huellas casi lisas no sirven
            for i in range(8):
                index.setdefault((i, f["hash"][i * 2:i * 2 + 2]), []).append((f, shot))

    for s in shots:
        for f in s:
            add_to_index(f, s)
    for f in sorted(undated, key=lambda f: (not f["raw"], f["path"])):
        cands = [c for i in range(8) for c in index.get((i, f["hash"][i * 2:i * 2 + 2]), [])]
        h = f["_h"]
        best, best_d = None, 7
        if h is not None:
            for c in cands:
                d = bit_count(c[0]["_h"] ^ h)
                if d < best_d:
                    best, best_d = c, d
        if best:
            best[1].append(f)
            how[f["id"]] = "por parecido"
        else:
            shots.append([f])
            add_to_index(f, shots[-1])

    out = []
    for s in shots:
        imgs = sorted((f for f in s if not f["raw"]), key=lambda f: (-f["mtime"], -f["w"] * f["h"]))
        raws = sorted((f for f in s if f["raw"]), key=lambda f: f["path"])
        cover = (imgs or raws)[0]
        date = next((f["date"] for f in s if f["date"]), None)
        year = date[:4] if date else folder_year(cover["path"], roots)
        out.append({"id": cover["id"], "date": date, "year": year or "Sin fecha",
                    "month": int(date[5:7]) if date else 0,
                    "cover": cover["id"], "w": cover["w"], "h": cover["h"],
                    "n": len(s), "raw": len(raws), "jpg": len(imgs),
                    "folder": os.path.dirname(cover["path"]),
                    "files": [{"id": f["id"], "name": os.path.basename(f["path"]),
                               "path": f["path"], "raw": f["raw"], "size": f["size"],
                               "w": f["w"], "h": f["h"], "model": f["model"],
                               "how": how.get(f["id"], ""), "error": f["error"]}
                              for f in imgs + raws]})
    out.sort(key=lambda s: (s["date"] or "", s["folder"], s["id"]))
    return out


def show_library(shots):
    light = [dict({k: v for k, v in x.items() if k != "files"}, name=x["files"][0]["name"])
             for x in shots]
    body = json.dumps(light, separators=(",", ":")).encode()
    with lock:
        library["list"] = body
        library["shots"] = {x["id"]: x for x in shots}
        state["version"] += 1


def show_records(records, roots):
    shots = build_shots(records, roots)
    library["files"] = {r["id"]: r for r in records}
    show_library(shots)
    return shots


def publish(records, roots):
    shots = show_records(records, roots)
    tmp = RESULT.with_suffix(".tmp")
    tmp.write_text(json.dumps({"carpetas": roots, "fotos": shots}), encoding="utf-8")
    os.replace(tmp, RESULT)


def load_previous(roots):
    """Enseña lo del último arranque sin esperar al escaneo."""
    db = open_db()
    records = [json.loads(d) for _, d in db.execute("SELECT path, data FROM files")]
    db.close()
    records = [r for r in records if any(inside(r["path"], x) for x in roots)]
    if not records:
        return
    library["files"] = {r["id"]: r for r in records}
    try:
        saved = json.loads(RESULT.read_text(encoding="utf-8"))
        if saved["carpetas"] == roots:
            return show_library(saved["fotos"])
    except (OSError, ValueError, KeyError):
        pass
    RESULT.unlink(missing_ok=True)
    state["message"] = "Emparejando versiones…"
    publish(records, roots)


def start(roots):
    state["scanning"] = True
    try:
        load_previous(roots)
    except Exception as e:
        print(f"No se pudo leer lo anterior: {e}")
    scan(roots)


# ---------------------------------------------------------------- servidor ---

def make_view(rec):
    dest = VIEWS / rec["id"][:2] / f"{rec['id']}-{rec['mtime']}.jpg"
    if not dest.exists():
        if rec["raw"]:
            im, _ = raw_preview(rec["path"])
        else:
            with Image.open(rec["path"]) as src:
                src.draft("RGB", (2400, 2400))
                im = ImageOps.exif_transpose(src)
                im.load()
        tmp = dest.with_name(f"{dest.stem}-{threading.get_ident()}.tmp")
        save_jpeg(im, tmp, 2400, 90)
        os.replace(tmp, dest)
    return dest


def reveal(path):
    if sys.platform == "win32":
        subprocess.Popen(f'explorer /select,"{os.path.normpath(path)}"')
    elif sys.platform == "darwin":
        subprocess.Popen(["open", "-R", path])
    else:
        subprocess.Popen(["xdg-open", os.path.dirname(path)])


def pick_folder():
    """Selector en un proceso aparte: Tk no funciona fuera del hilo principal.
    Devuelve "" si se cancela."""
    if sys.platform == "darwin":  # el de Tk sale pegado abajo y no se puede mover
        r = subprocess.run(["osascript", "-e", "activate", "-e",
                            'POSIX path of (choose folder with prompt "Elige una carpeta con fotos")'],
                           capture_output=True)
        if r.returncode and b"-128" not in r.stderr:  # -128: cancelado
            r.check_returncode()
        d = r.stdout.decode("utf-8").rstrip("\n")
        return os.path.normpath(d) if d else ""
    code = ("import json, tkinter\nfrom tkinter import filedialog\n"
            "w = tkinter.Tk(); w.withdraw(); w.attributes('-topmost', True)\n"
            "d = filedialog.askdirectory(parent=w, title='Añadir carpeta con fotos')\n"
            "w.update(); print(json.dumps(d or ''))")
    d = json.loads(subprocess.run([sys.executable, "-c", code], capture_output=True, check=True).stdout)
    return os.path.normpath(d) if d else ""


def add_root(roots, new):
    """Lista de carpetas con `new`, o None si ya estaba incluida (saldrían fotos repetidas)."""
    key = os.path.normcase(new)
    if any(key == os.path.normcase(r) or inside(key, os.path.normcase(r)) for r in roots):
        return None
    return [r for r in roots if not inside(os.path.normcase(r), key)] + [new]


def add_folder():
    """Devuelve un aviso para la interfaz, o "" si no hay nada que decir."""
    busy = "Espera a que termine la lectura para añadir otra carpeta."
    if state["scanning"]:
        return busy
    if not picking.acquire(blocking=False):
        return "La ventana para elegir carpeta ya está abierta."
    try:
        new = pick_folder()
    except (OSError, ValueError, subprocess.CalledProcessError):
        return "No se pudo abrir el selector de carpetas. Arranca el visor con --elegir."
    finally:
        picking.release()
    if not new:
        return ""
    roots = add_root(Handler.roots, new)
    if roots is None:
        return "Esa carpeta ya está incluida."
    if state["scanning"]:
        return busy
    state["scanning"] = True
    Handler.roots = roots
    CONFIG.write_text(json.dumps({"carpetas": roots}), encoding="utf-8")
    threading.Thread(target=scan, args=(roots,), daemon=True).start()
    return ""


class Handler(BaseHTTPRequestHandler):
    roots = []

    def log_message(self, *args):
        pass

    def send(self, code, body, ctype="application/json", cache=False):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "max-age=86400" if cache else "no-store")
        self.end_headers()
        self.wfile.write(body)

    def local_only(self):
        # evita que otra web abierta en el navegador pueda leer tus fotos
        ok = self.headers.get("Host", "").split(":")[0] in ("127.0.0.1", "localhost")
        if not ok:
            self.send(403, b"{}")
        return ok

    def do_GET(self):
        if not self.local_only():
            return
        path = urlparse(self.path).path
        try:
            if path == "/":
                self.send(200, (APP_DIR / "interfaz.html").read_bytes(), "text/html; charset=utf-8")
            elif path == "/favicon.ico":
                self.send(200, (APP_DIR / "favicon.ico").read_bytes(), "image/x-icon", cache=True)
            elif path == "/api/estado":
                self.send(200, json.dumps(state).encode())
            elif path == "/api/fotos":
                with lock:
                    body = library["list"]
                self.send(200, body)
            elif path.startswith("/api/foto/"):
                shot = library["shots"].get(path.rsplit("/", 1)[1])
                self.send(200 if shot else 404, json.dumps(shot or {}).encode())
            elif path.startswith(("/mini/", "/vista/")):
                rec = library["files"].get(path.rsplit("/", 1)[1])
                if not rec:
                    return self.send(404, b"{}")
                f = thumb_path(rec["id"]) if path.startswith("/mini/") else make_view(rec)
                self.send(200, f.read_bytes(), "image/jpeg", cache=True)
            else:
                self.send(404, b"{}")
        except (BrokenPipeError, ConnectionError):
            pass
        except Exception:
            self.send(404, b"{}")

    def do_POST(self):
        if not self.local_only():
            return
        if self.headers.get("X-Visor") != "1":  # solo la propia interfaz
            return self.send(403, b"{}")
        path = urlparse(self.path).path
        if path == "/api/escanear":
            if not state["scanning"]:
                state["scanning"] = True
                threading.Thread(target=scan, args=(self.roots,), daemon=True).start()
        elif path == "/api/carpeta":
            return self.send(200, json.dumps({"aviso": add_folder()}).encode())
        elif path.startswith("/api/abrir/"):
            rec = library["files"].get(path.rsplit("/", 1)[1])
            if rec:
                reveal(rec["path"])
        self.send(200, b"{}")


# ---------------------------------------------------------------- arranque ---

def ask_folders():
    folders = []
    try:
        if sys.platform == "darwin":  # una sola; las demás, con el botón «Añadir carpeta»
            d = pick_folder()
            return [d] if d else []
        import tkinter
        from tkinter import filedialog, messagebox
        win = tkinter.Tk()
        win.withdraw()
        while True:
            d = filedialog.askdirectory(title="Elige una carpeta con fotos")
            if d:
                folders.append(os.path.normpath(d))
            if not d or not messagebox.askyesno("Visor de fotos", "¿Añadir otra carpeta?"):
                break
        win.destroy()
    except Exception:
        d = input("Ruta de la carpeta de fotos (puedes arrastrarla aquí): ").strip()
        if sys.platform == "win32":
            d = d.strip('"')
        elif not os.path.isdir(d) and d:
            d = " ".join(shlex.split(d))  # quita comillas y barras al arrastrar
        if d:
            folders.append(os.path.abspath(os.path.expanduser(d)))
    return folders


def main():
    ap = argparse.ArgumentParser(description="Visor de fotos por años")
    ap.add_argument("carpetas", nargs="*", help="carpetas de fotos (se recuerdan)")
    ap.add_argument("--elegir", action="store_true", help="volver a elegir carpetas")
    ap.add_argument("--sin-navegador", action="store_true")
    args = ap.parse_args()

    DATA_DIR.mkdir(parents=True, exist_ok=True)
    url = f"http://127.0.0.1:{PORT}/"
    roots = [os.path.abspath(c) for c in args.carpetas]
    if not roots and not args.elegir and CONFIG.exists():
        roots = json.loads(CONFIG.read_text(encoding="utf-8"))["carpetas"]
    if not roots:
        roots = ask_folders()
    if not roots:
        sys.exit("No se eligió ninguna carpeta.")
    CONFIG.write_text(json.dumps({"carpetas": roots}), encoding="utf-8")

    Handler.roots = roots
    ThreadingHTTPServer.allow_reuse_address = sys.platform != "win32"
    try:
        server = ThreadingHTTPServer(("127.0.0.1", PORT), Handler)
    except OSError:
        sys.exit(f"El visor ya está abierto ({url}). Cierra la otra ventana primero.")

    threading.Thread(target=start, args=(roots,), daemon=True).start()

    print(f"Visor de fotos en {url}\nCierra esta ventana para salir.")
    if not args.sin_navegador:
        webbrowser.open(url)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
