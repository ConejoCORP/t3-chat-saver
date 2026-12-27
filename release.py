"""Publie une version sur GitHub (même principe que Claude Pilot).

    python release.py 1.0.1

1. met la version dans t3save.py, lance les tests et construit dist/ (zip des mises à jour et installateur)
2. commit + tag v1.0.1 + push
3. crée la release avec les deux fichiers et la section « ## 1.0.1 » de CHANGELOG.md

Les applis installées la proposent ensuite toutes seules, avec ces notes.
"""
import json
import os
import re
import subprocess
import sys
import urllib.parse
from pathlib import Path

import maj
from construire import construire

RACINE = Path(__file__).resolve().parent


def jeton():
    """Connexion GitHub de Git sur ce PC : lue à la volée, jamais enregistrée ni affichée."""
    env = dict(os.environ, GCM_INTERACTIVE="never", GIT_TERMINAL_PROMPT="0")
    r = subprocess.run(["git", "credential", "fill"], input="protocol=https\nhost=github.com\n\n", capture_output=True, text=True, env=env)
    for ligne in r.stdout.splitlines():
        if ligne.startswith("password="):
            return ligne.removeprefix("password=")
    raise SystemExit("Pas connecté à GitHub : git credential-manager github login")


def git(*args):
    return subprocess.run(["git", *args], cwd=RACINE, check=True, capture_output=True, text=True, encoding="utf-8").stdout.strip()


def notes(version):
    m = re.search(rf"^## {re.escape(version)}\s*$(.*?)(?=^## |\Z)", (RACINE / "CHANGELOG.md").read_text("utf-8"), re.M | re.S)
    if not m or not m.group(1).strip():
        raise SystemExit(f"Ajoute d'abord une section « ## {version} » dans CHANGELOG.md")
    return m.group(1).strip()


def main():
    if len(sys.argv) != 2 or not re.fullmatch(r"\d+\.\d+\.\d+", sys.argv[1]):
        raise SystemExit("Usage : python release.py X.Y.Z")
    version = sys.argv[1]
    texte = notes(version)
    if git("branch", "--show-current") != "main":
        raise SystemExit("Place-toi sur la branche main")
    if git("tag", "--list", f"v{version}"):
        raise SystemExit(f"La version {version} existe déjà")
    source = RACINE / "t3save.py"
    source.write_text(re.sub(r'^VERSION = "[^"]*"', f'VERSION = "{version}"', source.read_text("utf-8"), count=1, flags=re.M),
                      "utf-8", newline="\n")
    subprocess.run([sys.executable, "-m", "unittest", "-q"], cwd=RACINE, check=True)
    fichiers = construire(version)
    git("add", "-A")
    if git("status", "--porcelain"):
        git("commit", "-m", f"Version {version}")
    git("tag", f"v{version}")
    git("push", "--atomic", "origin", "main", f"v{version}")

    secret = jeton()
    corps = {"tag_name": f"v{version}", "name": f"T3 Chat Saver {version}", "body": texte, "draft": True}
    with maj.ouvrir(f"{maj.API}/repos/{maj.DEPOT}/releases", secret, donnees=json.dumps(corps).encode(), type_="application/json") as r:
        release = json.load(r)
    for f in fichiers:
        envoi = release["upload_url"].split("{")[0] + "?name=" + urllib.parse.quote(f.name)
        maj.ouvrir(envoi, secret, donnees=f.read_bytes(), type_="application/octet-stream").close()
    # Visible seulement une fois les fichiers joints : aucune appli ne voit une version incomplète.
    with maj.ouvrir(release["url"], secret, donnees=b'{"draft": false}', type_="application/json", methode="PATCH") as r:
        print("Publiée :", json.load(r)["html_url"])


if __name__ == "__main__":
    main()
