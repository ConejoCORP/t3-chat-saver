"""T3 Chat Saver : capture en continu les conversations de T3 Code et de Claude Desktop.

- lit la base de T3 (~/.t3/userdata/statev2.sqlite) et les sessions de Claude (claude.py) en LECTURE SEULE ;
- garde sa propre archive (donnees/archive.sqlite), car les deux finissent par effacer leur historique ;
- écrit un dossier lisible par conversation (conversations/) ;
- sert l'interface sur http://127.0.0.1:<port> et copie les dossiers là où tu veux (NAS, cloud, disque).

Aucune dépendance : Python 3.11+ suffit.
"""
import argparse
import hashlib
import json
import logging
import math
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import urllib.parse
import urllib.request
import webbrowser
from contextlib import closing, contextmanager
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import claude
import horloge
import journal
import maj
import transfert
from commun import duree, en_texte, heure, local, nombre, resume, secondes, sortie_outil

ICI = Path(__file__).resolve().parent
T3 = Path.home() / ".t3" / "userdata"
VERSION = "1.9.0"  # modifié par release.py
MARQUE = "t3-chat-saver"
TITRE = "T3 Chat Saver"
PROJ = "orchestration_v2_projection_"
COTES = {"t3": "T3 Code", "claude": "Claude Desktop"}
# réglage -> (valeur de départ, valeurs possibles)
REGLAGES = {"maj_auto": (True, (True, False)), "maj_installer": (False, (True, False)), "reduire": (True, (True, False)),
            "prevenir": ("echec", ("jamais", "echec", "toujours"))}
log = logging.getLogger(MARQUE)

# genre d'entité -> (table T3, colonne id, colonne du fil)
TABLES = {
    "fil": ("threads", "thread_id", "thread_id"),
    "element": ("turn_items", "turn_item_id", "thread_id"),
    "message": ("messages", "message_id", "thread_id"),
    "tour": ("runs", "run_id", "thread_id"),
    "tour_agent": ("provider_turns", "provider_turn_id", "thread_id"),
    "sous_agent": ("subagents", "subagent_id", "thread_id"),
    "plan": ("plans", "plan_id", "thread_id"),
    "demande": ("runtime_requests", "runtime_request_id", "thread_id"),
    "passage": ("context_handoffs", "context_handoff_id", "thread_id"),
    "fil_agent": ("provider_threads", "provider_thread_id", "thread_id"),
    "transfert": ("context_transfers", "context_transfer_id", "source_thread_id"),
}
EVENEMENTS = {
    "turn-item": "element", "message": "message", "run": "tour", "subagent": "sous_agent",
    "plan": "plan", "runtime-request": "demande", "context-handoff": "passage",
}
CONTENU = ("output", "text", "prompt", "result", "summary", "markdown", "input",
           "diffStr", "oldStr", "newStr")
OMISSIONS = ("outputExpired", "outputOmitted", "textOmitted", "promptOmitted", "resultOmitted")
ACTIFS = {"preparing", "starting", "running", "waiting", "queued", "pending"}


# ---------------------------------------------------------------- utilitaires

def maintenant():
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def nom_fichier(texte, maxi=60):
    texte = re.sub(r'[<>:"/\\|?*\x00-\x1f]', " ", texte or "")
    texte = re.sub(r"\s+", " ", texte).strip()[:maxi].strip(" .")
    return texte or "Sans titre"


def court(ident):
    """Identifiant court et stable d'un fil."""
    if re.match(r"^[0-9a-f]{8}-", ident):
        return ident[:8]
    return hashlib.sha1(ident.encode()).hexdigest()[:8]


# -------------------------------------------------------------------- archive

class Archive:
    def __init__(self, dossier):
        dossier.mkdir(parents=True, exist_ok=True)
        self.chemin = dossier / "archive.sqlite"
        with closing(self.ouvrir()) as c, c:
            c.execute("pragma journal_mode=wal")
            c.execute("""create table if not exists entites(
                genre text, id text, fil text, rev integer, supprime integer default 0,
                json text, maj text, primary key(genre, id))""")
            c.execute("create index if not exists i_suivi on entites(fil, genre, rev, maj)")  # la liste se lit sans ouvrir les contenus
            c.execute("drop index if exists i_fil")
            c.execute("create table if not exists meta(cle text primary key, valeur text)")

    def ouvrir(self, partagee=False):
        c = sqlite3.connect(self.chemin, timeout=120, check_same_thread=not partagee)
        c.row_factory = sqlite3.Row
        return c


def lire_meta(c, cle, defaut=None):
    r = c.execute("select valeur from meta where cle=?", (cle,)).fetchone()
    return json.loads(r[0]) if r else defaut


def ecrire_meta(c, cle, valeur):
    c.execute("insert or replace into meta values(?,?)", (cle, json.dumps(valeur, ensure_ascii=False)))


def fusionner(ancien, nouveau):
    """Prend la nouvelle version sans jamais perdre un contenu que T3 a vidé depuis."""
    if not ancien:
        return nouveau
    res = dict(nouveau)
    for cle in CONTENU:
        vide = res.get(cle) in (None, "")
        expire = cle == "output" and (nouveau.get("outputExpired") or nouveau.get("outputOmitted")) \
            and not (ancien.get("outputExpired") or ancien.get("outputOmitted"))
        if (vide or expire) and ancien.get(cle) not in (None, ""):
            res[cle] = ancien[cle]
            for drapeau in OMISSIONS:
                if drapeau.startswith(cle) and drapeau not in ancien:
                    res.pop(drapeau, None)
    return res


def cote_actif(c, cote):
    """T3 est archivé d'office, Claude seulement si on l'a demandé."""
    return lire_meta(c, "actif:" + cote, cote == "t3")


# -------------------------------------------------------------------- capture

def limites_reglees(reglage, nom=""):
    """Dans les réglages d'une entrée, seulement les nombres dont le nom parle de contexte ou de compactage."""
    if isinstance(reglage, dict):
        if isinstance(reglage.get("name"), str) and "value" in reglage:  # variable d'environnement
            return limites_reglees(reglage["value"], reglage["name"])
        return {k: v for cle, x in reglage.items() for k, v in limites_reglees(x, cle).items()}
    if isinstance(reglage, list):
        return {k: v for x in reglage for k, v in limites_reglees(x, nom).items()}
    if re.search(r"context|compact", nom, re.I) and not isinstance(reglage, bool) and re.fullmatch(r"\d{1,9}", str(reglage)):
        return {nom: int(reglage)}
    return {}


