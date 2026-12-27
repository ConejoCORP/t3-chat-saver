"""Côté Claude : suit les sessions de Claude Desktop (onglet Code).

Claude écrit chaque session dans ~/.claude/projects/<dossier>/<session>.jsonl. On n'en lit que les lignes nouvelles,
en LECTURE SEULE, et on les range dans l'archive sous la même forme que celles de T3 : le déroulé, le bilan et
le journal sont donc les mêmes des deux côtés. Les sessions lancées par T3 ou par un autre programme sont ignorées.
"""
import base64
import difflib
import hashlib
import json
import logging
import os
import re
import time
from datetime import datetime, timezone
from pathlib import Path

import journal

log = logging.getLogger("t3-chat-saver")
UTILES = (b'"type":"assistant"', b'"type":"user"', b'"type":"queued_command"', b'"subtype":"compact_boundary"', b'"type":"custom-title"')
FINS = {"end_turn", "max_tokens", "stop_sequence", "refusal"}
RAPPEL = re.compile(r"<system-reminder>.*?</system-reminder>\s*", re.S)


def fiches_desktop():
    """Dossiers où Claude Desktop range le titre et le projet de ses sessions."""
    local, roaming = Path(os.environ.get("LOCALAPPDATA") or "."), Path(os.environ.get("APPDATA") or ".")
    bases = [roaming / "Claude", *local.glob("Claude-Data/*"), *local.glob("Packages/Claude_*/LocalCache/Roaming/Claude")]
    return [b / "claude-code-sessions" for b in bases if (b / "claude-code-sessions").is_dir()]


