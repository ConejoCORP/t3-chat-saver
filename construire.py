"""Construit dans dist/ le zip des mises à jour et l'installateur Windows (appli + petit Python, sans rien télécharger)."""
import os
import py_compile
import shutil
import subprocess
import sys
import tempfile
import zipfile
from pathlib import Path

import maj

RACINE = Path(__file__).resolve().parent
DIST = RACINE / "dist"
INSTALLATEUR = "T3-Chat-Saver-Setup.exe"
FICHIERS = ["t3save.py", "claude.py", "transfert.py", "journal.py", "commun.py", "horloge.py", "maj.py", "interface.html", "inter.woff2", "licences/Inter-OFL.txt",
            "icone.ico", "icone.png", "README.md", "CHANGELOG.md", "outils/raccourci.ps1"]

# Python réduit à ce dont l'appli se sert, pris dans l'installation de python.org.
V = f"{sys.version_info.major}{sys.version_info.minor}"
BASE = ["python.exe", "pythonw.exe", "python3.dll", f"python{V}.dll", "vcruntime140.dll", "vcruntime140_1.dll", "LICENSE.txt"]
MODULES = ["_ctypes.pyd", "libffi-8.dll", "_socket.pyd", "select.pyd", "_sqlite3.pyd", "sqlite3.dll", "_ssl.pyd", "libssl-3.dll",
           "libcrypto-3.dll", "_hashlib.pyd", "unicodedata.pyd", "_bz2.pyd", "_lzma.pyd", "_queue.pyd", "_wmi.pyd"]
INUTILES = {"test", "idlelib", "tkinter", "turtledemo", "ensurepip", "site-packages", "__pycache__", "pydoc_data", "venv", "unittest",
            "asyncio", "multiprocessing", "concurrent", "curses", "dbm", "wsgiref", "xmlrpc", "_pyrepl"}

MANIFESTE = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<assembly xmlns="urn:schemas-microsoft-com:asm.v1" manifestVersion="1.0">
  <trustInfo xmlns="urn:schemas-microsoft-com:asm.v3"><security><requestedPrivileges>
    <requestedExecutionLevel level="asInvoker" uiAccess="false"/></requestedPrivileges></security></trustInfo>
  <application xmlns="urn:schemas-microsoft-com:asm.v3"><windowsSettings>
    <dpiAware xmlns="http://schemas.microsoft.com/SMI/2005/WindowsSettings">true</dpiAware></windowsSettings></application>
  <compatibility xmlns="urn:schemas-microsoft-com:compatibility.v1"><application>
    <supportedOS Id="{8e0f7a12-bfb3-4fe8-b9a5-48fd50a15a9a}"/></application></compatibility>
</assembly>"""


def ajouter_python(z, tmp):
    source = Path(sys.base_prefix)
    for nom in BASE:
        z.write(source / nom, f"python/{nom}")
    for nom in MODULES:
        z.write(source / "DLLs" / nom, f"python/{nom}")
    bibliotheque = tmp / "lib.zip"
    with zipfile.ZipFile(bibliotheque, "w", zipfile.ZIP_DEFLATED) as lib:
        for f in sorted((source / "Lib").rglob("*.py")):
            nom = f.relative_to(source / "Lib")
            if INUTILES.isdisjoint(nom.parts):
                pyc = py_compile.compile(str(f), str(tmp / "x.pyc"), dfile=nom.as_posix(),
                                         invalidation_mode=py_compile.PycInvalidationMode.UNCHECKED_HASH)
                lib.write(pyc, nom.with_suffix(".pyc").as_posix())
    z.write(bibliotheque, f"python/python{V}.zip", zipfile.ZIP_STORED)
    z.writestr(f"python/python{V}._pth", f"python{V}.zip\n.\n..\n")


def construire(version):
    DIST.mkdir(exist_ok=True)
    paquet, installateur = DIST / maj.ZIP, DIST / INSTALLATEUR
    with zipfile.ZipFile(paquet, "w", zipfile.ZIP_DEFLATED) as z:
        for nom in FICHIERS:
            z.write(RACINE / nom, nom)
    with tempfile.TemporaryDirectory() as t:
        tmp = Path(t)
        shutil.copyfile(paquet, tmp / "contenu.zip")
        with zipfile.ZipFile(tmp / "contenu.zip", "a", zipfile.ZIP_DEFLATED) as z:
            ajouter_python(z, tmp)
        (tmp / "setup.cs").write_text((RACINE / "outils" / "installateur.cs").read_text("utf-8").replace("@VERSION@", version), "utf-8")
        (tmp / "setup.manifest").write_text(MANIFESTE, "utf-8")
        net = Path(os.environ["WINDIR"]) / "Microsoft.NET" / "Framework64" / "v4.0.30319"
        refs = ["System.dll", "System.Core.dll", "System.Drawing.dll", "System.Windows.Forms.dll", "System.IO.Compression.dll",
                "System.IO.Compression.FileSystem.dll", "System.Web.Extensions.dll", "Microsoft.CSharp.dll"]
        r = subprocess.run([str(net / "csc.exe"), "/nologo", "/target:winexe", "/platform:anycpu", "/optimize", "/codepage:65001", "/utf8output",
                            f"/out:{installateur}", f"/win32icon:{RACINE / 'icone.ico'}", f"/win32manifest:{tmp / 'setup.manifest'}",
                            f"/resource:{tmp / 'contenu.zip'},contenu.zip", f"/resource:{RACINE / 'icone.png'},icone.png",
                            *(f"/reference:{x}" for x in refs), str(tmp / "setup.cs")],
                           capture_output=True, text=True, encoding="utf-8")
        if r.returncode:
            raise SystemExit(r.stdout + r.stderr)
    return [paquet, installateur]


if __name__ == "__main__":
    for f in construire(sys.argv[1] if len(sys.argv) > 1 else "0.0.0"):
        print(f, f"{f.stat().st_size / 1e6:.1f} Mo")