class Capture:
    """Recopie T3 et Claude dans l'archive, par petits incréments."""

    SUIVIS = {"title": "Titre", "runtimeMode": "Permissions", "interactionMode": "Mode",
              "branch": "Branche", "worktreePath": "Dossier de travail"}

    def __init__(self, archive, source, sessions=journal.SESSIONS, fiches=None, codex=journal.CODEX):
        self.archive, self.source = archive, source
        self.sessions, self.presse = journal.Sessions(sessions, codex, source.parent), False
        self.desktop = claude.Desktop(sessions, archive.chemin.parent / "images", fiches)
        self.complet, self.date_reglages = True, None
        self.erreurs = {}
        self.derniere = None

    @property
    def erreur(self):
        return " ; ".join(f"{COTES[k]} : {e}" for k, e in self.erreurs.items() if e) or None

    def present(self, cote):
        return self.source.exists() if cote == "t3" else self.desktop.present()

    def _poser(self, c, genre, ident, fil, donnees, supprime=0):
        r = c.execute("select json, supprime from entites where genre=? and id=?", (genre, ident)).fetchone()
        if r:
            donnees = fusionner(json.loads(r["json"]), donnees)
        texte = json.dumps(donnees, ensure_ascii=False, sort_keys=True)
        if r and r["json"] == texte and r["supprime"] == supprime:
            return False
        self.rev += 1
        c.execute("insert or replace into entites values(?,?,?,?,?,?,?)",
                  (genre, ident, fil, self.rev, supprime, texte, donnees.get("updatedAt")))
        return True

    def _entrees(self, c):
        """Nom et limites de contexte des entrées de T3 (« Claude 2 »…). Rien d'autre n'est lu : ces réglages peuvent contenir des clés."""
        try:
            chemin = self.source.parent / "settings.json"
            date = chemin.stat().st_mtime
            if date == self.date_reglages:
                return
            reglages = json.loads(chemin.read_text("utf-8-sig")).get("providerInstances") or {}
            for ident, d in reglages.items():
                self._poser(c, "entree", ident, "", {"nom": d.get("displayName"), "limites": limites_reglees(d)})
            self.date_reglages = date
        except (OSError, ValueError, AttributeError) as e:
            log.info("réglages de T3 illisibles : %r", e)

    def _fil(self, c, donnees, quand, seq):
        """Note les changements de titre, de mode, etc. avant de mettre le fil à jour."""
        r = c.execute("select json from entites where genre='fil' and id=?", (donnees["id"],)).fetchone()
        if r and seq:
            avant = json.loads(r[0])
            for cle, nom in self.SUIVIS.items():
                if cle in donnees and avant.get(cle) != donnees[cle]:
                    self._poser(c, "historique", f"{seq}:{cle}", donnees["id"], {
                        "quand": quand, "champ": nom, "avant": avant.get(cle), "apres": donnees[cle]})
        self._poser(c, "fil", donnees["id"], donnees["id"], donnees)

    def passer(self):
        """Une passe sur chaque côté activé. Une panne d'un côté n'arrête pas l'autre."""
        touches, force = set(), self.presse
        for cote, lire in (("t3", self._t3), ("claude", lambda: self._claude(force))):
            with closing(self.archive.ouvrir()) as c:
                actif = cote_actif(c, cote)
            erreur = None
            if actif and self.present(cote):
                try:
                    touches |= lire()
                except Exception as e:  # la capture doit survivre à tout
                    erreur = f"{type(e).__name__} : {e}"
                    if self.erreurs.get(cote) != erreur:
                        log.exception("passe de capture échouée (%s)", cote)
            self.erreurs[cote] = erreur
        self.presse, self.derniere = False, maintenant()
        return touches

    def _claude(self, force, copie=None):
        with closing(self.archive.ouvrir()) as c:
            @contextmanager
            def transaction():
                with c:
                    self.rev = avant = lire_meta(c, "rev", 0)
                    yield lambda *a: self._poser(c, *a)
                    if self.rev != avant:
                        ecrire_meta(c, "rev", self.rev)

            def ecrire(cle, valeur, dans=None):
                if dans:
                    return ecrire_meta(dans, cle, valeur)
                with c:
                    ecrire_meta(c, cle, valeur)
            return (copie or self.desktop).passer(c, transaction, lambda cle: lire_meta(c, cle), ecrire,
                                                  0 if copie else lire_meta(c, "depuis:claude", 0), force)

    def reimporter(self, cote):
        """Va chercher aussi ce qui existait avant l'activation."""
        if cote == "t3":
            self.complet = True
        else:
            with closing(self.archive.ouvrir()) as c, c:
                ecrire_meta(c, "depuis:claude", 0)
        self.presse = True

    def importer(self, copie, avance):
        """Range dans l'archive la copie faite sur un autre ordi (transfert.py). Relancer ne crée pas de doublon.
        Un côté coupé n'est pas importé."""
        pc = json.loads((copie / "pc.json").read_text("utf-8"))["pc"]
        with closing(self.archive.ouvrir()) as c:
            actifs = {k for k in COTES if cote_actif(c, k)}
        if "t3" in actifs and (copie / "t3.sqlite").exists():
            avance("Import des conversations T3")
            with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as t:  # lire une base à travers le réseau serait très lent
                base = shutil.copyfile(copie / "t3.sqlite", Path(t) / "t3.sqlite")
                with closing(transfert.lire_seule(base)) as s, closing(self.archive.ouvrir()) as c, c:
                    fin = s.execute("select max(sequence) from orchestration_events").fetchone()[0] or 0
                    self._recopier(s, c, 0, fin, pc)
            if (copie / "attachments").is_dir():
                joints = self.archive.chemin.parent / "attachments"
                joints.mkdir(exist_ok=True)
                deja = {f.name for f in joints.iterdir()}
                for f in (copie / "attachments").iterdir():
                    if f.is_file() and f.name not in deja:
                        shutil.copyfile(f, joints / f.name)
            sessions, total = journal.Sessions(copie / "projects", copie / "codex", copie), 0
            while True:  # par petits lots, pour ne pas bloquer l'archive pendant toute la lecture
                with closing(self.archive.ouvrir()) as c, c:
                    self._ecouter(c, sessions)
                total = max(total, len(sessions.reste))
                if not sessions.reste:
                    break
                avance(f"Lecture des mesures : {100 * (total - len(sessions.reste)) // total} %")
        if "claude" not in actifs:
            return
        fiches = json.loads((copie / "fiches.json").read_text("utf-8")) if (copie / "fiches.json").exists() else []
        lecteur = claude.Desktop(copie / "projects", self.desktop.images, fiches, pc)
        while True:
            self._claude(True, lecteur)
            avance(f"Import des sessions Claude : {sum(not e.get('ignore', True) for e in lecteur.etats.values())}")
            if not lecteur.reste:
                return

    def occupe(self, cote):
        return self.presse or (self.complet or self.sessions.reste if cote == "t3" else self.desktop.reste)

    def _t3(self):
        with closing(transfert.lire_seule(self.source)) as s, closing(self.archive.ouvrir()) as c:
            curseur = lire_meta(c, "curseur", 0)
            fin = s.execute("select max(sequence) from orchestration_events").fetchone()[0] or 0
            if fin < curseur:  # base T3 recréée
                curseur, self.complet = 0, True
            touches = set()
            if fin != curseur or self.complet:
                with c:
                    touches = self._recopier(s, c, curseur, fin)
            with c:
                touches |= self._ecouter(c)
        self.complet = False
        return touches

    def _recopier(self, s, c, curseur, fin, pc=None):
        """Recopie depuis la base `s` de T3 : celle de ce PC, ou la copie venue de l'ordi `pc`."""
        complet = self.complet or bool(pc)
        self.rev = lire_meta(c, "rev", 0)
        touches, elements = set(), {}
        connus = {r["id"] for r, d in entites(c, "fil") if not d.get("logiciel")}
        if connus and not pc and not lire_meta(c, "imports:t3"):  # archive d'avant la 1.2 : sa date de création dit ce qui la précède
            creation = datetime.fromtimestamp(self.archive.chemin.stat().st_ctime, timezone.utc).isoformat(timespec="milliseconds")
            marques = {r["fil"] for r, _ in entites(c, "import")}
            for r, d in entites(c, "fil"):
                if r["id"] not in marques and (d.get("createdAt") or "") < creation:
                    self._poser(c, "import", "import:" + r["id"], r["id"], {"quand": creation.replace("+00:00", "Z")})
        if not pc:
            self._entrees(c)
            ecrire_meta(c, "imports:t3", True)
        requete = """select sequence, aggregate_kind, stream_id, event_type, occurred_at, payload_json
                     from orchestration_events where sequence>? and sequence<=? order by sequence"""
        for seq, agregat, flux, type_, quand, brut in s.execute(requete, (curseur, fin)):
            if agregat != "thread":
                continue
            touches.add(flux)
            famille = type_.split(".")[0]
            try:
                d = json.loads(brut)
            except ValueError:
                continue
            if not isinstance(d, dict) or not d.get("id"):
                continue
            if famille == "thread" and "lineage" in d:
                if not (pc and d["id"] in connus):  # réimport : rejouer l'historique inventerait des changements
                    self._fil(c, d, quand, f"{pc}:{seq}" if pc else seq)
            elif famille in EVENEMENTS and d.get("threadId"):
                self._poser(c, EVENEMENTS[famille], d["id"], d["threadId"], d)
                if famille == "turn-item":
                    elements.setdefault(d["threadId"], set()).add(d["id"])

        # Les projections de T3 font foi : on relit l'état actuel des fils touchés.
        fils = [r[0] for r in s.execute(f"select thread_id from {PROJ}threads")] if complet else touches
        for fil in fils:
            present = s.execute(f"select 1 from {PROJ}threads where thread_id=?", (fil,)).fetchone()
            for genre, (table, col_id, col_fil) in TABLES.items():
                sql = f"select {col_id}, payload_json from {PROJ}{table} where {col_fil}=?"
                try:
                    if genre == "element" and not complet:
                        lignes = []
                        for i in elements.get(fil, ()):
                            lignes += s.execute(sql + f" and {col_id}=?", (fil, i)).fetchall()
                    else:
                        lignes = s.execute(sql, (fil,)).fetchall()
                except sqlite3.OperationalError as e:
                    if "no such" not in str(e):
                        raise
                    log.warning("table T3 ignorée (%s) : %s", table, e)
                    continue
                for ident, brut in lignes:
                    d = json.loads(brut)
                    if genre == "fil" and ident not in connus and (pc or journal.en_retard(d.get("createdAt"))):
                        self._poser(c, "import", "import:" + ident, ident, {"quand": maintenant(), "pc": pc})
                    self._poser(c, genre, ident, fil, d)
            if present:
                self._marquer_retires(s, c, fil)
        for (p, titre, racine) in s.execute("select project_id, title, workspace_root from projection_projects"):
            self._poser(c, "projet", p, "", {"titre": titre, "dossier": racine})
        ecrire_meta(c, "rev", self.rev)
        if not pc:
            ecrire_meta(c, "curseur", fin)
        return set(fils) | touches

    def _ecouter(self, c, copie=None):
        """Mesures que T3 ne garde pas, prises dans les journaux de session de Claude, Codex et Antigravity."""
        self.rev, avant = lire_meta(c, "rev", 0), lire_meta(c, "rev", 0)
        touches = (copie or self.sessions).passer(
            lambda genre: [d for _, d in entites(c, genre)], lambda cle: lire_meta(c, cle),
            lambda cle, v: ecrire_meta(c, cle, v), lambda *a: self._poser(c, *a), self.presse or bool(copie), 3)
        if self.rev != avant:
            ecrire_meta(c, "rev", self.rev)
        return touches

    def _marquer_retires(self, s, c, fil):
        """Un élément annulé dans T3 (retour en arrière) reste dans l'archive, signalé comme tel."""
        vivants = {r[0] for r in s.execute(f"select turn_item_id from {PROJ}turn_items where thread_id=?", (fil,))}
        for r in c.execute("select id, supprime from entites where fil=? and genre='element'", (fil,)).fetchall():
            etat = 0 if r["id"] in vivants else 1
            if etat != r["supprime"]:
                self.rev += 1
                c.execute("update entites set supprime=?, rev=? where genre='element' and id=?",
                          (etat, self.rev, r["id"]))


# ------------------------------------------------------- lecture de l'archive

def entites(c, genre, fil=None):
    sql, args = "select id, fil, rev, supprime, json from entites where genre=?", [genre]
    if fil is not None:
        sql += " and fil=?"
        args.append(fil)
    return [(r, json.loads(r["json"])) for r in c.execute(sql, args)]


def modele(sel):
    if not sel:
        return ""
    reglages = {o.get("id"): o.get("value") for o in sel.get("options") or [] if isinstance(o, dict)}
    effort = next((reglages.pop(k) for k in ("effort", "reasoningEffort", "thought_level") if reglages.get(k)), None)
    options = [f"effort {effort}" if effort else "effort non précisé"] \
        + [k if v is True else f"{k} : {v}" for k, v in reglages.items() if v not in (None, False, "", "default")]
    return f"{sel.get('instanceId', '?')} · {sel.get('model', '?')} ({', '.join(options)})"


def conversations(c):
    """Conversations principales, chacune avec ses sous-agents."""
    projets = {r["id"]: "Sans projet" if d["titre"] == "No project" else d["titre"] for r, d in entites(c, "projet")}
    fils = {r["id"]: d for r, d in entites(c, "fil")}
    actifs = {r["fil"] for r, d in entites(c, "tour") if d.get("status") in ACTIFS}
    imports = {r["fil"]: d for r, d in entites(c, "import")}
    suivis = {cote for cote in COTES if cote_actif(c, cote)}
    stats = {r[0]: (r[1], r[2], r[3]) for r in c.execute(
        """select fil, max(rev), sum(genre='element'), max(case when genre in ('element', 'message') then maj end)
           from entites where fil<>'' group by fil""")}

    def racine(i):
        vus = set()
        while i not in vus:
            vus.add(i)
            ligne = fils[i].get("lineage") or {}
            parent = ligne.get("parentThreadId")
            if ligne.get("relationshipToParent") != "subagent" or parent not in fils:
                break
            i = parent
        return i

    res = {}
    for i, d in fils.items():
        rev, nb, maj = stats.get(i, (0, 0, None))
        info = {"id": i, "titre": d.get("title") or "Sans titre", "projet": projets.get(d.get("projectId"), "Sans projet"),
                "projet_id": d.get("projectId") or "",
                "modele": modele(d.get("modelSelection")), "cree": d.get("createdAt"), "maj": maj or d.get("updatedAt"),
                "cote": d.get("logiciel") or "t3", "importe": (imports.get(i) or {}).get("quand"), "pc": (imports.get(i) or {}).get("pc"),
                "actif": i in actifs and not d.get("deletedAt") and (d.get("logiciel") or "t3") in suivis and not (imports.get(i) or {}).get("pc"), "nb": nb or 0, "rev": rev,
                "supprime": bool(d.get("deletedAt")), "archive": bool(d.get("archivedAt"))}
        res[i] = info
    racines = {}
    for i, info in res.items():
        r = racine(i)
        if r == i:
            racines.setdefault(i, info).setdefault("sous", [])
        else:
            racines.setdefault(r, res[r]).setdefault("sous", []).append(info)
    for conv in racines.values():
        conv["sous"].sort(key=lambda x: x["cree"] or "")
        conv["rev_totale"] = max([conv["rev"]] + [x["rev"] for x in conv["sous"]])
        conv["derniere"] = max([conv["maj"] or ""] + [x["maj"] or "" for x in conv["sous"]])
        conv["base"] = COTES[conv["cote"]]  # un dossier par logiciel
        conv["dossier"] = f"{nom_fichier(conv['projet'])}/{heure(conv['cree'], '%Y-%m-%d')} {nom_fichier(conv['titre'])} ({court(conv['id'])})"
        envoi = lire_meta(c, "envoi:" + conv["id"])
        conv["envoi"] = envoi and {"date": envoi["date"], "a_jour": envoi["rev"] >= conv["rev_totale"] and envoi.get("forme") == Documents.FORMAT}
    return sorted(racines.values(), key=lambda x: x["derniere"], reverse=True)