def iso(millisecondes):
    return datetime.fromtimestamp(millisecondes / 1000, timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def en_blocs(contenu):
    return [{"type": "text", "text": contenu}] if isinstance(contenu, str) else [b for b in contenu or [] if isinstance(b, dict)]


def en_clair(contenu):
    """Texte d'un message ou d'une sortie. Les images sont seulement signalées."""
    return "\n".join(b.get("text") or "" if b.get("type") == "text" else f"[{b.get('type')}]" for b in en_blocs(contenu))


def differences(avant, apres):
    a, b = (avant or "").splitlines(), (apres or "").splitlines()
    if len(a) + len(b) > 4000:  # trop long à comparer ligne à ligne
        return [f"-{x}" for x in a] + [f"+{x}" for x in b]
    return [x for x in difflib.unified_diff(a, b, lineterm="", n=2) if not x.startswith(("---", "+++"))]


def outil(nom, entree):
    """Appel d'un outil de Claude -> élément au format de T3."""
    if nom in ("Bash", "PowerShell"):
        return {"type": "command_execution", "input": entree.get("command") or "", "description": entree.get("description")}
    if nom in ("Edit", "MultiEdit", "Write"):
        if nom == "Write":
            lignes = [f"+{x}" for x in (entree.get("content") or "").splitlines()]
        else:
            lignes = [x for e in entree.get("edits") or [entree] for x in differences(e.get("old_string"), e.get("new_string"))]
        return {"type": "file_change", "fileName": entree.get("file_path"), "diffStr": "\n".join(lignes),
                "additions": sum(x.startswith("+") for x in lignes), "deletions": sum(x.startswith("-") for x in lignes)}
    if nom in ("Agent", "Task"):
        return {"type": "subagent", "title": entree.get("description"), "prompt": entree.get("prompt"),
                "driver": entree.get("subagent_type") or "Claude"}
    if nom == "TodoWrite":
        return {"type": "todo_list", "steps": [{"text": t.get("content"), "status": {"in_progress": "running"}.get(t.get("status"), t.get("status"))}
                                               for t in entree.get("todos") or [] if isinstance(t, dict)]}
    if nom == "ExitPlanMode" and entree.get("plan"):
        return {"type": "proposed_plan", "markdown": entree["plan"]}
    if nom == "AskUserQuestion":
        return {"type": "user_input_request", "questions": entree.get("questions") or []}
    return {"type": "dynamic_tool", "toolName": nom, "input": entree}


class Lecteur:
    """Transforme les lignes d'une session en entités. `etat` survit d'une passe à l'autre et d'un lancement à l'autre."""

    def __init__(self, fil, etat, poser, trouver, images, agent=False):
        self.fil, self.etat, self.images, self.agent = fil, etat, images, agent
        self.trouver, self._poser = trouver, poser

    def element(self, ident, quand, **d):
        tour = self.etat.get("tour") or {}
        self._poser("element", ident, self.fil, {"id": ident, "threadId": self.fil, "runId": tour.get("id"), "startedAt": quand,
                                                 "updatedAt": quand, "status": "completed", "ordinal": self.etat["n"], **d})
        self.etat["n"] += 1

    def _tour(self, **d):
        self.etat["tour"].update(d)
        self._poser("tour", self.etat["tour"]["id"], self.fil, dict(self.etat["tour"]))

    def ouvrir_tour(self, ident, quand):
        self.finir_tour("interrupted")
        self.etat["tours"] += 1
        self.etat["tour"] = {"id": "tour:" + ident, "threadId": self.fil, "ordinal": self.etat["tours"], "requestedAt": quand}
        self._tour(startedAt=quand, status="running", modelSelection=self.etat.get("modele"))

    def en_cours(self):
        return (self.etat.get("tour") or {}).get("status") == "running"

    def finir_tour(self, statut, quand=None):
        if self.en_cours():
            self._tour(status=statut, completedAt=quand or self.etat.get("quand"))

    def ligne(self, d):
        quand = d.get("timestamp")
        if d.get("type") == "custom-title":
            self.etat["titre"] = d.get("customTitle") or self.etat.get("titre")
            return
        if not quand or (d.get("isSidechain") and not self.agent):
            return
        self.etat.setdefault("debut", quand)
        self.etat["dossier"] = self.etat.get("dossier") or d.get("cwd")
        if d["type"] == "assistant":
            self.assistant(d, quand)
        elif d["type"] == "user":
            self.utilisateur(d, quand)
        elif d["type"] == "attachment":
            a = d["attachment"]
            if a.get("type") == "queued_command":
                self.demande(a.get("source_uuid") or d["uuid"], a.get("timestamp") or quand, a.get("prompt"), a.get("origin"), True)
        elif d.get("subtype") == "compact_boundary":
            m = d.get("compactMetadata") or {}
            self.etat["compactage"] = d["uuid"]
            self.element(d["uuid"], quand, type="compaction", beforeTokenCount=m.get("preTokens"), afterTokenCount=m.get("postTokens"))
        self.etat["quand"] = max(self.etat.get("quand") or "", quand)

    def utilisateur(self, d, quand):
        contenu = (d.get("message") or {}).get("content")
        if d.get("isCompactSummary"):
            e = self.trouver(self.etat.get("compactage"))
            if e:
                self._poser("element", e["id"], self.fil, {**e, "resumeGarde": en_clair(contenu)})
            return
        resultats = [b for b in en_blocs(contenu) if b.get("type") == "tool_result"]
        for b in resultats:
            self.resultat(b, quand)
        if not resultats and not d.get("isMeta"):
            self.demande(d["uuid"], quand, contenu, d.get("origin"), False)

    def demande(self, ident, quand, contenu, origine, en_route):
        texte = RAPPEL.sub("", "\n".join(b.get("text") or "" for b in en_blocs(contenu) if b.get("type") == "text")).strip()
        joints = [j for b in en_blocs(contenu) if b.get("type") == "image" for j in [self.image(b)] if j]
        if texte.startswith("[Request interrupted by user"):
            self.element(ident, quand, type="system_notice", message="Interrompu par l'utilisateur")
            return self.finir_tour("interrupted", quand)
        if texte.startswith("<local-command-"):
            return self.element(ident, quand, type="notification", summary="Réponse d'une commande de Claude",
                                detail=re.sub(r"</?local-command-\w+>", "", texte))
        if not texte and not joints:
            return
        if not en_route or not self.en_cours():
            self.ouvrir_tour(ident, quand)
        if texte.startswith("<task-notification>") or (origine or {}).get("kind") == "task-notification":
            m = re.search(r"<summary>(.*?)</summary>", texte, re.S)
            return self.element(ident, quand, type="notification", summary=m.group(1).strip() if m else "Tâche de fond terminée", detail=texte)
        m = re.search(r"<command-name>(.*?)</command-name>", texte)
        if m:
            arguments = re.search(r"<command-args>(.*?)</command-args>", texte, re.S)
            texte = " ".join(x for x in (m.group(1), arguments and arguments.group(1).strip()) if x)
        self.etat.setdefault("premier", texte[:80])
        self.element(ident, quand, type="user_message", text=texte, attachments=joints, createdBy="agent" if self.agent else "user",
                     inputIntent="steer" if en_route else None)

    def image(self, bloc):
        s = bloc.get("source") or {}
        try:
            octets = base64.b64decode(s["data"])
        except (KeyError, ValueError, TypeError):
            return None
        extension = re.sub(r"\W", "", str(s.get("media_type") or "").split("/")[-1])[:5] or "png"
        f = self.images / f"{hashlib.sha1(octets).hexdigest()[:16]}.{extension}"
        if not f.exists():
            self.images.mkdir(parents=True, exist_ok=True)
            f.write_bytes(octets)
        return {"name": f.name, "fichier": str(f)}

    def assistant(self, d, quand):
        m = d.get("message") or {}
        if m.get("model") == "<synthetic>":  # message du programme, pas de l'IA (limite atteinte, panne…)
            self.element(d["uuid"], quand, type="system_notice", message=en_clair(m.get("content")),
                         level="error" if d.get("isApiErrorMessage") else None)
            return self.finir_tour("failed" if d.get("isApiErrorMessage") else "completed", quand)
        if not self.etat.get("tour"):
            self.ouvrir_tour(d["uuid"], quand)
        modele = {"instanceId": "Claude", "model": m.get("model"), "options": [{"id": "effort", "value": d["effort"]}] if d.get("effort") else []}
        fini = m.get("stop_reason") in FINS
        tour, self.etat["modele"] = self.etat["tour"], modele
        if fini or tour["status"] != "running" or tour.get("modelSelection") != modele:
            self._tour(modelSelection=modele, status="completed" if fini else "running", completedAt=quand if fini else None)
        debut = max(self.etat.get("quand") or quand, tour["startedAt"])  # l'IA écrit depuis la ligne d'avant
        debut = min(debut, quand)
        for i, b in enumerate(en_blocs(m.get("content"))):
            t = b.get("type")
            if t in ("thinking", "text") and (b.get(t) or "").strip():
                self.element(f"{d['uuid']}:{i}", debut, type="reasoning" if t == "thinking" else "assistant_message",
                             text=b[t].strip(), completedAt=quand, updatedAt=quand)
            elif t == "tool_use":
                entree = b.get("input") if isinstance(b.get("input"), dict) else {}
                self.element(b["id"], quand, status="running", nativeItemRef={"nativeId": b["id"]}, **outil(b.get("name") or "outil", entree))

    def resultat(self, b, quand):
        d = self.trouver(b.get("tool_use_id"))
        if not d:
            return
        texte, erreur = en_clair(b.get("content")), bool(b.get("is_error"))
        d.update(completedAt=quand, updatedAt=quand, status="failed" if erreur else "completed")
        if erreur and texte.startswith("The user doesn't want to proceed"):
            d["status"] = "declined"
        cle = {"subagent": "result", "user_input_request": "questionAnswer", "file_change": "erreur" if erreur else None,
               "todo_list": None, "proposed_plan": None}.get(d["type"], "output")
        if cle:
            d[cle] = texte
        code = re.match(r"(?:Error: )?Exit code (\d+)", texte) if erreur and d["type"] == "command_execution" else None
        if code:
            d["exitCode"] = int(code.group(1))
        self._poser("element", d["id"], self.fil, d)


class Desktop:
    """Repère les sessions et lit la suite de chacune. Une passe est courte : la première lecture s'étale sur plusieurs."""
    INVENTAIRE, BUDGET, SILENCE = 15, 3, 1800

    def __init__(self, dossier, images, fiches=None):
        self.dossier, self.images, self.dossiers_fiches = Path(dossier), images, fiches
        self.sessions, self.etats, self.fiches, self.prochain, self.reste = {}, {}, {}, 0, False

    def present(self):
        return self.dossier.is_dir()

    def inventaire(self):
        self.sessions = {f: None for f in self.dossier.glob("*/*.jsonl")}
        for f in self.dossier.glob("*/*/subagents/agent-*.jsonl"):
            self.sessions[f] = f.parent.parent.with_suffix(".jsonl")
        for base in fiches_desktop() if self.dossiers_fiches is None else self.dossiers_fiches:
            for f in Path(base).glob("*/*/local_*.json"):
                try:
                    date = f.stat().st_mtime_ns
                    if self.fiches.get(f, (0,))[0] != date:
                        self.fiches[f] = date, json.loads(f.read_text("utf-8"))
                except (OSError, ValueError):
                    pass  # en cours d'écriture : au prochain inventaire

    def passer(self, c, transaction, lire, ecrire, depuis=0, force=False):
        """`transaction()` ouvre une écriture et donne la fonction `poser`. Une session jamais lue et sans activité
        depuis l'instant `depuis` est laissée de côté. Renvoie les fils modifiés."""
        debut, touches, self.reste = time.monotonic(), set(), False
        complet = force or debut >= self.prochain
        if complet:
            self.prochain = debut + self.INVENTAIRE
            self.inventaire()
        fiches = {d.get("cliSessionId"): d for _, d in self.fiches.values() if isinstance(d, dict)}
        for f, parent in sorted(self.sessions.items(), key=lambda x: (x[1] is not None, str(x[0]))):
            if time.monotonic() - debut > self.BUDGET:
                self.reste = True
                break
            try:
                infos = f.stat()
                if parent:  # un sous-agent suit le sort de sa session
                    if (self.etats.get(parent) or {}).get("ignore", True):
                        continue
                if f not in self.etats:
                    connu = lire(f"claude:{f.stem}")
                    if not connu and not parent and infos.st_mtime < depuis:
                        continue
                    self.etats[f] = connu or {"lu": 0, "n": 0, "tours": 0}
                etat = self.etats[f]
                silence = time.time() - infos.st_mtime > self.SILENCE
                bloquee = silence and (etat.get("tour") or {}).get("status") == "running"
                if etat.get("ignore") or (infos.st_size == etat["lu"] and not bloquee and not complet):
                    continue
                if not parent and "ignore" not in etat:
                    origine = self.origine(f)
                    if not origine:
                        continue  # session tout juste créée
                    etat["ignore"] = origine != "claude-desktop"
                    if etat["ignore"]:
                        ecrire(f"claude:{f.stem}", etat)
                        continue
                avant = json.dumps(etat, sort_keys=True)
                with transaction() as poser:
                    if self.lire(c, f, parent, etat, poser, infos.st_size, debut, silence, fiches.get(f.stem) or {}):
                        touches.add(self.fil(f, parent))
                    if json.dumps(etat, sort_keys=True) != avant:
                        ecrire(f"claude:{f.stem}", etat, c)
            except OSError as e:
                log.info("session Claude illisible %s : %s", f, e)
            except Exception:
                self.etats.pop(f, None)  # rien n'a été enregistré : on reprendra au même endroit
                raise
        return touches

    @staticmethod
    def fil(f, parent):
        return f"claude-agent:{f.stem.removeprefix('agent-')}" if parent else f.stem

    @staticmethod
    def origine(f):
        with open(f, "rb") as s:
            for n, ligne in enumerate(s):
                m = re.search(rb'"entrypoint":"([\w-]+)"', ligne)
                if m:
                    return m.group(1).decode()
                if n > 2000:
                    return "inconnue"
        return None

    def lire(self, c, f, parent, etat, poser, taille, debut, silence, fiche):
        fil, change = self.fil(f, parent), [False]

        def noter(genre, ident, *reste):
            change[0] |= poser(genre, ident, *reste)

        def trouver(ident):
            r = c.execute("select json from entites where genre='element' and id=?", (ident,)).fetchone()
            return json.loads(r[0]) if r else None

        connue = bool(etat.get("debut"))
        lecteur = Lecteur(fil, etat, noter, trouver, self.images, bool(parent))
        if taille < etat["lu"]:  # fichier réécrit : les identifiants évitent les doublons
            etat.update(lu=0, n=0, tours=0, tour=None)
        if taille > etat["lu"]:
            with open(f, "rb") as s:
                s.seek(etat["lu"])
                for ligne in s:
                    if not ligne.endswith(b"\n"):  # ligne en cours d'écriture
                        break
                    if time.monotonic() - debut > self.BUDGET:
                        self.reste = True
                        break
                    etat["lu"] += len(ligne)
                    if any(u in ligne for u in UTILES):
                        try:
                            lecteur.ligne(json.loads(ligne))
                        except (ValueError, KeyError, TypeError, AttributeError) as e:
                            log.warning("ligne de session Claude ignorée (%s) : %r", f.name, e)
                            continue
                        for genre, ident, donnees in journal.extraire(ligne):
                            if genre != "resume":
                                noter(genre, ident, fil, donnees)
        if silence and etat["lu"] >= taille:  # plus rien depuis longtemps : le programme a été fermé en plein travail
            lecteur.finir_tour("interrupted")
        if etat.get("debut"):
            if not connue and journal.en_retard(etat["debut"]):
                noter("import", "import:" + fil, fil, {"quand": iso(time.time() * 1000)})
            noter("fil", fil, fil, self.fiche_fil(c, f, parent, fil, etat, fiche, noter))
        return change[0]

    def fiche_fil(self, c, f, parent, fil, etat, fiche, noter):
        d = {"id": fil, "logiciel": "claude", "modelSelection": etat.get("modele"), "createdAt": etat["debut"], "updatedAt": etat.get("quand")}
        if parent:
            try:
                meta = json.loads(f.with_suffix(".meta.json").read_text("utf-8"))
            except (OSError, ValueError):
                meta = {}
            appel = c.execute("select fil, json from entites where genre='element' and id=?", (meta.get("toolUseId"),)).fetchone()
            if appel:
                e = json.loads(appel["json"])
                if e.get("childThreadId") != fil:
                    noter("element", e["id"], appel["fil"], {**e, "childThreadId": fil})
            d.update(title=meta.get("description") or etat.get("premier"), lineage={
                "relationshipToParent": "subagent", "parentThreadId": appel["fil"] if appel else self.fil(parent, None)})
            return d
        dossier = fiche.get("originCwd") or fiche.get("cwd") or etat.get("dossier") or ""
        nom = "Sans projet" if not dossier or Path(dossier) == Path.home() else re.split(r"[\\/]", dossier.rstrip("\\/"))[-1] or dossier
        noter("projet", "claude:" + dossier.lower(), "", {"titre": nom, "dossier": dossier})
        d.update(title=fiche.get("title") or etat.get("titre") or etat.get("premier"), projectId="claude:" + dossier.lower())
        if fiche.get("isArchived"):
            d["archivedAt"] = iso(fiche.get("lastActivityAt") or 0)
        return d
