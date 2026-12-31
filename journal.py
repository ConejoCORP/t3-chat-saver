"""Journal des actions : qui a lu, cherché, lancé ou compacté quoi, quand, et combien ça a pesé.

Il ne fait qu'écouter. Il se nourrit de l'archive de T3 et des journaux de session que Claude, Codex et
Antigravity écrivent sur le disque, lus en lecture seule et seulement pour les sessions rattachées à une
conversation T3. On y trouve ce que T3 ne garde pas : le résumé d'un compactage, les jetons de chaque
appel, et ce que l'IA a vraiment reçu quand une sortie trop longue est coupée.
"""
import json
import logging
import math
import os
import re
import time
from collections import Counter
from pathlib import Path

import transfert
from commun import duree, heure, local, nombre, secondes, sortie_outil

log = logging.getLogger("t3-chat-saver")
SESSIONS, CODEX = transfert.SESSIONS, transfert.CODEX


def en_retard(date):
    """Vrai si ce qu'on lit pour la première fois s'est passé avant qu'on écoute."""
    d = local(date)
    return bool(d) and time.time() - d.timestamp() > 120


def resume(texte, maxi):
    texte = " ".join((texte or "").split())
    return texte if len(texte) <= maxi else texte[:maxi] + "…"


# ------------------------------------------------- journaux de session des agents

class Sessions:
    """Suit les journaux de session au fil de l'eau : seules les lignes nouvelles sont lues."""
    PAUSE = 10
    LECTURE = 2  # à augmenter quand on relève une mesure de plus : les journaux encore présents sont alors relus une fois

    def __init__(self, dossier=SESSIONS, codex=CODEX, t3=transfert.T3):
        """`t3` : le dossier de T3, où Antigravity range ses journaux quand c'est T3 qui le lance."""
        self.dossier, self.codex, self.t3, self.prochaine, self.reste = Path(dossier), Path(codex), Path(t3), 0, []

    def fichiers(self, elements):
        """(clé, fichier, fil T3, lecteur) des sessions rattachées à T3. `elements(genre)` lit l'archive."""
        journaux = {"claudeAgent": ({f.stem: f for f in self.dossier.glob("*/*.jsonl")}, extraire),
                    "codex": (transfert.journaux_codex(self.codex), extraire_codex),
                    "antigravity": (transfert.journaux_antigravity(self.t3), extraire_antigravity)}
        agents = {f.stem: f for f in self.dossier.glob("*/*/subagents/agent-*.jsonl")}
        for d in elements("fil_agent"):
            ident, fil = (d.get("nativeThreadRef") or {}).get("nativeId"), d.get("appThreadId")
            chemins, lecteur = journaux.get(d.get("driver"), ({}, None))
            if fil and ident in chemins:
                yield f"session:{ident}.jsonl", chemins[ident], fil, lecteur
        for d in elements("sous_agent"):  # sous-agents internes à Claude
            ident, fil = (d.get("nativeTaskRef") or {}).get("nativeId"), d.get("childThreadId")
            if d.get("driver") == "claudeAgent" and fil and f"agent-{ident}" in agents:
                yield f"session:agent-{ident}.jsonl", agents[f"agent-{ident}"], fil, extraire

    def passer(self, elements, lire, ecrire, poser, force=False, budget=math.inf):
        """Au-delà de `budget` secondes, s'arrête entre deux fichiers : l'appel suivant reprend à `reste`."""
        if not force and time.monotonic() < self.prochaine:
            return set()
        self.prochaine, touches = time.monotonic() + self.PAUSE, set()
        self.reste, limite = self.reste or list(self.fichiers(elements)), time.monotonic() + budget
        while self.reste and time.monotonic() < limite:
            cle, chemin, fil, lecteur = self.reste.pop(0)
            try:
                lu = lire(cle) or 0
                debut, etat, lecture = [*lu, 1][:3] if isinstance(lu, list) else (lu, {}, 1)  # `etat` : ce que le lecteur retient d'une ligne à l'autre
                if lecture != self.LECTURE:
                    debut, etat = 0, {}
                taille = chemin.stat().st_size
                if taille == debut:
                    continue
                if taille < debut:
                    debut, etat = 0, {}
                etat["session"] = cle[8:-6]
                with open(chemin, "rb") as f:
                    f.seek(debut)
                    for ligne in f:
                        if not ligne.endswith(b"\n"):  # ligne en cours d'écriture
                            break
                        debut += len(ligne)
                        for genre, ident, donnees in mesures(lecteur, ligne, etat):
                            if poser(genre, ident, fil, donnees):
                                touches.add(fil)
                ecrire(cle, [debut, etat, self.LECTURE])
            except OSError as e:
                log.info("journal de session illisible %s : %s", chemin, e)
        if self.reste:
            self.prochaine = 0
        return touches