def normaliser(d):
    """Élément T3 -> forme commune à l'interface et aux documents."""
    t = d.get("type") or "?"
    e = {"genre": "systeme", "titre": d.get("title") or t, "texte": "", "sections": [], "lien": None}

    def section(nom, contenu):
        contenu = en_texte(contenu)
        if contenu.strip():
            e["sections"].append([nom, contenu])

    if t == "user_message":
        agent = d.get("createdBy") == "agent"
        e.update(genre="utilisateur", titre="Consigne de l'agent principal" if agent else "Toi", texte=d.get("text") or "")
        if d.get("inputIntent") in ("steer", "promoted_queued_to_steer"):
            e["titre"] += " (en cours de route)"
        noms = [a.get("name") or a.get("id") or "fichier" for a in d.get("attachments") or [] if isinstance(a, dict)]
        if noms:
            section("Pièces jointes", "\n".join(noms))
    elif t == "assistant_message":
        e.update(genre="agent", titre="Agent", texte=d.get("text") or "")
    elif t == "reasoning":
        e.update(genre="reflexion", titre="Réflexion", texte=d.get("text") or "")
    elif t == "command_execution":
        commande = d.get("input") or ""
        e.update(genre="commande", titre=d.get("description") or commande.strip().split("\n")[0][:160] or "Commande")
        section("Commande", commande)
        section("Sortie", d.get("output"))
        if d.get("exitCode") not in (None, 0):
            e["titre"] += f" (code {d['exitCode']})"
    elif t == "dynamic_tool":
        nom, entree = d.get("toolName") or "outil", d.get("input")
        if nom.endswith("send_to_user") and isinstance(entree, dict) and isinstance(entree.get("message"), str):
            e.update(genre="agent", titre="Agent (message envoyé)", texte=entree["message"])
        else:
            joli = nom.replace("mcp__", "").replace("__", " · ")
            e.update(genre="outil", titre=d.get("title") or joli)
            if joli.split(" ")[0] not in e["titre"]:
                e["titre"] = f"{joli} : {e['titre']}"
            section("Entrée", entree)
            section("Sortie", sortie_outil(d.get("output")))
    elif t == "file_change":
        e.update(genre="fichier", titre=d.get("fileName") or "Fichier modifié")
        if d.get("additions") is not None or d.get("deletions") is not None:
            e["titre"] += f"  +{d.get('additions') or 0} −{d.get('deletions') or 0}"
        section("Différences", d.get("diffStr"))
        section("Erreur", d.get("erreur"))
        if not d.get("diffStr"):
            section("Avant", d.get("oldStr"))
            section("Après", d.get("newStr"))
        if len(d.get("changes") or []) > 1:
            section("Fichiers", "\n".join(f"{x.get('operation')} {x.get('path')}" for x in d["changes"]))
    elif t in ("file_search", "web_search"):
        motifs = d.get("pattern") or " | ".join(d.get("patterns") or [])
        e.update(genre="outil", titre=("Recherche web : " if t == "web_search" else "Recherche : ") + motifs)
        section("Résultats", "\n".join(
            " ".join(str(x[k]) for k in ("title", "url", "fileName", "line", "snippet", "preview") if x.get(k))
            for x in d.get("results") or []))
    elif t == "subagent":
        e.update(genre="sousagent", titre=d.get("title") or "Sous-agent", lien=d.get("childThreadId"),
                 texte=f"Lancé sur **{modele(d.get('modelSelection')) or d.get('providerInstanceId') or d.get('driver')}**")
        section("Consigne", d.get("prompt"))
        section("Résultat", d.get("result"))
    elif t == "compaction":
        e.update(genre="compactage", titre="Contexte compacté", contexte=d.get("beforeTokenCount") or 0)
        if d.get("beforeTokenCount") or d.get("afterTokenCount"):
            e["titre"] += f" : {nombre(d.get('beforeTokenCount'))} → {nombre(d.get('afterTokenCount'))} jetons"
        e["texte"] = d.get("summary") or ""
        section("Résumé gardé", d.get("resumeGarde"))
    elif t == "handoff":
        avant = ", ".join(modele(m) for m in d.get("fromModelSelections") or []) \
            or ", ".join(d.get("fromProviderInstanceIds") or [])
        apres = " · ".join(x for x in (d.get("toProviderInstanceId"), d.get("toModel")) if x)
        e.update(genre="changement", titre=f"Passage de relais : {avant} → {apres}", texte=d.get("summary") or "")
    elif t in ("fork", "thread_created"):
        e.update(genre="changement", lien=d.get("targetThreadId"),
                 titre="Conversation dupliquée" if t == "fork" else "Nouvelle conversation créée par l'agent")
    elif t in ("proposed_plan", "todo_list"):
        e.update(genre="plan", titre="Plan proposé" if t == "proposed_plan" else "Liste de tâches")
        coche = {"completed": "[x]", "running": "[~]"}
        etapes = "\n".join(f"- {coche.get(x.get('status'), '[ ]')} {x.get('text')}" for x in d.get("steps") or [])
        e["texte"] = "\n\n".join(x for x in (d.get("markdown"), d.get("explanation"), etapes) if x)
    elif t == "user_input_request":
        e.update(genre="question", titre="Question posée")
        e["texte"] = "\n\n".join(
            f"**{q.get('question')}**\n" + "\n".join(
                f"- {o.get('label')} : {o.get('description')}" for o in q.get("options") or [])
            for q in d.get("questions") or [])
        section("Réponse", d.get("questionAnswer"))
    elif t == "approval_request":
        e.update(genre="question", titre=f"Autorisation demandée ({d.get('requestKind') or '?'})",
                 texte="\n\n".join(x for x in (d.get("prompt"), d.get("reason")) if x))
    elif t == "notification":
        e.update(genre="systeme", titre=d.get("summary") or "Notification")
        section("Détail", d.get("detail"))
    elif t == "error":
        echec = d.get("failure") or {}
        e.update(genre="erreur", titre=f"Erreur ({echec.get('class', '?')})", texte=echec.get("message") or "")
    elif t in ("system_notice", "run_interrupt_request", "run_interrupt_result"):
        e.update(genre="erreur" if d.get("level") == "error" else "systeme", titre=d.get("message") or t)
    elif t == "checkpoint":
        fichiers = d.get("files") or []
        e.update(genre="etape", titre="Point de sauvegarde" + (f" : {len(fichiers)} fichier(s)" if fichiers else ""))
        section("Fichiers", "\n".join(
            f"{f.get('kind')} {f.get('path')}  +{f.get('additions')} −{f.get('deletions')}" for f in fichiers))
    else:  # type inconnu (nouvelle version de T3) : on garde tout
        section("Données brutes", d)
    e["echec"] = d.get("status") == "failed" or bool(d.get("outputIndicatesFailure")) \
        or d.get("exitCode") not in (None, 0) or e["genre"] == "erreur"
    if t == "command_execution" and d.get("input"):
        e["action"] = "commande : " + " ".join(d["input"].split())
    elif t == "dynamic_tool" and isinstance(d.get("input"), dict):
        cible = d["input"].get("file_path") or d["input"].get("path")
        e["action"] = f"{d.get('toolName')} : {cible}" if cible else None
    if d.get("outputExpired"):
        e["titre"] += " (sortie déjà effacée par T3 avant la capture)"
    return e


RENVOYE = ("Sortie", "Résultats", "Résultat")
COUPEE = "[Earlier output truncated]"  # T3 n'a gardé que la fin


def appliquer_recus(c, fil, natifs):
    """Ce que l'IA a vraiment reçu de chaque action. Codex rend parfois plusieurs actions d'un coup : si le tout a été coupé,
    la part de chacune est estimée d'après sa taille."""
    affiche = lambda e: sum(len(t) for n, t in e["sections"] if n in RENVOYE)
    for r, d in entites(c, "recu", fil):
        e, ensemble = natifs.get(r["id"]), d.get("ensemble")
        if not e:
            continue
        e.update(recu=d["caracteres"], medias=d.get("medias"))
        if ensemble:
            total = sum(affiche(natifs[i]) for i in ensemble if i in natifs)
            e.update(recu=round(affiche(e) * min(1, d["caracteres"] / total)) if total else 0, ensemble=len(ensemble))


def deroule(c, fil, bruts=None):
    """Tous les éléments d'un fil, dans l'ordre chronologique. `bruts` reçoit les données d'origine."""
    lignes, vus, natifs = [], set(), {}
    resumes = [(r["rev"], d) for r, d in entites(c, "resume", fil)]
    sorties = [d["texte"] for _, d in entites(c, "sortie", fil)]
    for r, d in entites(c, "element", fil):
        quand, garde = d.get("startedAt") or d.get("updatedAt") or "", None
        if d.get("type") == "compaction" and resumes and not d.get("summary"):
            ecart = lambda x: abs(secondes(d.get("completedAt") or quand, x[1]["quand"]) or 0)
            garde = min(resumes, key=ecart)
            garde = garde if ecart(garde) < 120 else None
            if garde and not d.get("beforeTokenCount") and not d.get("afterTokenCount"):
                d = {**d, "beforeTokenCount": garde[1].get("avant"), "afterTokenCount": garde[1].get("apres")}
        elif sorties and isinstance(d.get("output"), str) and d["output"].startswith(COUPEE):
            fin = d["output"][len(COUPEE):].strip()[-400:]
            entieres = {x for x in sorties if x.rstrip().endswith(fin)}
            if fin and len(entieres) == 1:
                d = {**d, "output": entieres.pop()}
        e = normaliser(d)
        e.update(id=r["id"], rev=r["rev"], quand=quand, statut=d.get("status"), retire=bool(r["supprime"]),
                 imbrique=bool(d.get("parentItemId")), tri=(quand, d.get("ordinal") or 0))
        if d.get("startedAt") and d.get("completedAt"):
            e["duree"] = secondes(d["startedAt"], d["completedAt"])
        natifs[(d.get("nativeItemRef") or {}).get("nativeId")] = e
        if garde:
            e["sections"].append(["Résumé gardé", garde[1]["texte"]])
            e.update(rev=max(e["rev"], garde[0]), chiffre=garde[1].get("chiffre"))
        if bruts is not None:
            bruts[r["id"]] = d
        lignes.append(e)
        vus.add(d.get("messageId"))
        vus.add(urllib.parse.unquote(r["id"].removeprefix("turn-item:message:")))

    appliquer_recus(c, fil, natifs)
    for r, d in entites(c, "annonce", fil):
        lignes.append({"id": "s:" + r["id"], "rev": r["rev"], "quand": d["quand"], "genre": "systeme", "titre": "Message automatique reçu par l'agent",
                       "texte": d["texte"], "sections": [], "lien": None, "statut": None, "retire": False, "imbrique": False,
                       "tri": (d["quand"], -1)})

    # Messages en file d'attente, pas encore transformés en éléments.
    for r, d in entites(c, "message", fil):
        if r["id"] not in vus and d.get("text"):
            lignes.append({"id": "m:" + r["id"], "rev": r["rev"], "quand": d.get("createdAt") or "",
                           "genre": "utilisateur" if d.get("role") == "user" else "agent",
                           "titre": "Message en attente" if d.get("role") == "user" else "Agent",
                           "texte": d["text"], "sections": [], "lien": None, "statut": None, "retire": False,
                           "imbrique": False, "tri": (d.get("createdAt") or "", -1)})

    # Changements d'agent ou de modèle, déduits d'un tour à l'autre.
    precedent = None
    for r, d in sorted(entites(c, "tour", fil), key=lambda x: x[1].get("ordinal") or 0):
        actuel = modele(d.get("modelSelection"))
        if actuel and actuel != precedent:
            quand = d.get("requestedAt") or ""
            lignes.append({"id": "a:" + r["id"], "rev": r["rev"], "quand": quand, "genre": "changement",
                           "titre": f"Changement d'agent : {precedent} → {actuel}" if precedent else f"Agent : {actuel}",
                           "texte": "", "sections": [], "lien": None, "statut": None, "retire": False,
                           "imbrique": False, "tri": (quand, -2)})
        precedent = actuel or precedent
    for r, d in entites(c, "historique", fil):
        lignes.append({"id": "h:" + r["id"], "rev": r["rev"], "quand": d["quand"], "genre": "systeme",
                       "titre": f"{d['champ']} : {d['avant'] or 'aucun'} → {d['apres'] or 'aucun'}", "texte": "",
                       "sections": [], "lien": None, "statut": None, "retire": False, "imbrique": False,
                       "tri": (d["quand"], -1)})
    lignes.sort(key=lambda x: x["tri"])
    return lignes


