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