def mesures(lecteur, ligne, etat):
    """Une ligne inattendue est sautée : elle ne doit pas arrêter la lecture des suivantes."""
    try:
        return list(lecteur(ligne, etat))
    except (ValueError, KeyError, TypeError, AttributeError) as e:
        log.info("ligne de session ignorée : %r", e)
        return []


def extraire(ligne, etat):
    """Ligne d'un journal de Claude -> mesures à garder (le contenu lui-même est déjà dans T3)."""
    if not (b'"usage"' in ligne or b'"tool_result"' in ligne or b'"isCompactSummary"' in ligne):
        return
    d = json.loads(ligne)
    message, quand = d.get("message") or {}, d.get("timestamp")
    contenu = message.get("content")
    if d.get("type") == "assistant" and message.get("usage") and message.get("id"):
        u = message["usage"]
        yield "appel", message["id"], {
            "quand": quand, "modele": message.get("model"),
            "lus": (u.get("input_tokens") or 0) + (u.get("cache_creation_input_tokens") or 0),
            "relus": u.get("cache_read_input_tokens") or 0, "ecrits": u.get("output_tokens") or 0,
            **({"effort": d["effort"]} if d.get("effort") else {})}
    elif d.get("isCompactSummary"):
        yield "resume", d["uuid"], {"quand": quand, "texte": sortie_outil(contenu)}
    elif d.get("type") == "user" and isinstance(contenu, list):
        for b in contenu:
            if isinstance(b, dict) and b.get("type") == "tool_result":
                c = b.get("content") or ""
                blocs = [{"type": "text", "text": c}] if isinstance(c, str) else c
                genres = {x.get("type") for x in blocs}
                if genres <= {"text", "image", "document"}:
                    yield "recu", b["tool_use_id"], {
                        "caracteres": sum(len(x.get("text") or "") for x in blocs), "medias": bool(genres - {"text"})}


LONGUE = 7000  # T3 ne garde que la fin des sorties d'Antigravity, environ 8 000 caractères


def extraire_antigravity(ligne, etat):
    d = json.loads(ligne)
    ident, contenu = f"{etat['session']}:{d['step_index']}", d.get("content") or ""
    if d.get("input_tokens") is not None:
        yield "appel", ident, {
            "quand": d["created_at"], "modele": d.get("model"), "lus": d.get("input_tokens") or 0,
            "relus": d.get("cache_read_tokens") or 0, "ecrits": d.get("output_tokens") or 0}
    elif d.get("type") == "GENERIC" and len(contenu) > LONGUE:
        yield "sortie", ident, {"quand": d["created_at"], "texte": re.sub(r"^Created At:.*\nCompleted At:.*\n", "", contenu)}
    elif d.get("type") == "SYSTEM_MESSAGE":
        yield "annonce", ident, {"quand": d["created_at"], "texte": contenu}


def _garde_codex(p):
    """Ce que Codex garde après un compactage : son résumé, le plus souvent chiffré, et des messages mot pour mot."""
    morceaux, chiffre = [p["message"]] if p.get("message") else [], None
    for x in transfert.abreger(p.get("replacement_history") or []):
        if x.get("type") == "compaction":
            chiffre = x.get("encrypted_content")
        elif x.get("type") == "message" and x.get("role") in ("user", "assistant"):
            genres = (x.get("internal_chat_message_metadata_passthrough") or {}).get("content_item_kinds") or []
            blocs = x["content"] if isinstance(x.get("content"), list) else [{"text": x.get("content")}]
            for n, b in enumerate(blocs):
                genre, texte = genres[n] if n < len(genres) else "user", b.get("text") or ""
                if x["role"] == "assistant" or genre.startswith("user"):
                    morceaux.append(f"## {'Toi' if x['role'] == 'user' else 'Agent'}\n\n{texte}")
                else:
                    morceaux.append(f"({genre} : {nombre(len(texte))} caractères, non recopiés)")
    if chiffre:
        morceaux.insert(0, f"Codex chiffre le résumé qu'il écrit pour lui-même : il est illisible ici ({chiffre.strip('<>')} chiffrés). "
                           "Il garde aussi ces messages, mot pour mot.")
    return "\n\n".join(morceaux), bool(chiffre)