def jetons(c, fil):
    """Total du fil. Quand T3 n'a pas compté un tour (interrompu, en cours), on additionne les appels de l'agent."""
    appels, tours = [d for _, d in entites(c, "appel", fil)], [d for _, d in entites(c, "tour_agent", fil)]
    if tours:
        usages = [journal.usage_tour(d) or journal.usage_appels(appels, d.get("startedAt"), journal.fin_reelle(d, appels)) for d in tours]
    else:
        usages = [journal.usage_appels(appels)]
    lus, relus, ecrits = (sum(u[k] for u in usages if u) for k in range(3))
    return {"entree": lus + relus, "sortie": ecrits, "cache": relus}


# ------------------------------------------------------------------ documents

def poids(e):
    """Caractères renvoyés à l'agent par cette étape."""
    if e.get("recu") is not None:
        return e["recu"]
    return sum(len(t) for n, t in e["sections"] if n in RENVOYE)


def mesurer(c, fil):
    tours = [d for _, d in entites(c, "tour", fil)]
    actif = 0
    for d in tours:
        a, b = local(d.get("startedAt")), local(d.get("completedAt"))
        if a and b:
            actif += (b - a).total_seconds()
    en_cours = next((d.get("startedAt") for d in tours if d.get("status") in ACTIFS), None)
    effort = journal.efforts([d for _, d in entites(c, "appel", fil)])
    if not effort:  # côté Claude avant la 1.6 : le réglage du tour y vient déjà du journal de l'agent
        lus = [o["value"] for d in tours for o in d["modelSelection"]["options"]] if tours and all(
            (d.get("modelSelection") or {}).get("instanceId") == "Claude" for d in tours) else []
        effort = ", ".join(dict.fromkeys(lus))
    return {"tours": len(tours), "actif": actif, "en_cours_depuis": en_cours, "jetons": jetons(c, fil), "effort": effort,
            "contexte": journal.contexte([d for _, d in entites(c, "tour_agent", fil)], [d for _, d in entites(c, "fil_agent", fil)]), "entrees": sorted({
                (d.get("modelSelection") or {}).get("instanceId") or "" for d in tours} - {""})}


IMPORTEE = "**Conversation importée depuis un autre ordi ("  # relu à l'arrivée par `tenue_ailleurs` : ne pas changer


def avertir(conv):
    """Prévient qu'une conversation a été réimportée. Vide si tout a été pris en direct."""
    if not conv["importe"]:
        return ""
    if conv["pc"]:
        return (f"{IMPORTEE}{conv['pc']}) le {heure(conv['importe'], '%d/%m/%Y à %H:%M')}.** Rien n'a été pris en "
                f"direct : c'est une relecture après coup de ce que {COTES[conv['cote']]} avait gardé là-bas. Il peut manquer des sorties, des messages "
                "supprimés, des changements de réglages ou des mesures, et les chemins de fichiers sont ceux de l'autre ordi.")
    suite = "La suite a été prise en direct." if (conv["derniere"] or "") > conv["importe"] else "Rien n'a été pris en direct."
    return (f"**Conversation réimportée le {heure(conv['importe'], '%d/%m/%Y à %H:%M')}.** Ce qui s'est passé avant n'a pas été suivi en direct : "
            f"c'est une relecture après coup de ce que {COTES[conv['cote']]} avait gardé. Il peut manquer des sorties, des messages supprimés, "
            f"des changements de réglages ou des mesures. {suite}")


def bilan(conv, fils, noms, mesures, entrees):
    """Page d'entrée de l'export, pensée pour une IA chargée d'optimiser la façon de travailler."""
    tous = [e for i in noms for e in fils[i]]
    infos = [conv] + conv["sous"]
    en_cours = [x["titre"] for x in infos if x["actif"]]
    l = [f"# Bilan : {conv['titre']}", "",
         f"Export d'une conversation avec un agent de code ({COTES[conv['cote']]}), fait pour repérer ce qui peut être optimisé : "
         "temps perdu, contexte gaspillé, erreurs, travail refait, consignes mal comprises.", "",
         *([avertir(conv) + " N'interprète donc pas une absence d'information comme une absence d'action.", ""] if conv["importe"] else []),
         "## Comment lire ce dossier", "",
         "1. Ce fichier : les chiffres et les points à regarder. Ce sont des mesures, pas des conclusions.",
         "2. `journal.md` : une ligne par action (lecture, recherche, commande, compactage, jetons), tous fils mélangés, "
         "avec l'heure, la durée et la taille. `journal.jsonl` : le même, à filtrer par script.",
         "3. `conversation.md` : le déroulé complet du fil principal, dans l'ordre.",
         "4. `sous-agents/` : un déroulé par sous-agent.",
         "5. `sorties/` : le texte entier des sorties trop longues pour le déroulé. À ouvrir au besoin.",
         "6. `donnees-brutes.jsonl` : tout ce qui a été enregistré. Volumineux, à interroger par recherche plutôt qu'à lire.",
         "", "Chaque étape a un repère : `P-012` est la 12e du fil principal, `S2-005` la 5e du sous-agent 2. "
         "Cherche `[P-012]` pour la retrouver, et cite ces repères dans ton analyse. Les heures sont locales.", ""]
    if en_cours:
        l += [f"**Attention, export pris en cours de route** : {', '.join(en_cours)} travaillait encore.", ""]

    l += ["## Vue d'ensemble", "", f"- Projet : {conv['projet']}",
          f"- Du {heure(conv['cree'], '%d/%m/%Y %H:%M')} au {heure(conv['derniere'], '%d/%m/%Y %H:%M')}", "",
          "| Fil | Fichier | Agent et effort demandés | Effort réel | Tours | Temps actif (tours finis) | Étapes | Échecs | Compactages "
          "| Contexte le plus plein | Contexte max | Jetons lus | dont cache | Jetons écrits |",
          "|---|---|---|---|---|---|---|---|---|---|---|---|---|---|"]
    for n, x in enumerate(infos):
        m, es, j = mesures[x["id"]], fils[x["id"]], mesures[x["id"]]["jetons"]
        plein = max([m["contexte"]["plein"]] + [e.get("contexte") or 0 for e in es])
        chiffres = [nombre(plein) if plein else "non fourni", journal.limites(m["contexte"]) or "non fourni"]
        chiffres += [nombre(j[k]) if j["entree"] or j["sortie"] else "non fourni" for k in ("entree", "cache", "sortie")]
        l.append(f"| {'S%d' % n if n else 'P'} {resume(x['titre'], 70)} | `{noms[x['id']]}` | {x['modele']} | {m['effort'] or 'non mesuré'} | {m['tours']} | {duree(m['actif'])} "
                 f"| {len(es)} | {sum(bool(e.get('echec')) for e in es)} | {sum(e['genre'] == 'compactage' for e in es)} "
                 f"| {' | '.join(chiffres)} |")
    l += ["", "« Effort réel » : l'effort que l'agent a noté lui-même à chaque réponse, dans son propre journal (détail dans `journal.md`). "
          "C'est lui qui fait foi. « Non mesuré » : ce journal n'a pas pu être lu, on ne connaît que l'effort demandé, noté à côté du modèle.", "",
          "« Contexte max » : la taille maximale du contexte selon T3, en jetons, et le seuil où il est compacté tout seul quand T3 le note. "
          "« Contexte le plus plein » : le plus grand contexte mesuré à la fin d'un tour ou juste avant un compactage. "
          "Des compactages répétés vers la même taille montrent la vraie limite, même si le maximum annoncé est plus haut.", ""]
    for ident in sorted({i for m in mesures.values() for i in m["entrees"]} & set(entrees)):
        d = entrees[ident]
        if d.get("nom") or d.get("limites"):
            l.append(f"- Entrée `{ident}` de T3" + (f" : « {d['nom']} »" if d.get("nom") else "")
                     + "".join(f", {k} réglé à {nombre(v)}" for k, v in (d.get("limites") or {}).items()))
    if l[-1]:
        l.append("")

    def liste(titre, note, lignes, vide):
        l.extend([f"## {titre}", ""] + ([note, ""] if note and lignes else []) + (lignes or [vide]) + [""])

    liste("Demandes de l'utilisateur", "Une demande qui corrige la précédente signale souvent une consigne mal comprise.",
          [f"- [{e['ref']}] {heure(e['quand'])} : {resume(e['texte'], 400)}" for e in fils[conv["id"]] if e["genre"] == "utilisateur"],
          "Aucune.")
    liste("Changements d'agent et compactages",
          "Un compactage efface le détail du contexte : regarde ce que l'agent relit ou refait juste après.",
          [f"- [{e['ref']}] {heure(e['quand'])} : {e['titre']}" for e in tous if e["genre"] in ("compactage", "changement")], "Aucun.")
    liste("Échecs et erreurs", None,
          [f"- [{e['ref']}] {heure(e['quand'])} : {resume(e['titre'])}"
           + (f". Fin de la sortie : `{resume(e['sections'][-1][1][-200:], 200).replace('`', chr(39))}`" if e["sections"] else
              f" : {resume(e['texte'], 200)}" if e["texte"] else "")
           for e in tous if e.get("echec")], "Aucun.")

    lents = sorted((e for e in tous if (e.get("duree") or 0) >= 5), key=lambda e: -e["duree"])[:15]
    liste("Étapes les plus lentes", "Des étapes peuvent tourner en parallèle, ces durées ne s'additionnent donc pas.",
          [f"- [{e['ref']}] {duree(e['duree'])} : {e['genre']}, {resume(e['titre'])}" for e in lents], "Rien au-dessus de 5 secondes.")
    lourds = sorted((e for e in tous if poids(e) >= 2000), key=lambda e: -poids(e))[:15]
    liste("Sorties les plus lourdes", "Tailles en caractères (environ 4 par jeton). Elles remplissent le contexte de l'agent.",
          [f"- [{e['ref']}] {nombre(poids(e))} : {e['genre']}, {resume(e['titre'])}" for e in lourds], "Rien au-dessus de 2 000 caractères.")

    affiche = lambda e: sum(len(t) for n, t in e["sections"] if n == "Sortie")
    coupes = sorted((e for e in tous if e["genre"] == "commande" and e.get("recu") is not None and e["recu"] < affiche(e) * 0.9),
                    key=lambda e: e["recu"] - affiche(e))[:20]
    liste("Sorties coupées avant d'arriver à l'IA", "La commande a tout affiché, mais l'IA n'en a reçu qu'un extrait. "
          "Regarde si elle a dû relire la suite.",
          [f"- [{e['ref']}] {nombre(affiche(e))} caractères affichés, {nombre(e['recu'])} reçus : {resume(e['titre'])}"
           for e in coupes], "Aucune.")

    groupes = {}
    for i in noms:
        for e in fils[i]:
            if e.get("action"):
                groupes.setdefault((i, e["action"]), []).append(e)
    refaits = sorted((g for g in groupes.items() if len(g[1]) > 1), key=lambda g: -sum(map(poids, g[1])))[:20]
    liste("Actions répétées dans un même fil", "Même commande, ou même fichier ouvert plusieurs fois. "
          "C'est parfois voulu (autre passage du fichier, vérification après modification).",
          [f"- {len(es)} fois, {nombre(sum(map(poids, es)))} caractères au total : {resume(a)} "
           f"({', '.join(e['ref'] for e in es[:8])}{'…' if len(es) > 8 else ''})" for (_, a), es in refaits], "Aucune.")
    paroles = [e for e in fils[conv["id"]] if e["genre"] == "agent"]
    l += ["## Dernier message de l'agent", ""]
    l += [f"[{paroles[-1]['ref']}] {heure(paroles[-1]['quand'])}", "", paroles[-1]["texte"], ""] if paroles else ["Aucun.", ""]
    return "\n".join(l)


