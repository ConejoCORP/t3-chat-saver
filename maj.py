"""Mise à jour depuis les releases GitHub, sans compte ni identifiant.

- appli installée ou dézippée : les fichiers sont remplacés, l'ancienne version est gardée à côté ;
- dossier cloné avec Git : « git pull ».
"""
import hashlib
import io
import json
import logging
import os
import re
import shutil
import subprocess
import threading
import time
import urllib.error
import urllib.request
import winreg
import zipfile
from pathlib import Path

DEPOT = "ConejoCORP/t3-chat-saver"
API = "https://api.github.com"
ZIP = "T3-Chat-Saver.zip"
SANS_FENETRE = getattr(subprocess, "CREATE_NO_WINDOW", 0)
INTERVALLE = 6 * 3600
DESINSTALLATION = r"Software\Microsoft\Windows\CurrentVersion\Uninstall\T3ChatSaver"
log = logging.getLogger("t3-chat-saver")


class Echec(RuntimeError):
    """Message lisible, montré tel quel dans l'interface."""


def nombres(v):
    return tuple(int(n) for n in re.findall(r"\d+", v or "")[:3]) or (0,)


def ouvrir(url, secret=None, donnees=None, type_=None, methode=None):
    entetes = {"User-Agent": "T3-Chat-Saver", "Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28"}
    if secret:
        entetes["Authorization"] = f"Bearer {secret}"
    if type_:
        entetes["Content-Type"] = type_
    return urllib.request.urlopen(urllib.request.Request(url, data=donnees, headers=entetes, method=methode), timeout=60)


def derniere_version():
    try:
        with ouvrir(f"{API}/repos/{DEPOT}/releases/latest") as r:
            return json.load(r)
    except urllib.error.HTTPError as e:
        raise Echec("Aucune version publiée" if e.code == 404 else f"GitHub a répondu {e.code}, réessaie plus tard") from e
    except (OSError, ValueError) as e:
        raise Echec("Pas de connexion à GitHub") from e


def telecharger(release):
    fichier = next((a for a in release.get("assets") or [] if a.get("name") == ZIP), None)
    if not fichier:
        raise Echec("Cette version ne contient pas le fichier de l'appli")
    try:
        with ouvrir(fichier["browser_download_url"]) as r:
            contenu = r.read()
    except OSError as e:
        raise Echec(f"Téléchargement interrompu ({e})") from e
    empreinte = fichier.get("digest") or ""
    if len(contenu) != fichier.get("size") or (
            empreinte.startswith("sha256:") and hashlib.sha256(contenu).hexdigest() != empreinte[7:]):
        raise Echec("Fichier téléchargé incomplet")
    return contenu


def remplacer(racine, contenu):
    """Remplace les fichiers de l'appli. En cas de souci, remet l'ancienne version."""
    racine = Path(racine).resolve()
    ancien = racine / "donnees" / "version-precedente"
    try:
        with zipfile.ZipFile(io.BytesIO(contenu)) as z:
            fichiers = {i.filename: z.read(i) for i in z.infolist() if not i.is_dir()}
    except zipfile.BadZipFile as e:
        raise Echec("Fichier téléchargé illisible") from e
    for nom, texte in fichiers.items():
        cible = (racine / nom).resolve()
        if not cible.is_relative_to(racine) or cible.relative_to(racine).parts[0] in (
                "donnees", "conversations", "python", "config.json", ".git"):
            raise Echec(f"Fichier inattendu dans la mise à jour : {nom}")
        if nom.endswith(".py"):
            try:
                compile(texte, nom, "exec")
            except (SyntaxError, ValueError) as e:
                raise Echec("La nouvelle version est abîmée") from e
    if "t3save.py" not in fichiers:
        raise Echec("La nouvelle version est incomplète")

    shutil.rmtree(ancien, ignore_errors=True)
    faits = []
    try:
        for nom, texte in fichiers.items():
            cible, garde = racine / nom, ancien / nom
            if cible.exists():
                garde.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(cible, garde)
            cible.parent.mkdir(parents=True, exist_ok=True)
            faits.append((cible, garde))
            tmp = cible.with_name(cible.name + ".nouveau")
            tmp.write_bytes(texte)
            os.replace(tmp, cible)
    except OSError as e:
        for cible, garde in faits:
            if garde.exists():
                shutil.copy2(garde, cible)
        raise Echec(f"Un fichier n'a pas pu être remplacé ({e.strerror}), l'ancienne version est gardée") from e