def extraire_codex(ligne, etat):
    if not any(x in ligne for x in (b'"token_count"', b'"turn_context"', b'"compacted"', b'"item_completed"', b'_call"', b'_call_output"')):
        return
    d = json.loads(ligne)
    p, quand = d.get("payload") or {}, d.get("timestamp")
    sorte = p.get("type")
    if d.get("type") == "turn_context":
        etat.update(modele=p.get("model"), effort=p.get("effort"))
    elif d.get("type") == "compacted":
        texte, chiffre = _garde_codex(p)
        etat["compactage"] = {"quand": quand, "texte": texte, "chiffre": chiffre, "avant": etat.get("contexte")}
        yield "resume", f"{etat['session']}:{quand}", etat["compactage"]
    elif sorte == "token_count" and p.get("info"):
        total, u = p["info"]["total_token_usage"]["total_tokens"], p["info"]["last_token_usage"]
        if not u["input_tokens"]:  # pas un appel : la taille du contexte juste après un compactage
            c = etat.pop("compactage", None)
            if c:
                yield "resume", f"{etat['session']}:{c['quand']}", {**c, "apres": u["total_tokens"]}
        elif total != etat.get("total"):  # Codex répète parfois le même relevé
            relus = u.get("cached_input_tokens") or 0
            etat.update(total=total, contexte=u["total_tokens"])
            yield "appel", f"{etat['session']}:{total}", {
                "quand": quand, "modele": etat.get("modele"), "lus": u["input_tokens"] - relus, "relus": relus,
                "ecrits": u.get("output_tokens") or 0, **({"effort": etat["effort"]} if etat.get("effort") else {})}
    elif sorte == "item_completed":
        ouverts, item = etat.get("ouverts") or {}, p.get("item") or {}
        if len(ouverts) == 1 and item.get("type") in ("CommandExecution", "McpToolCall", "Extension", "ImageView"):
            next(iter(ouverts.values())).append(item["id"])
    elif sorte in ("function_call", "custom_tool_call"):
        etat.setdefault("ouverts", {})[p["call_id"]] = []
    elif sorte in ("function_call_output", "custom_tool_call_output"):
        items, sortie = etat.setdefault("ouverts", {}).pop(p["call_id"], []), p.get("output") or ""
        blocs = [{"text": sortie}] if isinstance(sortie, str) else sortie
        texte = "".join(b.get("text") or "" for b in blocs)
        images = any(b.get("type") == "input_image" for b in blocs)
        attente = bool(etat.get("attente"))  # un script laissé en fond : ses actions se mêlent à celles des appels suivants
        if texte.startswith("Script running"):
            etat["attente"] = True
        elif attente and texte.startswith("Script "):
            etat["attente"] = False
        if attente or etat.get("attente") or not items or images and len(items) > 1:
            return
        coupe = "Warning: truncated output" in texte[:400]
        recus = len(re.sub(r"^Script \w+\nWall time .*\nOutput:\n", "", texte))
        if len(items) == 1 or coupe:
            for i in items:
                yield "recu", i, {"caracteres": recus, "medias": images, **({"ensemble": items} if len(items) > 1 else {})}


# ------------------------------------------- ce que lit ou cherche une commande

LECTEURS = {"cat", "head", "tail", "sed", "less", "more", "type", "get-content", "gc", "bat", "nl"}
CHERCHEURS = {"grep", "egrep", "fgrep", "rg", "ag", "findstr", "select-string", "sls", "find"}
AVEC_VALEUR = {
    "grep": {"-A", "-B", "-C", "-m", "-f", "-d"}, "rg": {"-A", "-B", "-C", "-m", "-g", "-t", "-T", "-f", "-j"},
    "head": {"-n", "-c"}, "tail": {"-n", "-c"}}


def decouper(commande):
    """Commande shell -> suites de commandes reliées par « | », en mots. Approximatif mais prudent."""
    commande = re.sub(r"<<-?\s*(['\"]?)(\w+)\1([^\n]*)\n.*?(?:\n\s*\2\s*(?=\n|$)|$)", r"\3\n", commande, flags=re.S)
    suites, suite, mots, mot, dans = [], [], [], None, None
    i, n = 0, len(commande)

    def fin_mot():
        nonlocal mot
        if mot is not None:
            mots.append(mot)
        mot = None

    def fin_commande(tuyau=False):
        nonlocal mots, suite
        fin_mot()
        if mots:
            suite.append(mots)
        mots = []
        if not tuyau and suite:
            suites.append(suite)
            suite = []

    while i < n:
        x = commande[i]
        if dans:
            if x == dans:
                dans = None
            elif x == "\\" and dans == '"' and i + 1 < n and commande[i + 1] in '"\\$`':
                i += 1
                mot += commande[i]
            else:
                mot += x
        elif x in "'\"":
            dans, mot = x, mot or ""
        elif x == "\\" and i + 1 < n:
            i += 1
            if commande[i] != "\n":
                mot = (mot or "") + commande[i]
        elif x in " \t\r":
            fin_mot()
        elif x == "#" and mot is None:
            while i + 1 < n and commande[i + 1] != "\n":
                i += 1
        elif x == ">" or (x == "&" and commande[i:i + 2] == "&>"):  # redirection : on saute sa cible
            if mot and mot.isdigit():
                mot = None
            fin_mot()
            m = re.match(r"&?>>?\s*(&\d|\"[^\"]*\"|'[^']*'|[^\s;|&)]*)", commande[i:])
            i += len(m.group(0)) - 1
        elif x == "|" and commande[i:i + 2] != "||":
            fin_commande(tuyau=True)
        elif x in ";\n|&()":
            fin_commande()
        else:
            mot = (mot or "") + x
        i += 1
    fin_commande()
    return suites