def ecrire_si_change(chemin, contenu):
    donnees = contenu.encode("utf-8", "replace")
    try:
        if chemin.stat().st_size == len(donnees) and chemin.read_bytes() == donnees:
            return
    except OSError:
        pass
    chemin.parent.mkdir(parents=True, exist_ok=True)
    tmp = chemin.with_name(chemin.name + ".tmp")
    tmp.write_bytes(donnees)
    os.replace(tmp, chemin)


def inventaire(base, niveau=1):
    """Dossiers de conversation déjà présents, par identifiant court. Une seule lecture, car un NAS répond lentement."""
    trouves = {}
    try:
        with os.scandir(base) as entrees:
            for e in entrees:
                if not e.is_dir():
                    continue
                if niveau > 1 and re.search(r"\([0-9a-f]{8}\)$", e.name):
                    trouves[e.name[-10:]] = Path(e.path)
                elif niveau < 3:
                    trouves.update(inventaire(e.path, niveau + 1))
    except (FileNotFoundError, PermissionError):
        pass
    return trouves


def dossier_existant(base, conv, connus=None):
    """Retrouve <logiciel>/<projet>/<conversation>, même si un nom a changé, et le range au bon endroit.
    Avant la 1.4, les conversations T3 étaient directement dans <projet>/<conversation>."""
    cible, cle = base / conv["base"] / conv["dossier"], f"({court(conv['id'])})"
    connus = inventaire(base) if connus is None else connus
    ancien = connus.get(cle)
    if ancien == cible or cible.exists() or not base.is_dir():
        return cible
    if ancien and ancien.is_dir():
        try:
            cible.parent.mkdir(parents=True, exist_ok=True)
            ancien.rename(cible)
        except OSError:
            return ancien  # un fichier est ouvert : on garde l'ancien emplacement
        try:
            ancien.parent.rmdir()  # n'efface que si le dossier du projet est vide
        except OSError:
            pass
    connus[cle] = cible
    return cible


class Documents:
    LIGNES_MAX, CARS_MAX = 40, 4000
    FORMAT = 5  # à augmenter quand les documents changent de forme : ils sont alors tous réécrits

    def __init__(self, archive, dossier):
        self.archive, self.dossier = archive, dossier
        self.verrou, self.connus = threading.RLock(), None
        with closing(archive.ouvrir()) as c:
            faits = {r["cle"][6:]: json.loads(r["valeur"]) for r in c.execute("select cle, valeur from meta where cle like 'rendu:%'")}
        self.faits = {i: rev for i, (forme, rev) in faits.items() if forme == self.FORMAT}

    def ecrire(self, conv):
        with self.verrou:
            if self.connus is None:
                self.connus = inventaire(self.dossier)
            dossier = dossier_existant(self.dossier, conv, self.connus)
            if self.faits.get(conv["id"]) == conv["rev_totale"] and dossier.is_dir():
                return dossier
            with closing(self.archive.ouvrir()) as c:
                noms = {conv["id"]: "conversation.md"}
                for n, s in enumerate(conv["sous"], 1):
                    noms[s["id"]] = f"sous-agents/S{n} {nom_fichier(s['titre'], 50)} ({court(s['id'])}).md"
                infos, fils, mesures, bruts, lignes = [conv] + conv["sous"], {}, {}, {}, []
                for n, info in enumerate(infos):
                    fils[info["id"]] = deroule(c, info["id"], bruts)
                    mesures[info["id"]] = mesurer(c, info["id"])
                    for k, e in enumerate(fils[info["id"]], 1):
                        e["ref"] = f"{'S%d' % n if n else 'P'}-{k:03d}"
                    un = lambda genre: [d for _, d in entites(c, genre, info["id"])]
                    lignes += journal.actions(f"S{n}" if n else "P", fils[info["id"]], bruts,
                                              un("appel"), un("tour"), un("tour_agent"))
                entrees = {} if conv["pc"] else {r["id"]: d for r, d in entites(c, "entree")}
                self._journal(conv, infos, lignes, dossier)
                ecrire_si_change(dossier / "A-LIRE-EN-PREMIER.md", bilan(conv, fils, noms, mesures, entrees))
                for info in infos:
                    ecrire_si_change(dossier / noms[info["id"]],
                                     self._document(info, conv, fils[info["id"]], noms, dossier, mesures[info["id"]]["effort"]))
                brut = []
                for i in noms:
                    for r in c.execute("select genre, id, supprime, json from entites where fil=? order by rev", (i,)):
                        brut.append(json.dumps({"genre": r["genre"], "id": r["id"], "retire": bool(r["supprime"]),
                                                "donnees": json.loads(r["json"])}, ensure_ascii=False))
                ecrire_si_change(dossier / "donnees-brutes.jsonl", "\n".join(brut) + "\n")
                self._copier_annexes(c, noms, dossier)
            gardes = {(dossier / n).name for n in noms.values()}
            for f in (dossier / "sous-agents").glob("*.md"):  # sous-agent renommé
                if f.name not in gardes:
                    f.unlink(missing_ok=True)
            self.faits[conv["id"]] = conv["rev_totale"]
            with closing(self.archive.ouvrir()) as c, c:
                ecrire_meta(c, "rendu:" + conv["id"], [self.FORMAT, conv["rev_totale"]])
            return dossier

    def _journal(self, conv, infos, lignes, dossier):
        for a in lignes:
            texte = a.pop("resume", None) if a["action"] == "compactage" else None
            if texte:
                f = f"sorties/resume-{a['repere']}-{heure(a['quand'], '%H%M%S')}.md"
                ecrire_si_change(dossier / f, texte)
                a.update(resume_fichier=f, resume_caracteres=len(texte))
        chats = {f"S{n}" if n else "P": f"{x['titre']} ({x['modele']})" for n, x in enumerate(infos)}
        md, brut = journal.rediger(conv["titre"], chats, lignes, avertir(conv))
        ecrire_si_change(dossier / "journal.md", md)
        ecrire_si_change(dossier / "journal.jsonl", brut)

    def _document(self, info, conv, elements, noms, dossier, effort):
        principal = info is conv
        remonte = "" if principal else "../"
        l = [f"# {info['titre']}", ""]
        if principal:
            l += ["Déroulé complet du fil principal. Le bilan chiffré est dans `A-LIRE-EN-PREMIER.md`.", ""]
        else:
            l += [f"Déroulé complet d'un sous-agent de « {conv['titre']} » (`../conversation.md`).", ""]
        l += [f"Agent : {info['modele']}" + (f". Effort réellement utilisé : {effort}" if effort else ""), ""] + ([avertir(conv), ""] if conv["importe"] else [])
        jour = None
        for e in elements:
            j = heure(e["quand"], "%d/%m/%Y")
            if j != jour and e["quand"]:
                l += [f"## {j}", ""]
                jour = j
            etat = {"running": "en cours", "cancelled": "annulé", "interrupted": "interrompu"}.get(e["statut"])
            details = [heure(e["quand"]), e["genre"], duree(e["duree"]) if (e.get("duree") or 0) >= 1 else None,
                       "ÉCHEC" if e.get("echec") else etat, "retiré de T3" if e["retire"] else None]
            titre = "" if e["genre"] == "reflexion" else " · " + " ".join(e["titre"].split())
            l += [f"### [{e['ref']}] " + " · ".join(x for x in details if x) + titre, ""]
            if e["texte"]:
                texte = e["texte"]
                if e["genre"] in ("utilisateur", "agent", "plan"):  # ses titres ne doivent pas se mêler aux nôtres
                    texte = "\n".join("> " + x for x in texte.strip().split("\n"))
                l += [texte.strip(), ""]
            for n, (nom, contenu) in enumerate(e["sections"]):
                if nom in ("Consigne", "Résultat") and e["lien"] in noms:
                    extrait = contenu
                else:
                    extrait = "\n".join(contenu.split("\n")[:self.LIGNES_MAX])[:self.CARS_MAX]
                barriere = "`" * max(3, 1 + max((len(m) for m in re.findall(r"`+", extrait)), default=0))
                l += [f"{nom} :", barriere, extrait, barriere, ""]
                if len(extrait) < len(contenu):
                    f = f"sorties/{hashlib.sha1(e['id'].encode()).hexdigest()[:10]}-{n}.txt"
                    ecrire_si_change(dossier / f, contenu)
                    l += [f"(coupé ici, {nombre(len(contenu))} caractères en tout : `{remonte}{f}`)", ""]
            if e["lien"] in noms:
                l += [f"Déroulé du sous-agent : `{remonte}{noms[e['lien']]}`", ""]
        return "\n".join(l)

    def _copier_annexes(self, c, noms, dossier):
        """Pièces jointes et sorties complètes que l'agent a rangées dans des fichiers temporaires."""
        joints = [d for d in (T3 / "attachments", self.archive.chemin.parent / "attachments") if d.is_dir()]
        for fil in noms:
            for _, d in entites(c, "element", fil):
                sources = []
                if d.get("savedOutputPath"):
                    sources.append((Path(d["savedOutputPath"]), "sorties"))
                for a in d.get("attachments") or []:
                    if isinstance(a, dict) and a.get("fichier"):  # image envoyée à Claude, gardée à la lecture
                        sources.append((Path(a["fichier"]), "pieces-jointes"))
                        continue
                    if isinstance(a, dict) and re.fullmatch(r"[\w.-]+", str(a.get("id") or "")):
                        sources += [(p, "pieces-jointes") for j in joints for p in j.glob(f"{a['id']}*") if p.is_file()]
                for src, sous in sources:
                    cible = dossier / sous / src.name
                    try:
                        if not cible.exists() and src.stat().st_size < 100_000_000:
                            cible.parent.mkdir(parents=True, exist_ok=True)
                            shutil.copy2(src, cible)
                    except OSError as e:
                        log.info("annexe indisponible %s : %s", src, e)


