import io
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.request
from pathlib import Path
from unittest import mock

from PIL import Image, ImageDraw

ROOT = Path(__file__).resolve().parent.parent
URL = "http://127.0.0.1:8765"


def photo(path, date, color):
    path.parent.mkdir(parents=True, exist_ok=True)
    im = Image.new("RGB", (600, 400), color)
    ImageDraw.Draw(im).ellipse((100, 50, 400, 350), fill=(250, 250, 250))
    exif = Image.Exif()
    exif[272] = "Camara de prueba"
    exif.get_ifd(0x8769)[36867] = date
    im.save(path, "JPEG", exif=exif)


def get(route):
    with urllib.request.urlopen(URL + route, timeout=5) as r:
        return json.load(r)


def recycle_bin_items(path):
    """Cuántos elementos hay en la Papelera de Windows de ese disco."""
    import ctypes

    class Info(ctypes.Structure):
        _fields_ = [("cbSize", ctypes.c_ulong), ("size", ctypes.c_int64), ("items", ctypes.c_int64)]

    info = Info(cbSize=ctypes.sizeof(Info))
    ctypes.windll.shell32.SHQueryRecycleBinW(path.anchor, ctypes.byref(info))
    return info.items


class VisorTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        base = Path(self.tmp.name)
        self.photos, self.data = base / "Fotos año", base / "datos"
        photo(self.photos / "final" / "editada.jpg", "2020:03:01 10:00:00", (200, 30, 30))
        photo(self.photos / "otra" / "nombre distinto.jpg", "2020:03:01 10:00:00", (200, 30, 30))
        photo(self.photos / "final" / "segunda.jpg", "2022:07:15 18:30:00", (30, 30, 200))

    def tearDown(self):
        self.tmp.cleanup()

    def run_once(self):
        env = dict(os.environ, VISOR_DATA=str(self.data))
        proc = subprocess.Popen([sys.executable, str(ROOT / "visor.py"), str(self.photos),
                                 "--sin-navegador"], env=env, stdout=subprocess.DEVNULL)
        try:
            for _ in range(150):
                time.sleep(0.2)
                try:
                    state, shots = get("/api/estado"), get("/api/fotos")
                except OSError:
                    continue
                if not state["scanning"]:
                    with urllib.request.urlopen(URL + "/favicon.ico", timeout=5) as r:
                        self.assertEqual(r.read(4), b"\x00\x00\x01\x00")
                    detail = [get("/api/foto/" + s["id"]) for s in shots]
                    return shots, detail
            self.fail("el visor no terminó de leer las fotos")
        finally:
            proc.terminate()
            proc.wait()

    def test_agrupa_versiones_y_reutiliza_lo_calculado(self):
        shots, detail = self.run_once()
        self.assertEqual([s["year"] for s in shots], ["2020", "2022"])
        self.assertEqual([len(d["files"]) for d in detail], [2, 1])

        saved = self.data / "resultado.json"
        before = saved.stat().st_mtime_ns
        self.assertEqual(self.run_once()[0], shots)
        self.assertEqual(saved.stat().st_mtime_ns, before, "no debe recalcular sin cambios")

        (self.photos / "final" / "segunda.jpg").unlink()
        self.assertEqual(len(self.run_once()[0]), 1)

    def test_muestra_avances_durante_la_lectura(self):
        sys.path.insert(0, str(ROOT))
        import visor
        self.data.mkdir()
        with mock.patch.multiple(visor, DB=self.data / "i.sqlite", RESULT=self.data / "r.json",
                                 THUMBS=self.data / "m", PARTIAL_EVERY=0):
            before = visor.state["version"]
            visor.scan([str(self.photos)])
        self.assertGreater(visor.state["version"] - before, 1)

    def test_no_admite_carpetas_repetidas(self):
        sys.path.insert(0, str(ROOT))
        import visor
        a = os.path.abspath("fotos")
        sub_a, b = os.path.join(a, "2020"), os.path.abspath("otras")
        self.assertIsNone(visor.add_root([a], a))
        self.assertIsNone(visor.add_root([a], sub_a))
        self.assertEqual(visor.add_root([a], b), [a, b])
        self.assertEqual(visor.add_root([sub_a, b], a), [b, a])

    def test_salta_las_carpetas_de_programas(self):
        sys.path.insert(0, str(ROOT))
        import visor
        (self.photos / "lib.dll").write_bytes(b"MZ")  # la carpeta elegida cuenta igual
        prog = self.photos / "programas" / "Editor"
        photo(prog / "iconos" / "icono.jpg", "2020:03:01 10:00:00", (0, 0, 0))
        (prog / "editor.dll").write_bytes(b"MZ")
        photo(self.photos / "Editor.app" / "Contents" / "Resources" / "icono.jpg", "2020:03:01 10:00:00", (0, 0, 0))
        (self.photos / "movil").mkdir()
        (self.photos / "movil" / "app.apk").write_bytes(b"PK")  # copias del móvil sí
        photo(self.photos / "movil" / "foto.jpg", "2021:01:01 10:00:00", (0, 90, 0))
        found = sorted(os.path.relpath(p, self.photos) for p, _, _ in visor.walk([str(self.photos)]))
        self.assertEqual(found, sorted(os.path.join(*x) for x in [
            ("final", "editada.jpg"), ("final", "segunda.jpg"), ("otra", "nombre distinto.jpg"),
            ("movil", "foto.jpg")]))

    def test_lee_archivos_cortados_raros_o_que_no_son_fotos(self):
        sys.path.insert(0, str(ROOT))
        import visor
        src = self.photos / "final" / "editada.jpg"
        d = self.photos / "raros"
        d.mkdir()
        whole = src.read_bytes()
        (d / "cortada.jpg").write_bytes(whole[:len(whole) * 2 // 3])
        (d / "es_jpg.arw").write_bytes(whole)
        (d / "video.jpg").write_bytes(b"\0\0\0\x18ftypqt  " + b"\0" * 100)
        (d / "vacia.jpg").write_bytes(b"")
        (d / "lista.jpg").write_bytes(b'<?xml version="1.0"?><plist></plist>')
        (d / "rota.png").write_bytes(b"\xff" * 100)
        thumb = io.BytesIO()
        Image.new("RGB", (160, 100), (10, 120, 200)).save(thumb, "JPEG")
        block = b"\0" * 28 + thumb.getvalue()
        block += b"\0" * (len(block) % 2)
        res = b"8BIM" + (1036).to_bytes(2, "big") + b"\0\0" + len(block).to_bytes(4, "big") + block
        head = b"8BPS\0\1" + b"\0" * 6 + (3).to_bytes(2, "big") + (2000).to_bytes(4, "big") \
            + (3000).to_bytes(4, "big") + (16).to_bytes(2, "big") + (3).to_bytes(2, "big")
        (d / "capas16.psd").write_bytes(head + b"\0" * 4 + len(res).to_bytes(4, "big") + res + b"\0" * 6)

        with mock.patch.multiple(visor, THUMBS=self.data / "m", VIEWS=self.data / "v"):
            got = {n: visor.read_file(str(d / n), 0, 0) for n in os.listdir(d)}
            for n in ("cortada.jpg", "es_jpg.arw", "capas16.psd"):
                self.assertEqual((got[n]["error"], got[n]["nofoto"]), ("", ""), n)
                self.assertTrue(visor.make_view(got[n]).exists(), n)
            self.assertEqual((got["cortada.jpg"]["w"], got["es_jpg.arw"]["w"]), (600, 600))
            self.assertEqual((got["capas16.psd"]["w"], got["capas16.psd"]["h"]), (3000, 2000))
        self.assertEqual({n: r["nofoto"] for n, r in got.items() if r["nofoto"]},
                         {"video.jpg": "vídeo", "vacia.jpg": "vacío", "lista.jpg": "texto"})
        self.assertTrue(got["rota.png"]["error"])
        shots = visor.build_shots(list(got.values()), [str(d)])
        self.assertEqual(sum(s["n"] for s in shots), 4, "los que no son fotos no se muestran")

    def test_avisa_de_carpetas_de_raw_sin_editar(self):
        sys.path.insert(0, str(ROOT))
        import visor
        edited, raws, session = (os.path.abspath(x) for x in ("jpg", "boda", "viaje"))

        def shot(sid, folder, *files):
            files = [{"id": sid + n, "name": n, "path": os.path.join(d, n), "raw": n.endswith(".cr2")}
                     for d, n in files]
            jpg = sum(1 for f in files if not f["raw"])
            return {"id": sid, "jpg": jpg, "raw": len(files) - jpg, "folder": folder, "files": files}

        visor.show_library([
            shot("1", edited, (edited, "a.jpg"), (raws, "a.cr2")),  # boda: un RAW editado
            shot("2", raws, (raws, "b.cr2")),
            shot("3", session, (session, "c.cr2")),  # viaje: ninguno editado
        ])
        got = {s["id"]: s.get("sin_editar") for s in json.loads(visor.library["list"])}
        self.assertEqual(got, {"1": None, "2": False, "3": True})

    def test_envia_a_la_papelera_los_raw_sin_jpg_de_una_carpeta(self):
        sys.path.insert(0, str(ROOT))
        import visor
        with tempfile.TemporaryDirectory(dir=Path.home()) as tmp:
            a, b = os.path.join(tmp, "sesion"), os.path.join(tmp, "copia")
            recs = {}

            def f(folder, name):
                p = os.path.join(folder, name)
                os.makedirs(folder, exist_ok=True)
                Path(p).write_bytes(name.encode() * 100)
                st = os.stat(p)
                recs[name] = {"id": visor.file_id(p), "path": p, "size": st.st_size, "mtime": int(st.st_mtime),
                              "raw": name.endswith(".cr2"), "name": name, "w": 0, "h": 0}
                return recs[name]

            def shot(*files):
                jpg = sum(1 for x in files if not x["raw"])
                return {"id": files[0]["id"], "jpg": jpg, "raw": len(files) - jpg, "files": list(files),
                        "folder": os.path.dirname(files[0]["path"]), "n": len(files), "w": 0, "h": 0}

            uno, copia, dos = f(a, "uno.cr2"), f(b, "uno-copia.cr2"), f(a, "dos.cr2")
            edit_raw, edit_jpg = f(a, "tres.cr2"), f(a, "tres.jpg")
            with mock.patch.multiple(visor, DB=Path(tmp) / "i.sqlite", RESULT=Path(tmp) / "r.json"):
                visor.library["files"] = {r["id"]: r for r in recs.values()}
                visor.show_library([shot(uno, copia), shot(dos), shot(edit_jpg, edit_raw)])
                roots = [tmp]
                self.assertIn("ha cambiado", visor.trash_folder(a, 3, roots)["aviso"])
                self.assertTrue(os.path.exists(uno["path"]))
                before = recycle_bin_items(Path(a)) if sys.platform == "win32" else 0
                res = visor.trash_folder(a, 2, roots)
                if sys.platform == "win32":  # en la Papelera, no borrado del todo
                    self.assertEqual(recycle_bin_items(Path(a)), before + 2)
                left = {s["id"]: s for s in visor.library["shots"].values()}
            self.assertEqual((res["aviso"], res["enviados"]), ("", 2))
            self.assertFalse(os.path.exists(uno["path"]) or os.path.exists(dos["path"]))
            for x in (copia, edit_raw, edit_jpg):  # la copia en otra carpeta y la foto editada, intactas
                self.assertTrue(os.path.exists(x["path"]), x["name"])
            self.assertEqual(sorted(x["name"] for s in left.values() for x in s["files"]),
                             ["tres.cr2", "tres.jpg", "uno-copia.cr2"])

    def test_envia_una_version_a_la_papelera(self):
        sys.path.insert(0, str(ROOT))
        import visor
        # dentro del HOME: en Linux /tmp no suele tener Papelera
        with tempfile.TemporaryDirectory(dir=Path.home()) as tmp:
            base = Path(tmp)
            keep, drop = base / "f" / "a.jpg", base / "f" / "b.jpg"
            photo(keep, "2020:03:01 10:00:00", (200, 30, 30))
            photo(drop, "2020:03:01 10:00:00", (200, 30, 30))
            with mock.patch.multiple(visor, DB=base / "i.sqlite", RESULT=base / "r.json", THUMBS=base / "m"):
                visor.scan([str(base / "f")])
                fid = visor.file_id(str(drop))
                self.assertIn("No encuentro", visor.trash("0" * 16, [str(base / "f")])["aviso"])
                before = recycle_bin_items(drop) if sys.platform == "win32" else 0
                res = visor.trash(fid, [str(base / "f")])
                if sys.platform == "win32":  # en la Papelera, no borrado del todo
                    self.assertEqual(recycle_bin_items(drop), before + 1)
            self.assertEqual(res["aviso"], "")
            self.assertEqual(res["foto"]["n"], 1)
            self.assertFalse(drop.exists())
            self.assertTrue(keep.exists())


if __name__ == "__main__":
    unittest.main()