def _arguments(nom, mots):
    """Sépare options et arguments, sans confondre la valeur d'une option avec un fichier."""
    attend = AVEC_VALEUR.get({"egrep": "grep", "fgrep": "grep"}.get(nom, nom), set())
    options, libres, i = [], [], 0
    while i < len(mots):
        m = mots[i]
        if m in attend or m == "-e":
            options.append((m, mots[i + 1] if i + 1 < len(mots) else ""))
            i += 1
        elif m.startswith("-") and len(m) > 1:
            options.append((m, None))
        else:
            libres.append(m)
        i += 1
    return options, libres


def _chemin(dossier, f):
    if re.match(r"^([A-Za-z]:|[/\\~])", f) or not dossier:
        return f
    return f"{dossier.rstrip('/')}/{f}"


def analyser(commande):
    """(fichiers lus, recherches, vrai si la commande n'est qu'une seule recherche)."""
    lectures, recherches, dossier, autres = [], [], "", 0
    for suite in decouper(commande or ""):
        mots = suite[0]
        while mots and (mots[0] in ("do", "then", "else", "{", "!", "time", "sudo", "command")
                        or re.fullmatch(r"\w+=.*", mots[0], re.S)):
            mots = mots[1:]
        if not mots:
            continue
        nom = mots[0].lower().removesuffix(".exe")
        if nom == "cd":
            cible = mots[1] if len(mots) > 1 else ""
            dossier = "" if "$" in cible else _chemin(dossier, cible)
            continue
        options, libres = _arguments(nom, mots[1:])
        bouts = " | ".join(" ".join(s) for s in suite[1:] if s[0] in ("head", "tail", "sed", "cut", "grep"))
        if nom in ("grep", "egrep") and libres[:1] == ["^$"] and any(o.startswith("-") and "v" in o for o, _ in options):
            nom, libres = "cat", libres[1:]  # « grep -v '^$' fichier » : lecture sans les lignes vides
        if nom in LECTEURS:
            portion = ""
            if nom == "sed":
                script = next((v for o, v in options if o == "-e"), None) or (libres.pop(0) if libres else "")
                if any(o.startswith("-") and "i" in o for o, _ in options):
                    autres += 1  # « sed -i » modifie, il ne lit pas
                    continue
                plages = re.findall(r"(\d+)(?:,(\d+|\$))?p", script)
                portion = "lignes " + ", ".join(a + (f" à {'la fin' if b == '$' else b}" if b else "") for a, b in plages) \
                    if plages else f"filtre sed {script}"
            elif nom in ("head", "tail"):
                combien = " ".join(f"{o} {v}".strip() if v else o for o, v in options) or "-n 10"
                portion = f"{nom} {combien}"
            portion = ", puis ".join(x for x in (portion, bouts) if x)
            for f in libres:
                if "$" not in f and "`" not in f:
                    lectures.append({"fichier": _chemin(dossier, f), "portion": portion or "en entier"})
            autres += 1
        elif nom in CHERCHEURS:
            noms_options = "".join(o for o, _ in options if o.startswith("-") and not o.startswith("--"))
            if nom == "find":
                motifs = [b for avant, a, b in zip(mots, mots[1:], mots[2:])
                          if a in ("-name", "-iname", "-path", "-regex") and avant not in ("-not", "!")]
                ou = [m for m in mots[1:2] if not m.startswith("-")]
            else:
                motifs = [v for o, v in options if o == "-e"] or libres[:1]
                ou = libres if any(o == "-e" for o, _ in options) else libres[1:]
            if not motifs:
                autres += 1
                continue
            limite = next((int(m.group(1)) for s in suite[1:] if s[0] == "head"
                           for m in [re.search(r"-n?\s*(\d+)$", " ".join(s))] if m), None)
            recherches.append({
                "mots": " | ".join(motifs), "ou": " ".join(_chemin(dossier, x) for x in ou) or dossier or ".",
                "_comptable": nom == "find" or not set("cq") & set(noms_options), "_limite": limite,
                "_contexte": nom != "find" and any(o[:2] in ("-A", "-B", "-C") for o, _ in options)})
        elif nom not in ("echo", "date", "pwd", "true"):
            autres += 1
    echos = bool(re.search(r"(^|[;&\n])\s*(echo|date|pwd)\b", commande or ""))
    return lectures, recherches, len(recherches) == 1 and not autres and not echos