def noter_version(racine, version):
    """Version affichée par Windows dans « Applications installées », si c'est bien cette copie."""
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, DESINSTALLATION, 0, winreg.KEY_READ | winreg.KEY_SET_VALUE) as cle:
            if Path(winreg.QueryValueEx(cle, "InstallLocation")[0]) == Path(racine):
                winreg.SetValueEx(cle, "DisplayVersion", 0, winreg.REG_SZ, version)
    except OSError:
        pass


def tirer(racine):
    """Dossier cloné avec Git : on avance la branche, sans jamais toucher à des modifications locales."""
    env = dict(os.environ, GCM_INTERACTIVE="never", GIT_TERMINAL_PROMPT="0")
    r = subprocess.run(["git", "pull", "--ff-only"], cwd=racine, capture_output=True, text=True, timeout=120, env=env,
                       creationflags=SANS_FENETRE)
    if r.returncode:
        log.warning("git pull : %s", r.stderr)
        raise Echec("Ce dossier contient des modifications locales : fais « git pull » à la main")


class MisesAJour:
    def __init__(self, racine, version, lire, ecrire, redemarrer):
        self.racine, self.version = Path(racine), version
        self.lire, self.ecrire, self.redemarrer = lire, ecrire, redemarrer
        self.info = self.release = None
        self.message, self.cherche = "", None  # dernière recherche réussie
        self.verrou = threading.Lock()

    def surveiller(self, arret, prevenir):
        """Au lancement, puis toutes les 6 heures : l'appli peut rester ouverte des semaines."""
        annoncee = None
        while not arret.is_set():
            if self.lire("maj_auto") is not False:
                self.verifier()
                if self.info and self.lire("maj_installer"):
                    self.installer()
            info = self.info
            if info and not info["en_cours"] and info["version"] != annoncee:
                annoncee = info["version"]
                prevenir(f"La version {annoncee} est disponible. Ouvre-moi pour l'installer.")
            arret.wait(INTERVALLE)

    def verifier(self, manuel=False):
        with self.verrou:
            try:
                release = derniere_version()
            except Echec as e:
                log.info("mise à jour : %s", e)
                self.message = str(e) if manuel else self.message
                return
            self.cherche = time.time()
            etiquette = (release.get("tag_name") or "").lstrip("v")
            if nombres(etiquette) > nombres(self.version) and (manuel or etiquette != self.lire("version_ignoree")):
                self.release = release
                self.info = {"version": etiquette, "notes": release.get("body") or "", "en_cours": False, "erreur": ""}
                self.message = ""
            else:
                self.info = self.release = None
                self.message = "Tu as la dernière version" if manuel else ""

    def ignorer(self):
        if self.info:
            self.ecrire("version_ignoree", self.info["version"])
            self.info = self.release = None

    def installer(self):
        with self.verrou:
            if not self.info or self.info["en_cours"]:
                return
            self.info.update(en_cours=True, erreur="")
            try:
                if (self.racine / ".git").exists():
                    tirer(self.racine)
                else:
                    remplacer(self.racine, telecharger(self.release))
                    noter_version(self.racine, self.info["version"])
            except Exception as e:
                log.exception("mise à jour")
                self.info.update(en_cours=False, erreur=str(e) if isinstance(e, Echec) else f"Échec : {e}")
                return
        self.redemarrer()
