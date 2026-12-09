"""Gera pgstac_browser-<versão>.zip, pronto para Complementos › Instalar a partir do ZIP.

Uso:  python build_zip.py
"""
import configparser
import pathlib
import zipfile

ROOT = pathlib.Path(__file__).resolve().parent
PLUGIN = ROOT / "pgstac_browser"

meta = configparser.ConfigParser()
meta.read(PLUGIN / "metadata.txt", encoding="utf-8")
version = meta["general"]["version"]
out = ROOT / ("pgstac_browser-%s.zip" % version)

with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as zf:
    for path in sorted(PLUGIN.rglob("*")):
        if path.is_file() and "__pycache__" not in path.parts and path.suffix != ".pyc":
            zf.write(path, path.relative_to(ROOT).as_posix())

print("Gerado:", out.name)