# ------------------------------------------------------------- lignes du journal

ETATS = {"running": "en cours", "pending": "en attente", "cancelled": "annulée", "interrupted": "interrompue",
         "declined": "refusée"}
ANTIGRAVITY = re.compile(r"^Showing (.+?)(?:\.$|\.\n|\n|$)")


def _lecture(d, sortie):
    entree, o = d.get("input") or {}, d.get("output")
    r = {"fichier": entree.get("file_path") or entree.get("path") or entree.get("Path") or "?"}
    f = o.get("file") if isinstance(o, dict) else None
    if isinstance(f, dict) and isinstance(f.get("content"), str):
        debut, lues = f.get("startLine"), f.get("numLines")
        if debut and lues is not None:
            r.update(premiere_ligne=debut, derniere_ligne=debut + lues - 1, lignes_du_fichier=f.get("totalLines"))
        r["caracteres"] = len(f["content"])
    elif isinstance(o, dict) and o.get("type") not in (None, "text"):
        r["media"] = {"image": "image", "pdf": "PDF"}.get(o["type"], o["type"])
    elif isinstance(o, str):
        m = ANTIGRAVITY.match(o)
        media = re.search(r"binary file of type ([\w/.+-]+)", o)
        if m:
            r["portion"] = m.group(1)
        if media:
            r["media"] = media.group(1)
        else:
            r["caracteres"] = len(o)
            numeros = re.findall(r"^ *(\d+)[\t→]", o, re.M)  # sous-agent Claude : texte déjà numéroté
            if numeros and re.match(r" *\d+[\t→]", o):
                r.update(premiere_ligne=int(numeros[0]), derniere_ligne=int(numeros[-1]))
    elif o is not None:
        r["caracteres"] = len(sortie)
    return r


def _resultats(o, sortie):
    if isinstance(o, dict):
        for cle in ("numMatches", "numLines", "numFiles"):
            if isinstance(o.get(cle), int) and (o[cle] or cle == "numFiles"):
                return o[cle]
        for cle in ("filenames", "results", "matches"):
            if isinstance(o.get(cle), list):
                return len(o[cle])
    return None


def _action(e, d):
    """Élément T3 -> mesures de l'action, ou None si ce n'en est pas une (message, réflexion…)."""
    t, sortie = d.get("type"), sortie_outil(d.get("output"))
    a = {"statut": ETATS.get(d.get("status")) or ("plantée" if e.get("echec") else "réussie"), "duree_s": e.get("duree")}
    if t == "command_execution":
        lectures, recherches, seule = analyser(d.get("input"))
        lignes = [x for x in sortie.split("\n") if x.strip()]
        for r in recherches:
            comptable, limite, contexte = r.pop("_comptable"), r.pop("_limite"), r.pop("_contexte")
            r["resultats"] = None
            if seule and comptable:
                trouvees = [x for x in lignes if re.match(r"(?:[^:]+:)?\d+:", x)] if contexte else lignes
                r["resultats"] = 0 if a["statut"] == "plantée" and re.match(r"(Error: )?Exit code 1\b", sortie) else len(trouvees)
                if limite and r["resultats"] >= limite:
                    r["resultats_coupes"] = True
        code = d.get("exitCode")
        if code is None:
            m = re.match(r"(?:Error: )?Exit code (\d+)", sortie)
            code = int(m.group(1)) if m else None
        a = {"action": "commande", "commande": d.get("input") or "", **a, "code": code, "caracteres": len(sortie),
             "lectures": lectures, "recherches": recherches}
    elif t == "compaction":
        texte = next((c for n, c in e["sections"] if n == "Résumé gardé"), e.get("texte") or "")
        a = {"action": "compactage", **a, "contexte_avant": d.get("beforeTokenCount"),
             "contexte_apres": d.get("afterTokenCount"), "resume": texte or None, **({"resume_chiffre": True} if e.get("chiffre") else {})}
    elif t in ("file_search", "web_search"):
        a = {"action": "recherche", "mots": d.get("pattern") or " | ".join(d.get("patterns") or []),
             "ou": "web" if t == "web_search" else d.get("path") or "", "resultats": len(d.get("results") or []), **a}
    elif t == "file_change":
        a = {"action": "modification", "fichier": d.get("fileName") or "?", **a}
    elif t == "subagent":
        a = {"action": "sous-agent", "nom": d.get("title") or "Sous-agent", **a}
    elif t == "dynamic_tool":
        nom, entree = d.get("toolName") or "outil", d.get("input") if isinstance(d.get("input"), dict) else {}
        if nom.lower() in ("read", "view_file", "read_file", "notebookread"):
            a = {"action": "lecture", **_lecture(d, sortie), **a}
        elif re.search(r"grep|glob|search|find", nom, re.I) and nom != "ToolSearch":
            mots = next((entree[k] for k in ("pattern", "query", "Query", "Pattern", "regex") if entree.get(k)), "?")
            a = {"action": "recherche", "outil": nom, "mots": str(mots), "ou": str(entree.get("path") or entree.get("glob") or ""),
                 "resultats": _resultats(d.get("output"), sortie), **a, "caracteres": len(sortie)}
        else:
            a = {"action": "outil", "nom": nom.replace("mcp__", "").replace("__", " · "), **a, "caracteres": len(sortie)}
    else:
        return None
    if e.get("recu") is not None:
        a["caracteres_recus"] = e["recu"]
        if e.get("ensemble"):
            a["actions_rendues_ensemble"] = e["ensemble"]
        if e.get("medias"):
            if a["action"] == "lecture":
                a.setdefault("media", "image")
            a.pop("caracteres", None)
            a.pop("caracteres_recus", None)
    return a