# ---------------------------------------------------------------------- envoi

def lister(dossier, prefixe=""):
    """Taille et date de chaque fichier. Lu par dossier entier : sur un NAS, bien plus rapide que fichier par fichier."""
    trouves = {}
    try:
        with os.scandir(dossier) as entrees:
            for e in entrees:
                if e.is_dir():
                    trouves.update(lister(e.path, f"{prefixe}{e.name}/"))
                elif not e.name.endswith(".tmp"):
                    trouves[prefixe + e.name] = [e.stat().st_size, e.stat().st_mtime]
    except FileNotFoundError:
        pass
    return trouves


class Arret(Exception):
    """L'appli se ferme ou se met à jour : l'envoi s'arrête là et reprendra au suivant."""


def copier_dossier(source, cible, envoyes=None, arret=None):
    """Copie ce qui a changé depuis le dernier envoi (`envoyes`), ou, sans historique, ce qui diffère à l'arrivée.
    N'efface jamais rien à l'arrivée. Rend le nombre de copies et le nouvel historique."""
    ici, copies = lister(source), 0
    la_bas, marge = (lister(cible), 3) if envoyes is None else (envoyes, 0)
    for nom, (taille, date) in ici.items():
        deja = la_bas.get(nom)
        if deja and deja[0] == taille and abs(deja[1] - date) <= marge:
            continue
        if arret and arret.is_set():
            raise Arret
        dest = cible / nom
        dest.parent.mkdir(parents=True, exist_ok=True)
        tmp = dest.with_name(dest.name + ".tmp")
        shutil.copyfile(source / nom, tmp)
        os.replace(tmp, dest)
        os.utime(dest, (date, date))
        copies += 1
    return copies, ici


def tenue_ailleurs(conv, dossier):
    """Vrai si l'ordi d'où vient cette conversation l'envoie lui-même ici. Sa copie suit la conversation, la nôtre est figée."""
    if not conv["pc"]:
        return False
    try:
        with open(dossier / "A-LIRE-EN-PREMIER.md", encoding="utf-8", errors="replace") as f:
            return IMPORTEE not in f.read(5000)
    except FileNotFoundError:
        return False


def poids_dossier(dossier):
    """Place prise, en octets."""
    total = 0
    try:
        with os.scandir(dossier) as entrees:
            for e in entrees:
                total += poids_dossier(e.path) if e.is_dir(follow_symlinks=False) else e.stat(follow_symlinks=False).st_size
    except OSError:  # un fichier vient d'être remplacé
        pass
    return total


def creneau(instant, heure):
    """Dernier passage de l'heure d'envoi automatique (« HH:MM »), aujourd'hui ou hier."""
    h, m = map(int, heure.split(":"))
    c = instant.replace(hour=h, minute=m, second=0, microsecond=0)
    return (c if c <= instant else c - timedelta(days=1)).isoformat()