def usage_tour(tour_agent):
    """Jetons d'un tour selon T3 : (lus, relus du cache, écrits), ou None s'il ne les a pas."""
    u = tour_agent.get("turnTokenUsage") or {}
    if u.get("inputTokens") is None:
        return None
    relus = u.get("cachedInputTokens") or 0
    return max(0, u["inputTokens"] - relus), relus, u.get("outputTokens") or 0


def fin_reelle(tour, appels):
    """T3 arrondit à la seconde la fin des tours de Codex : la dernière réponse, comptée juste après, est bien du même tour."""
    fin = tour.get("completedAt")
    if fin and fin.endswith(".000Z"):
        apres = min((a["quand"] for a in appels if a["quand"] > fin), default=None)
        if apres and secondes(fin, apres) < 5:
            return apres
    return fin


def effort(appel):
    """Effort réellement utilisé pour une réponse, None si l'agent ne l'a pas noté. Antigravity l'écrit au bout du nom du modèle."""
    m = re.search(r"-(minimal|low|medium|high|xhigh|max)$", appel.get("modele") or "")
    return appel.get("effort") or (m and m[1])


def efforts(appels):
    """Résumé des efforts utilisés, dans l'ordre : « medium », ou « high (12 réponses), medium (3) » s'il a changé. Vide si rien n'est noté."""
    vus = Counter(effort(a) or "non noté" for a in sorted(appels, key=lambda a: a["quand"]) if a.get("modele") != "<synthetic>")
    if set(vus) <= {"non noté"}:
        return ""
    return next(iter(vus)) if len(vus) == 1 else ", ".join(f"{e} ({nombre(n)} réponse{'s' * (n > 1)})" for e, n in vus.items())


def contexte(tours_agent, fils_agent=()):
    """Contexte d'un fil d'après T3 : tailles maximales, seuils de compactage automatique, et le plus grand contexte en fin de tour."""
    us = [d["tokenUsage"] for d in sorted(tours_agent, key=lambda d: d.get("startedAt") or "") if d.get("tokenUsage")]
    us += [d["contextUsage"] for d in fils_agent if d.get("contextUsage")]  # Antigravity ne le donne que là
    suite = lambda cle: list(dict.fromkeys(u[cle] for u in us if u.get(cle)))
    return {"max": suite("maxTokens"), "seuils": suite("autoCompactThreshold"), "plein": max((u.get("usedTokens") or 0 for u in us), default=0)}


def limites(contexte):
    """« 1 000 000, compacté à 217 000 ». Vide si T3 ne donne rien."""
    ou = lambda l: " puis ".join(map(nombre, l))
    return ", ".join([ou(contexte["max"])] * bool(contexte["max"]) + [f"compacté à {ou(contexte['seuils'])}"] * bool(contexte["seuils"]))


def usage_appels(appels, debut=None, fin=None):
    dedans = [a for a in appels if (not debut or a["quand"] >= debut) and (not fin or a["quand"] <= fin)]
    return tuple(sum(a[k] for a in dedans) for k in ("lus", "relus", "ecrits")) if dedans else None


def actions(chat, elements, bruts, appels, tours, tours_agent):
    """Toutes les lignes du journal pour un fil, dans l'ordre."""
    lignes, dernieres = [], []
    numeros = {d["id"]: d.get("ordinal") for d in tours}
    for e in elements:
        d = bruts.get(e["id"])
        a = _action(e, d) if d else None
        if not a:
            continue
        lignes.append({"quand": e["quand"], "chat": chat, "repere": e["ref"], "tour": numeros.get(d.get("runId")), **a})
        # Le fichier ouvert juste après une recherche : la prochaine lecture, avant toute autre recherche.
        lus = [a["fichier"]] if a["action"] == "lecture" else [x["fichier"] for x in a.get("lectures", [])]
        if lus:
            for r in dernieres:
                r["fichier_ouvert_apres"], r["ouvert_au_repere"] = lus[0], e["ref"]
            dernieres = []
        nouvelles = [lignes[-1]] if a["action"] == "recherche" else a.get("recherches", [])
        if nouvelles:
            dernieres = nouvelles
            for r in nouvelles:
                r["fichier_ouvert_apres"] = None
    for x in appels:
        lignes.append({"quand": x["quand"], "chat": chat, "action": "jetons", "modele": x["modele"], "effort": effort(x), "jetons_lus": x["lus"],
                       "jetons_relus_du_cache": x["relus"], "jetons_ecrits": x["ecrits"]})
    demandes = {}
    for e in elements:
        if e["genre"] == "utilisateur" and bruts.get(e["id"]):
            demandes.setdefault(bruts[e["id"]].get("runId"), e)
    for d in tours:
        debut, fin = d.get("startedAt") or d.get("requestedAt"), fin_reelle(d, appels)
        demande = demandes.get(d["id"])
        lignes.append({"quand": debut, "chat": chat, "action": "début du tour", "tour": d.get("ordinal"),
                       "demande": demande["texte"] if demande else None, "repere": demande["ref"] if demande else None})
        if not fin:
            continue
        jetons = next((usage_tour(x) for x in tours_agent if usage_tour(x) and debut <= (x.get("startedAt") or "") <= fin), None)
        place = next((x["tokenUsage"] for x in tours_agent if x.get("tokenUsage") and debut <= (x.get("startedAt") or "") <= fin), {})
        source = "T3" if jetons else "journal de l'agent"
        jetons = jetons or usage_appels(appels, debut, fin)
        lignes.append({"quand": fin, "chat": chat, "action": "fin du tour", "tour": d.get("ordinal"),
                       "statut": {"completed": "terminé", "interrupted": "interrompu", "failed": "planté"}.get(d.get("status"), d.get("status")),
                       "duree_s": secondes(debut, fin), "effort": efforts([a for a in appels if debut <= a["quand"] <= fin]) or None,
                       **{nom: place[k] for nom, k in (("contexte", "usedTokens"), ("contexte_max", "maxTokens"),
                                                       ("seuil_compactage", "autoCompactThreshold")) if place.get(k)},
                       **(dict(zip(("jetons_lus", "jetons_relus_du_cache", "jetons_ecrits"), jetons), source_jetons=source) if jetons else {})})
    return lignes


# ---------------------------------------------------------------------- rendu

def _taille(a):
    if a.get("media"):
        return a["media"]
    if a.get("caracteres") is None:
        return ""
    texte, recu = f"{nombre(a['caracteres'])} caractères", a.get("caracteres_recus")
    if recu is not None and recu < a["caracteres"] * 0.9:
        n = a.get("actions_rendues_ensemble")
        texte += f", mais l'IA n'en a reçu que {nombre(recu)}" + (f" environ ({n} actions rendues ensemble, puis coupées)" if n else "")
    return texte


def _recherche(r):
    n = r.get("resultats")
    combien = "nombre de résultats non isolable" if n is None else f"{nombre(n)} résultat{'s' * (n > 1)}" \
        + (" (liste coupée)" if r.get("resultats_coupes") else "")
    suite = f"a ouvert ensuite {r['fichier_ouvert_apres']} [{r['ouvert_au_repere']}]" if r.get("fichier_ouvert_apres") \
        else "aucun fichier ouvert ensuite"
    return f"« {resume(r['mots'], 200)} »" + (f" dans {resume(r['ou'], 200)}" if r.get("ou") else "") + f" · {combien} · {suite}"


def _jetons(a):
    if a.get("jetons_lus") is None:
        return "jetons non fournis"
    return f"jetons : {nombre(a['jetons_lus'])} lus, {nombre(a['jetons_relus_du_cache'])} relus du cache, {nombre(a['jetons_ecrits'])} écrits"