class Application:
    def __init__(self, opts):
        self.archive = Archive(Path(opts.donnees) / "donnees")
        choisie = self.lire("destination")  # choisie dans l'appli ; "" = plus d'envoi
        self._viser(opts.destination if choisie is None else choisie)
        self.choix = threading.Lock()
        self.capture = Capture(self.archive, Path(opts.source), getattr(opts, "sessions", None) or journal.SESSIONS,
                               getattr(opts, "fiches", None), getattr(opts, "codex", None) or journal.CODEX)
        self.documents = Documents(self.archive, Path(opts.donnees) / "conversations")
        self.envoi = {"en_cours": False, "message": "", "ok": None, "fait": 0, "total": 0}
        self.verrou_envoi = threading.Lock()
        self.arret = threading.Event()
        self.rendus, self.imports = {}, {}
        self.guet, self.verrou_liste = self.archive.ouvrir(partagee=True), threading.Lock()
        self.liste, self.vue_liste, self.numero_liste = None, None, int(time.time() * 1000)
        self.redemarrage, self.lancement = False, maintenant()
        self.heure_envoi, self.prochain_controle = self.lire("heure_envoi") or f"{getattr(opts, 'heure_envoi', 3):02d}:00", 0
        self.envoi_actif = self.lire("envoi_actif") is not False
        self.reglages = {k: depart if self.lire(k) is None else self.lire(k) for k, (depart, _) in REGLAGES.items()}
        self.lien = horloge.lien_demarrage(TITRE)
        self.prevenir, self.echec_signale = log.info, None  # remplacé par la bulle de l'icône
        self.maj = maj.MisesAJour(ICI, os.environ.get("T3SAVER_VERSION") or VERSION, self.lire, self.noter, self.redemarrer)

    def lire(self, cle):
        with closing(self.archive.ouvrir()) as c:
            return lire_meta(c, cle)

    def noter(self, cle, valeur):
        with closing(self.archive.ouvrir()) as c, c:
            ecrire_meta(c, cle, valeur)

    def regler(self, cle, valeur):
        """Change un réglage de l'onglet Paramètres. Faux si la demande n'a pas de sens."""
        if cle == "demarrage" and isinstance(valeur, bool):
            horloge.lancer_avec_windows(self.lien, ICI, valeur)
            return True
        depart, possibles = REGLAGES.get(cle, (None, ()))
        if type(valeur) is not type(depart) or valeur not in possibles:
            return False
        self.noter(cle, valeur)
        self.reglages[cle] = valeur
        return True

    def lieu(self, nom):
        """Dossiers que l'onglet Paramètres sait ouvrir."""
        chemin = {"conversations": self.documents.dossier, "envoi": self.destination,
                  "erreurs": self.archive.chemin.parent / "journal.log"}.get(nom)
        if not chemin or not chemin.exists():
            raise FileNotFoundError("Le dossier d'envoi ne répond pas" if nom == "envoi" else "Rien à ouvrir pour l'instant")
        return chemin

    def place_prise(self):
        return {"conversations": poids_dossier(self.documents.dossier), "archive": poids_dossier(self.archive.chemin.parent)}

    def signaler_envoi(self, nuit):
        """Bulle après l'envoi automatique, selon le réglage. Un échec est réessayé, mais n'est signalé qu'une fois par jour."""
        choix, ok = self.reglages["prevenir"], self.envoi["ok"]
        if ok is False and choix != "jamais" and self.echec_signale != nuit:
            self.echec_signale = nuit
            self.prevenir(f"L'envoi automatique a échoué. {self.envoi['message']}")
        elif ok and choix == "toujours":
            self.prevenir(f"Envoi automatique : {self.envoi['message']}")

    def _viser(self, chemin):
        self.destination = Path(chemin) if chemin else None
        self.nas = bool(chemin) and horloge.est_reseau(str(chemin))

    def changer_destination(self, chemin):
        """Nouveau dossier d'envoi, ou None pour ne garder les conversations que sur ce PC."""
        if chemin:
            chemin = Path(chemin)
            if chemin.name.lower() != TITRE.lower():
                chemin /= TITRE  # jamais en vrac au milieu d'autres fichiers
            if chemin.resolve().is_relative_to(self.documents.dossier.resolve()):
                self.envoi.update(ok=False, message="Choisis un autre dossier : celui-ci contient déjà les originaux")
                return
        with closing(self.archive.ouvrir()) as c, c:
            ecrire_meta(c, "destination", str(chemin or ""))
            c.execute("delete from meta where cle like 'envoi:%' or cle like 'envoyes:%'")
            ecrire_meta(c, "nuit", creneau(datetime.now(), self.heure_envoi))
        self._viser(chemin)
        self.envoi.update(ok=None, message="")

    def changer_heure(self, heure):
        """Nouvelle heure d'envoi automatique. Elle vaut à partir de son prochain passage : la régler ne déclenche pas d'envoi."""
        ancien, fait = creneau(datetime.now(), self.heure_envoi), self.lire("nuit")
        self.heure_envoi, self.prochain_controle = heure, 0
        with closing(self.archive.ouvrir()) as c, c:
            ecrire_meta(c, "heure_envoi", heure)
            if fait is None or fait >= ancien:  # sinon un envoi manqué reste à rattraper
                ecrire_meta(c, "nuit", creneau(datetime.now(), heure))

    def activer_envoi(self, actif):
        """Coupe ou relance l'envoi de chaque jour. « Tout envoyer » marche toujours à la main."""
        self.envoi_actif, self.prochain_controle = actif, 0
        with closing(self.archive.ouvrir()) as c, c:
            ecrire_meta(c, "envoi_actif", actif)
            if actif:  # reprend au prochain passage, sans envoi immédiat
                ecrire_meta(c, "nuit", creneau(datetime.now(), self.heure_envoi))

    def choisir_destination(self):
        if self.choix.acquire(blocking=False):  # une seule fenêtre de choix à la fois
            try:
                chemin = horloge.choisir_dossier(TITRE, "Où envoyer une copie des conversations ?")
                if chemin:
                    self.changer_destination(chemin)
            except OSError as e:
                log.exception("choix du dossier")
                self.envoi.update(ok=False, message=f"Impossible d'ouvrir le choix du dossier ({e})")
            finally:
                self.choix.release()

    def redemarrer(self):
        self.redemarrage = True
        self.arret.set()

    def envoi_de_nuit(self):
        """Chaque jour à l'heure choisie, envoie ce qui a changé. Un passage manqué (PC éteint ou en veille) est rattrapé."""
        if not self.destination or not self.envoi_actif or time.monotonic() < self.prochain_controle:
            return
        self.prochain_controle = time.monotonic() + 30
        attendu, fait = creneau(datetime.now(), self.heure_envoi), self.lire("nuit")
        if fait is None:  # tout premier lancement : on commence au prochain passage
            self.noter("nuit", attendu)
        elif fait < attendu and self.envoyer(nuit=attendu):
            self.prochain_controle = time.monotonic() + 900  # si le dossier ne répond pas, on réessaie

    def cotes(self):
        with closing(self.archive.ouvrir()) as c:
            return {k: {"nom": nom, "actif": cote_actif(c, k), "present": self.capture.present(k), "erreur": self.capture.erreurs.get(k),
                        "import": self.imports.get(k)}
                    for k, nom in COTES.items()}

    def activer(self, cote, actif):
        with closing(self.archive.ouvrir()) as c, c:
            if actif and lire_meta(c, "depuis:" + cote) is None:  # première fois : on suit à partir de maintenant
                ecrire_meta(c, "depuis:" + cote, time.time())
            ecrire_meta(c, "actif:" + cote, actif)

    def reimporter(self, cote):
        self.imports[cote] = {"en_cours": True, "avant": sum(x["cote"] == cote for x in self.conversations())}
        self.capture.reimporter(cote)

    def suivre_imports(self):
        for cote, x in self.imports.items():
            if x["en_cours"] and not self.capture.occupe(cote):
                nouvelles = sum(y["cote"] == cote for y in self.conversations()) - x["avant"]
                x.update(en_cours=False, nouvelles=nouvelles)

    def conversations(self):
        """Recalculée seulement si l'archive a changé. `numero_liste` change avec son contenu."""
        with self.verrou_liste:
            vue = self.guet.execute("pragma data_version").fetchone()[0]
            if vue != self.vue_liste:
                with closing(self.archive.ouvrir()) as c:
                    liste = conversations(c)
                if liste != self.liste:
                    self.liste, self.numero_liste = liste, self.numero_liste + 1
                self.vue_liste = vue
            return self.liste

    def ecrire_documents(self):
        """Réécrit un dossier dès que l'agent a fini, sinon toutes les 10 minutes. L'archive, elle, suit en direct,
        et un envoi ou « Ouvrir le dossier » met toujours les documents à jour avant."""
        debut = time.monotonic()
        for conv in self.conversations():
            if time.monotonic() - debut > 2:  # beaucoup à écrire d'un coup : la capture passe entre deux
                return False
            rev, quand = self.rendus.get(conv["id"], (None, -math.inf))
            actif = conv["actif"] or any(x["actif"] for x in conv["sous"])
            if rev != conv["rev_totale"] and time.monotonic() - quand > (600 if actif else 60):
                try:
                    self.documents.ecrire(conv)
                except OSError:  # un dossier impossible à écrire ne bloque pas les autres
                    log.exception("documents de %s", conv["titre"])
                self.rendus[conv["id"]] = conv["rev_totale"], time.monotonic()
        return True

    def boucle(self):
        prochain = 0
        while not self.arret.is_set():
            try:
                self.capture.passer()
                self.suivre_imports()
                if time.monotonic() > prochain:
                    prochain = time.monotonic() + (15 if self.ecrire_documents() else 0)
                self.envoi_de_nuit()
            except Exception:  # disque plein, dossier fermé… : on réessaie à la passe suivante
                log.exception("boucle")
            self.arret.wait(1.5)

    def envoyer(self, ident=None, nuit=None):
        if not self.destination or not self.verrou_envoi.acquire(blocking=False):
            return False
        self.envoi = {"en_cours": True, "message": "Préparation…", "ok": None, "fait": 0, "total": 0}
        threading.Thread(target=self._envoyer, args=(ident, nuit), daemon=True).start()
        return True

    def _envoyer(self, ident, nuit=None):
        """Envoie ce que l'historique ne connaît pas encore. Une conversation envoyée seule est, elle, comparée à sa copie."""
        try:
            destination = self.destination
            if not destination.is_dir():
                if not destination.parent.is_dir():
                    raise OSError(f"Dossier d'envoi injoignable : {destination.parent} ne répond pas")
                destination.mkdir()
            try:
                self.capture_a_jour()
            except Exception:
                log.exception("capture avant envoi")
            toutes, connus = self.conversations(), inventaire(destination)
            la_bas = set(connus)  # `connus` se complète au fil de l'envoi
            for x in toutes:
                cle = f"({court(x['id'])})"
                if x["envoi"] and connus.get(cle) != destination / x["base"] / x["dossier"] and not (cle in la_bas and tenue_ailleurs(x, connus[cle])):
                    dossier_existant(destination, x, connus)  # range aussi celles qui n'ont rien de nouveau à envoyer
            present = lambda x: f"({court(x['id'])})" in la_bas
            convs = [x for x in toutes if x["id"] == ident or ident is None
                     and not (x["envoi"] and x["envoi"]["a_jour"] and (nuit or present(x)))]
            self.envoi["total"] = len(convs)
            fichiers, laissees, echecs = 0, 0, []
            for conv in convs:
                if self.arret.is_set():
                    raise Arret
                if self.destination != destination:
                    raise OSError("Le dossier d'envoi a changé pendant l'envoi : relance-le")
                self.envoi["message"] = conv["titre"]
                try:
                    envoyes = self.lire("envoyes:" + conv["id"]) if ident is None and present(conv) else None
                    if present(conv) and tenue_ailleurs(conv, connus[f"({court(conv['id'])})"]):
                        laissees += 1
                    else:
                        source = self.documents.ecrire(conv)
                        copies, envoyes = copier_dossier(source, dossier_existant(destination, conv, connus), envoyes, self.arret)
                        fichiers += copies
                    with closing(self.archive.ouvrir()) as c, c:
                        if self.destination == destination:
                            ecrire_meta(c, "envoi:" + conv["id"], {"date": maintenant(), "rev": conv["rev_totale"], "forme": Documents.FORMAT})
                            ecrire_meta(c, "envoyes:" + conv["id"], envoyes)
                except OSError as e:
                    log.exception("envoi de %s", conv["titre"])
                    echecs.append(f"{conv['titre']} ({e.strerror or e})")
                self.envoi["fait"] += 1
            if echecs:
                self.envoi.update(ok=False, message="Échec pour : " + ", ".join(echecs))
            else:
                n = len(convs) - laissees
                if nuit:
                    self.noter("nuit", max(nuit, self.lire("nuit") or ""))  # l'heure a pu changer pendant l'envoi
                message = (f"{n} conversation{'s envoyées' if n > 1 else ' envoyée'}, {fichiers} fichier{'s' * (fichiers > 1)} mis à jour" if n else
                           "Copie laissée telle quelle : l'autre ordi envoie lui-même cette conversation" if ident and laissees else "Rien de nouveau à envoyer")
                self.envoi.update(ok=True, message=message)
        except Arret:
            self.envoi.update(ok=None, message="Envoi interrompu : il reprendra au prochain")
        except Exception as e:
            log.exception("envoi")
            self.envoi.update(ok=False, message=str(e))
            if nuit:
                self.envoi["message"] += ". Nouvel essai dans 15 minutes"
        finally:
            self.envoi["en_cours"] = False
            self.verrou_envoi.release()
            if nuit:
                self.signaler_envoi(nuit)

    def chemin(self, ident, copie=False, projet=False):
        """Où lire une conversation, un sous-agent ou un projet : sur ce PC (mis à jour avant), ou dans le dossier d'envoi."""
        conv = next((x for x in self.conversations() if ident == x["id"] or any(s["id"] == ident for s in x["sous"])), None)
        if not conv:
            raise FileNotFoundError("Conversation introuvable")
        if copie:
            if not self.destination or not self.destination.is_dir():
                raise FileNotFoundError("Le dossier d'envoi ne répond pas")
            dossier = self.destination / conv["base"] / conv["dossier"]
            if not dossier.is_dir():  # l'autre ordi a pu la ranger sous un autre nom
                dossier = inventaire(self.destination).get(f"({court(conv['id'])})")
            if not dossier:
                raise FileNotFoundError("Pas encore de copie dans le dossier d'envoi")
        else:
            dossier = self.documents.ecrire(conv)
        if projet:
            return dossier.parent
        if ident == conv["id"]:
            return dossier
        fichier = next((dossier / "sous-agents").glob(f"*({court(ident)}).md"), None)
        if not fichier:
            raise FileNotFoundError("Ce sous-agent n'est pas encore dans la copie" if copie else "Fichier du sous-agent introuvable")
        return fichier

    def une_seule_fois(self, cle):
        """Vrai la première fois, puis toujours faux, même après un redémarrage."""
        with closing(self.archive.ouvrir()) as c, c:
            if lire_meta(c, cle):
                return False
            ecrire_meta(c, cle, True)
            return True

    def capture_a_jour(self):
        """Attend que la boucle ait lu les derniers messages avant de copier."""
        self.capture.presse = True
        repere = self.capture.derniere
        for _ in range(50):
            if self.capture.derniere != repere or self.capture.erreur:
                return
            time.sleep(0.1)


# ------------------------------------------------------------------ interface

APERCU = 5000