def _ligne(a):
    t = a["action"]
    temps = duree(a["duree_s"]) if a.get("duree_s") is not None else ""
    statut = a.get("statut") if a.get("statut") != "réussie" or t == "commande" else ""
    details, dessous = [], []
    if t == "lecture":
        if a.get("premiere_ligne"):
            total = f" sur {nombre(a['lignes_du_fichier'])}" if a.get("lignes_du_fichier") else ""
            details.append(f"lignes {a['premiere_ligne']} à {a['derniere_ligne']}{total}")
        details += [a.get("portion"), _taille(a), statut]
        tete = f"Lecture : {a['fichier']}"
    elif t == "recherche":
        tete, details = f"Recherche : {_recherche(a)}", [statut]
    elif t == "commande":
        tete = f"Commande : `{resume(a['commande'], 300).replace('`', chr(39))}`"
        code = f" (code {a['code']})" if a.get("code") else ""
        details = [temps, a["statut"] + code, "affiché : " + (_taille(a) or "rien")]
        dessous = [f"a lu {x['fichier']} ({x['portion']})" for x in a["lectures"]] \
            + [f"a cherché {_recherche(x)}" for x in a["recherches"]]
    elif t == "compactage":
        tete = f"Compactage : contexte de {nombre(a['contexte_avant'])} à {nombre(a['contexte_apres'])} jetons"
        garde = "résumé chiffré par Codex, messages gardés" if a.get("resume_chiffre") else "résumé gardé"
        details = [temps, f"{garde} : {nombre(a['resume_caracteres'])} caractères, dans `{a['resume_fichier']}`"
                   if a.get("resume_fichier") else "résumé non disponible"]
    elif t == "jetons":
        tete, details = _jetons(a)[0].upper() + _jetons(a)[1:], [a.get("effort") and f"effort {a['effort']}"]
    elif t == "début du tour":
        tete = f"DÉBUT DU TOUR {a['tour']}" + (f" : {resume(a['demande'], 200)}" if a.get("demande") else "")
    elif t == "fin du tour":
        tete, details = f"FIN DU TOUR {a['tour']}", [a["statut"], temps, a.get("effort") and f"effort {a['effort']}", _jetons(a),
                                                               a.get("contexte") and a.get("contexte_max") and
                                                               f"contexte : {nombre(a['contexte'])} sur {nombre(a['contexte_max'])}"
                                                               + (f", compacté à {nombre(a['seuil_compactage'])}" if a.get("seuil_compactage") else "")]
    elif t == "modification":
        tete, details = f"Modification : {a['fichier']}", [statut]
    elif t == "sous-agent":
        tete, details = f"Sous-agent : {a['nom']}", [temps, statut]
    else:
        tete, details = f"Outil : {a['nom']}", [temps, _taille(a), statut]
    repere = a.get("repere") or a["chat"]
    return [f"- {heure(a['quand'])} [{repere}] " + " · ".join(x for x in [tete, *details] if x)] + [f"  - {x}" for x in dessous]


def rediger(titre, chats, lignes, avertissement=""):
    """(journal.md, journal.jsonl) à partir des lignes de tous les fils."""
    lignes = sorted((a for a in lignes if a.get("quand")), key=lambda a: a["quand"])
    l = [f"# Journal des actions : {titre}", "", *([avertissement, ""] if avertissement else []),
         "Une ligne par action, tous fils mélangés, dans l'ordre. Le même contenu, filtrable, est dans `journal.jsonl`.",
         "Ce journal est fait de l'extérieur, après coup : rien n'a été ajouté au contexte de l'IA.", "",
         "Entre crochets, le chat qui a agi (et le repère de l'étape dans son déroulé) :", ""]
    l += [f"- `{k}` : {v}" for k, v in chats.items()]
    l += ["", "- **Caractères** : la taille de ce que l'action a renvoyé. Les sorties trop longues sont coupées : quand l'IA "
          "en a reçu nettement moins, c'est écrit.",
          "- **Jetons** : une ligne par réponse de l'IA, et le total à chaque fin de tour. « Lus » = nouveaux, "
          "« relus du cache » = déjà envoyés avant et refacturés moins cher.",
          "- **a lu / a cherché** sous une commande : déduit du texte de la commande (`cat`, `sed`, `grep`…). Les fichiers "
          "désignés par une variable n'y sont pas, et le nombre de résultats n'est donné que si la commande ne fait que chercher.", ""]
    jour = None
    for a in lignes:
        j = heure(a["quand"], "%d/%m/%Y")
        if j != jour:
            l += ["", f"## {j}", ""]
            jour = j
        l += _ligne(a)
    brut = []
    for a in lignes:
        d = local(a["quand"])
        brut.append(json.dumps({"heure": d.isoformat(timespec="seconds") if d else a["quand"],
                                **{k: v for k, v in a.items() if k != "quand"}}, ensure_ascii=False))
    return "\n".join(l) + "\n", "\n".join(brut) + "\n"