def requetes(app, port):
    hotes = {f"127.0.0.1:{port}", f"localhost:{port}"}

    class Requete(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *a):
            pass

        def repondre(self, corps, type_="application/json; charset=utf-8", code=200):
            if not isinstance(corps, bytes):
                corps = json.dumps(corps, ensure_ascii=False).encode("utf-8", "replace")
            self.send_response(code)
            self.send_header("Content-Type", type_)
            self.send_header("Content-Length", str(len(corps)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Content-Security-Policy",
                             "default-src 'self' 'unsafe-inline'; img-src 'self' data:; frame-ancestors 'none'")
            self.end_headers()
            self.wfile.write(corps)

        def refuse(self):
            # Un site web ouvert dans le navigateur ne doit pas pouvoir lire les conversations.
            if self.headers.get("Host") not in hotes:
                self.repondre({"erreur": "refusé"}, code=403)
                return True
            return False

        def do_GET(self):
            if self.refuse():
                return
            url = urllib.parse.urlsplit(self.path)
            q = {k: v[0] for k, v in urllib.parse.parse_qs(url.query).items()}
            try:
                if url.path == "/":
                    # Edge garde l'icône d'une adresse en mémoire : une nouvelle image a donc une nouvelle adresse.
                    v = hashlib.sha1((ICI / "icone.png").read_bytes()).hexdigest()[:8].encode()
                    page = (ICI / "interface.html").read_bytes().replace(b"/icone.png", b"/icone.png?v=" + v)
                    return self.repondre(page, "text/html; charset=utf-8")
                if url.path == "/icone.png":
                    return self.repondre((ICI / "icone.png").read_bytes(), "image/png")
                if url.path == "/inter.woff2":
                    return self.repondre((ICI / "inter.woff2").read_bytes(), "font/woff2")
                if url.path == "/api/etat":
                    liste, numero = app.conversations(), str(app.numero_liste)
                    return self.repondre({
                        "app": MARQUE, "lancement": app.lancement, "version": app.maj.version, "maj": app.maj.info, "maj_message": app.maj.message, "maj_cherche": app.maj.cherche,
                        "reglages": {**app.reglages, "demarrage": app.lien.exists()},
                        "heure_envoi": app.heure_envoi, "envoi_actif": app.envoi_actif, "erreur": app.capture.erreur, "cotes": app.cotes(), "derniere": app.capture.derniere,
                        "destination": str(app.destination or ""), "nas": app.nas, "racine": str(ICI), "envoi": app.envoi,
                        "liste": numero, "conversations": None if q.get("liste") == numero else liste})
                if url.path == "/api/place":
                    return self.repondre(app.place_prise())
                if url.path == "/api/nouveautes":
                    return self.repondre({"texte": (ICI / "CHANGELOG.md").read_text("utf-8")})
                if url.path == "/api/fil":
                    return self.repondre(self.fil(q["id"], int(q.get("depuis", 0))))
                if url.path == "/api/element":
                    with closing(app.archive.ouvrir()) as c:
                        for e in deroule(c, q["fil"]):
                            if e["id"] == q["id"]:
                                return self.repondre(e)
            except (KeyError, ValueError):
                return self.repondre({"erreur": "demande invalide"}, code=400)
            except Exception as e:
                log.exception("requête %s", url.path)
                return self.repondre({"erreur": str(e)}, code=500)
            self.repondre({"erreur": "introuvable"}, code=404)

        def fil(self, ident, depuis):
            with closing(app.archive.ouvrir()) as c:
                if depuis and (c.execute("select max(rev) from entites where fil=?", (ident,)).fetchone()[0] or 0) <= depuis:
                    return {"ordre": [], "elements": [], "mesures": mesurer(c, ident), "rev": depuis}
                tous = deroule(c, ident)
                nouveaux = [e for e in tous if e["rev"] > depuis]
                for e in nouveaux:
                    e["sections"] = [[n, t[:APERCU], len(t)] for n, t in e["sections"]]
                return {"ordre": [e["id"] for e in tous], "elements": nouveaux, "mesures": mesurer(c, ident),
                        "rev": max([depuis] + [r[0] for r in c.execute("select max(rev) from entites where fil=?", (ident,)) if r[0]])}

        def do_POST(self):
            if self.refuse():
                return
            try:
                taille = min(int(self.headers.get("Content-Length") or 0), 100_000)
                corps = json.loads(self.rfile.read(taille) or b"{}")
            except ValueError:
                return self.repondre({"erreur": "demande invalide"}, code=400)
            if self.headers.get("X-T3-Saver") != "1":  # bloque les formulaires d'autres sites
                return self.repondre({"erreur": "refusé"}, code=403)
            if self.path == "/api/envoyer":
                return self.repondre({"lance": app.envoyer(corps.get("id"))})
            if self.path == "/api/maj":
                action = {"installer": app.maj.installer, "ignorer": app.maj.ignorer,
                          "verifier": lambda: app.maj.verifier(manuel=True)}.get(corps.get("action"))
                if action and corps.get("attendre"):
                    action()
                    return self.repondre({"ok": True})
                if action:
                    threading.Thread(target=action, daemon=True).start()
                    return self.repondre({"ok": True})
            if self.path == "/api/cote" and corps.get("cote") in COTES:
                app.activer(corps["cote"], bool(corps.get("actif")))
                return self.repondre({"ok": True})
            if self.path == "/api/reimporter" and corps.get("cote") in COTES:
                app.reimporter(corps["cote"])
                return self.repondre({"ok": True})
            if self.path == "/api/heure" and re.fullmatch(r"([01]\d|2[0-3]):[0-5]\d", str(corps.get("heure"))):
                app.changer_heure(corps["heure"])
                return self.repondre({"ok": True})
            if self.path == "/api/quotidien" and isinstance(corps.get("actif"), bool):
                app.activer_envoi(corps["actif"])
                return self.repondre({"ok": True})
            if self.path == "/api/destination" and corps.get("action") in ("choisir", "retirer"):
                action = app.choisir_destination if corps["action"] == "choisir" else lambda: app.changer_destination(None)
                threading.Thread(target=action, daemon=True).start()
                return self.repondre({"ok": True})
            if self.path == "/api/reglage":
                try:
                    if app.regler(corps.get("cle"), corps.get("valeur")):
                        return self.repondre({"ok": True})
                except (OSError, subprocess.SubprocessError) as e:
                    return self.repondre({"erreur": str(e)}, code=500)
                return self.repondre({"erreur": "demande invalide"}, code=400)
            if self.path == "/api/redemarrer":
                self.repondre({"ok": True})
                app.redemarrer()
                return
            if self.path in ("/api/ouvrir", "/api/chemin"):
                try:
                    chemin = app.lieu(str(corps["lieu"])) if corps.get("lieu") else app.chemin(corps.get("id"), bool(corps.get("copie")), bool(corps.get("projet")))
                    if self.path == "/api/ouvrir":
                        if chemin.is_dir():
                            os.startfile(chemin)
                        else:  # un fichier est montré dans son dossier
                            subprocess.Popen(f'explorer /select,"{chemin}"')
                    return self.repondre({"chemin": str(chemin)})
                except OSError as e:
                    return self.repondre({"erreur": e.strerror or str(e)}, code=404)
            if self.path == "/api/quitter":
                self.repondre({"ok": True})
                app.arret.set()
                return
            self.repondre({"erreur": "introuvable"}, code=404)

    return Requete


def deja_lance(port):
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/etat", timeout=5) as r:
            return json.load(r).get("app") == MARQUE
    except (OSError, ValueError):
        return False


def ouvrir_fenetre(port, premiere=False):
    if horloge.montrer(TITRE):
        return
    url = f"http://127.0.0.1:{port}/"
    for base in (os.environ.get("ProgramFiles(x86)"), os.environ.get("ProgramFiles")):
        edge = Path(base or "") / "Microsoft/Edge/Application/msedge.exe"
        if base and edge.exists():
            subprocess.Popen([str(edge), f"--app={url}"] + ["--window-size=1320,900"] * premiere)
            return
    webbrowser.open(url)


def creer_icone(app, port):
    def envoyer():
        if not app.destination:
            icone.bulle("Choisis d'abord un dossier d'envoi dans l'appli.")
        elif app.envoyer():
            while app.envoi["en_cours"]:
                time.sleep(0.3)
            icone.bulle(app.envoi["message"])

    def reduite():
        if app.une_seule_fois("bulle_reduction"):
            icone.bulle("Je continue la capture ici. Clique sur l'icône pour me rouvrir.")

    def etat():
        actifs = [x["nom"] for x in app.cotes().values() if x["actif"] and x["present"]]
        return "capture en panne" if app.capture.erreur else "capture : " + " et ".join(actifs) if actifs else "capture coupée"

    icone = horloge.Icone(TITRE, ICI / "icone.ico", [
        ("Ouvrir", lambda: ouvrir_fenetre(port)),
        ("Tout envoyer", envoyer),
        ("Arrêter la capture", app.arret.set)], etat, reduite, lambda: app.reglages["reduire"])
    return icone


def main():
    config = {"destination": None, "donnees": str(ICI), "port": 47831, "heure_envoi": 3}
    try:
        config.update(json.loads((ICI / "config.json").read_text("utf-8-sig")))
    except FileNotFoundError:
        pass
    p = argparse.ArgumentParser(description="Capture les conversations de T3 Code et de Claude Desktop")
    p.add_argument("--source", default=str(T3 / "statev2.sqlite"))
    p.add_argument("--donnees", default=config["donnees"])
    p.add_argument("--destination", default=config["destination"])
    p.add_argument("--port", type=int, default=config["port"])
    p.add_argument("--heure-envoi", type=int, default=config["heure_envoi"])
    p.add_argument("--apres", type=int, help="attend la fin de ce processus (redémarrage après une mise à jour)")
    p.add_argument("--reduite", action="store_true", help="démarre près de l'horloge sans ouvrir la fenêtre")
    p.add_argument("--sans-fenetre", action="store_true", help="ni fenêtre ni icône")
    p.add_argument("--une-fois", action="store_true", help="capture, écrit les documents et s'arrête")
    p.add_argument("--importer", help=argparse.SUPPRESS)  # copie faite sur un autre ordi par transfert.py
    opts = p.parse_args()

    journal = Path(opts.donnees) / "donnees"
    journal.mkdir(parents=True, exist_ok=True)
    logging.basicConfig(filename=journal / "journal.log", level=logging.WARNING, encoding="utf-8",
                        format="%(asctime)s %(levelname)s %(message)s")

    if opts.apres:
        horloge.attendre_processus(opts.apres)
    if deja_lance(opts.port):
        if not (opts.sans_fenetre or opts.une_fois or opts.reduite or opts.importer):
            ouvrir_fenetre(opts.port)
        elif sys.stdout:
            print("T3 Chat Saver tourne déjà.")
        return
    app = Application(opts)
    if opts.importer:
        for copie in transfert.trouver(opts.importer):
            app.capture.importer(copie, lambda x: print(x, flush=True))
        print(f"{len(app.conversations())} conversations dans l'archive")
        return
    if opts.une_fois:
        app.capture.passer()
        if app.capture.erreur:
            sys.exit(app.capture.erreur)
        for conv in app.conversations():
            print(app.documents.ecrire(conv))
        return
    # Sous Windows, SO_REUSEADDR laisserait deux instances partager le port.
    ThreadingHTTPServer.allow_reuse_address = False
    serveur = ThreadingHTTPServer(("127.0.0.1", opts.port), requetes(app, opts.port))
    serveur.daemon_threads = True
    threading.Thread(target=serveur.serve_forever, daemon=True).start()
    capture = threading.Thread(target=app.boucle)
    capture.start()
    icone = None
    if not opts.sans_fenetre:
        icone = creer_icone(app, opts.port)
        icone.start()
        app.prevenir = icone.bulle
        avant = app.lire("version_lancee")
        app.noter("version_lancee", VERSION)
        if opts.apres:  # la fenêtre restée ouverte se recharge toute seule
            if avant != VERSION:
                icone.prete.wait(5)
                icone.bulle(f"Mise à jour installée : version {VERSION}")
        elif not opts.reduite:
            ouvrir_fenetre(opts.port, premiere=app.une_seule_fois("fenetre_ouverte"))
    threading.Thread(target=app.maj.surveiller, args=(app.arret, icone.bulle if icone else log.info), daemon=True).start()
    app.arret.wait()
    if icone:
        icone.arreter()
    capture.join()
    with app.verrou_envoi:  # laisse finir un envoi en cours
        pass
    serveur.shutdown()
    serveur.server_close()
    if app.redemarrage:
        env = {k: v for k, v in os.environ.items() if k != "T3SAVER_VERSION"}
        arguments = [a for i, a in enumerate(sys.argv[1:]) if a != "--apres" and sys.argv[i] != "--apres"]
        subprocess.Popen([sys.executable, str(ICI / "t3save.py"), *arguments, "--apres", str(os.getpid())], cwd=ICI, env=env)


if __name__ == "__main__":
    try:
        main()
    except Exception:
        log.exception("arrêt inattendu")
        raise
