"""Prépare une copie des conversations de ce PC, à importer dans T3 Chat Saver sur un autre.

    python transfert.py <dossier> [--t3]        (--t3 : sans les conversations de Claude Desktop)

Rien n'est modifié ici : tout est lu, puis écrit dans « <dossier>/T3 Chat Saver - <nom du PC> ». Des journaux de Claude, de Codex
et d'Antigravity, on ne garde que les messages et les actions : ni clés, ni réglages, ni identifiants de connexion.
Ce fichier se suffit à lui-même : on peut le lancer sur un PC où l'appli n'est pas installée.
"""
import json
import os
import re
import shutil
import sqlite3
import sys
import tempfile
import time
import urllib.parse
from contextlib import closing
from pathlib import Path

T3 = Path.home() / ".t3" / "userdata"
SESSIONS = Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude") / "projects"
CODEX = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex")
UTILES = (b'"type":"assistant"', b'"type":"user"', b'"type":"queued_command"', b'"subtype":"compact_boundary"', b'"type":"custom-title"')
# Seules ces tables de T3 sont copiées : la base contient aussi des codes d'appairage et des sessions de connexion.
PROJ = "orchestration_v2_projection_"
TABLES = [PROJ + x for x in ("threads", "turn_items", "messages", "runs", "provider_turns", "subagents", "plans", "runtime_requests",
                             "context_handoffs", "provider_threads", "context_transfers")] + ["orchestration_events"]
ORIGINES = {"claude-desktop", "t3-code"}
CHAMPS = ("cliSessionId", "title", "cwd", "originCwd", "isArchived", "lastActivityAt")


def dossiers_fiches():
    """Dossiers où Claude Desktop range le titre et le projet de ses sessions."""
    local, roaming = Path(os.environ.get("LOCALAPPDATA") or "."), Path(os.environ.get("APPDATA") or ".")
    bases = [roaming / "Claude", *local.glob("Claude-Data/*"), *local.glob("Packages/Claude_*/LocalCache/Roaming/Claude")]
    return [b / "claude-code-sessions" for b in bases if (b / "claude-code-sessions").is_dir()]


def origine(fichier):
    """Programme qui a créé cette session Claude (« claude-desktop », « t3-code »…), None si elle est encore vide."""
    with open(fichier, "rb") as s:
        for n, ligne in enumerate(s):
            m = re.search(rb'"entrypoint":"([\w-]+)"', ligne)
            if m:
                return m.group(1).decode()
            if n > 2000:
                return "inconnue"
    return None


def journaux_codex(dossier):
    """Identifiant de session -> journal de Codex, sessions archivées comprises."""
    trouves = [*Path(dossier).glob("sessions/**/rollout-*.jsonl"), *Path(dossier).glob("archived_sessions/**/rollout-*.jsonl")]
    return {f.stem[-36:]: f for f in trouves}


def journaux_antigravity(t3):
    """Identifiant de conversation -> journal qu'Antigravity tient quand T3 le lance."""
    return {**{f.stem: f for f in Path(t3).glob("antigravity/*.jsonl")},  # rangement d'une copie
            **{f.parents[2].name: f for f in
               Path(t3).glob("providers/antigravity/*/antigravity-acp/brain/*/.system_generated/logs/transcript_full.jsonl")}}


def abreger(x):
    """Retire les contenus chiffrés et les images, illisibles et lourds : seule leur taille reste."""
    if isinstance(x, list):
        return [abreger(y) for y in x]
    if isinstance(x, dict):
        lourd = lambda k, v: isinstance(v, str) and (k == "encrypted_content" or v.startswith("data:")) and not re.fullmatch(r"<\d+ caractères>", v)
        return {k: f"<{len(v)} caractères>" if lourd(k, v) else abreger(v) for k, v in x.items()}
    return x


def alleger_codex(ligne):
    """Ligne d'un journal de Codex réduite à ce qui sert ici, None si elle ne sert pas (consignes, compte, contenus déjà dans T3)."""
    try:
        d = json.loads(ligne)
        p, genre = d.get("payload") or {}, d.get("type")
        sorte = p.get("type")
        if genre == "session_meta":
            p = {k: p[k] for k in ("id", "forked_from_id", "parent_thread_id", "timestamp") if k in p}
        elif genre == "turn_context":
            p = {k: p[k] for k in ("turn_id", "model", "effort") if k in p}
        elif genre == "compacted":
            suite = [x for x in p.get("replacement_history") or [] if x.get("type") != "additional_tools" and x.get("role") not in ("developer", "system")]
            p = {"message": p.get("message"), "replacement_history": abreger(suite)}
        elif genre == "event_msg" and sorte == "token_count":
            p = {"type": sorte, "info": p.get("info")}
        elif genre == "event_msg" and sorte == "item_completed":
            garde = {k: v for k, v in (p.get("item") or {}).items() if k in ("id", "type", "status", "exit_code", "tool", "kind")}
            p = {**{k: v for k, v in p.items() if k != "item"}, "item": garde}
        elif genre == "response_item" and sorte in ("function_call", "function_call_output", "custom_tool_call", "custom_tool_call_output"):
            p = abreger(p)
        else:
            return None
        return (json.dumps({**d, "payload": p}, ensure_ascii=False, separators=(",", ":")) + "\n").encode()
    except (ValueError, AttributeError, TypeError):
        return None


def lire_seule(base):
    return sqlite3.connect("file:" + urllib.parse.quote(Path(base).as_posix(), safe="/:") + "?mode=ro", uri=True, timeout=10)


def copier_t3(base, cible):
    """Copie les conversations de T3, en une seule lecture cohérente même si T3 est ouvert. Renvoie leur nombre."""
    with closing(sqlite3.connect(cible)) as c, closing(lire_seule(base)) as s:
        s.execute("begin")
        presentes = {r[0] for r in s.execute("select name from sqlite_master where type='table'")}
        for table in [t for t in TABLES if t in presentes] + ["projection_projects"]:
            colonnes = "project_id, title, workspace_root" if table == "projection_projects" else "*"
            lignes = s.execute(f"select {colonnes} from {table}")
            noms = [d[0] for d in lignes.description]
            c.execute(f"create table {table} ({', '.join(noms)})")
            c.executemany(f"insert into {table} values ({', '.join('?' * len(noms))})", lignes)
            for cle in {"thread_id", "source_thread_id", "target_thread_id"} & set(noms):
                c.execute(f"create index {table}_{cle} on {table} ({cle})")
        c.commit()
        return c.execute(f"select count(*) from {PROJ}threads").fetchone()[0]


def poser(cible, ecrire, date=None):
    """Écrit à côté puis met en place : une copie interrompue ne laisse jamais de fichier à moitié écrit."""
    cible.parent.mkdir(parents=True, exist_ok=True)
    tmp = cible.with_name(cible.name + ".tmp")
    ecrire(tmp)
    if date:
        os.utime(tmp, ns=(date, date))
    os.replace(tmp, cible)


def copier_neuf(source, cible, ecrire):
    """Ne refait pas ce qu'une copie précédente a déjà pris."""
    date = source.stat().st_mtime_ns
    if not cible.exists() or abs(cible.stat().st_mtime_ns - date) >= 2_000_000_000:
        poser(cible, ecrire, date)


def exporter(dossier, t3=T3, sessions=SESSIONS, fiches=None, avance=lambda texte: None, codex=CODEX, origines=ORIGINES):
    nom = re.sub(r"[^\w .-]", "", os.environ.get("COMPUTERNAME") or "PC")
    racine, bilan = Path(dossier) / f"T3 Chat Saver - {nom}", {"pc": nom, "t3": 0, "sessions": 0, "sous_agents": 0, "ignorees": {}, "octets": 0,
                                                                    "codex": 0, "antigravity": 0}
    base = Path(t3) / "statev2.sqlite"
    if base.exists():
        avance("Copie de la base de T3")
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as t:
            copie = Path(t) / "t3.sqlite"
            bilan["t3"] = copier_t3(base, copie)
            poser(racine / "t3.sqlite", lambda tmp: shutil.copyfile(copie, tmp))
            with closing(sqlite3.connect(copie)) as c:  # seulement les sessions lancées par T3
                liens = [json.loads(r[0]) for r in c.execute(f"select payload_json from {PROJ}provider_threads")]
        ids = {(d.get("driver"), (d.get("nativeThreadRef") or {}).get("nativeId")) for d in liens}
        for ident, source in journaux_codex(codex).items():
            if ("codex", ident) in ids:
                def filtrer(tmp):
                    with open(source, "rb") as s, open(tmp, "wb") as sortie:
                        sortie.writelines(x for x in map(alleger_codex, s) if x)
                copier_neuf(source, racine / "codex" / "sessions" / source.name, filtrer)
                bilan["codex"] += 1
                avance(f"Session Codex {bilan['codex']}")
        for ident, source in journaux_antigravity(t3).items():
            if ("antigravity", ident) in ids:
                copier_neuf(source, racine / "antigravity" / f"{ident}.jsonl", lambda tmp: shutil.copyfile(source, tmp))
                bilan["antigravity"] += 1
        for f in (Path(t3) / "attachments").glob("*"):
            cible = racine / "attachments" / f.name
            if f.is_file() and not cible.exists():
                poser(cible, lambda tmp: shutil.copyfile(f, tmp))

    for f in sorted(Path(sessions).glob("*/*.jsonl")):
        qui = origine(f)
        if qui not in origines:
            bilan["ignorees"][str(qui)] = bilan["ignorees"].get(str(qui), 0) + 1
            continue
        bilan["sessions"] += 1
        avance(f"Session {bilan['sessions']}")
        agents = sorted((f.with_suffix("") / "subagents").glob("agent-*"))
        bilan["sous_agents"] += sum(a.suffix == ".jsonl" for a in agents)
        for source in [f, *agents]:
            def filtrer(tmp):
                with open(source, "rb") as s, open(tmp, "wb") as c:
                    c.writelines(x for x in s if x.endswith(b"\n") and any(u in x for u in UTILES))
            copier_neuf(source, racine / "projects" / source.relative_to(sessions),
                        filtrer if source.suffix == ".jsonl" else lambda tmp: shutil.copyfile(source, tmp))

    titres = []
    for d in dossiers_fiches() if fiches is None else fiches:
        for f in Path(d).glob("*/*/local_*.json"):
            try:
                x = json.loads(f.read_text("utf-8"))
                titres.append({k: x[k] for k in CHAMPS if k in x})
            except (OSError, ValueError):
                pass
    poser(racine / "fiches.json", lambda tmp: tmp.write_text(json.dumps(titres, ensure_ascii=False), "utf-8"))
    bilan["octets"] = sum(f.stat().st_size for f in racine.rglob("*") if f.is_file())
    bilan["date"] = time.strftime("%Y-%m-%dT%H:%M:%S")
    poser(racine / "pc.json", lambda tmp: tmp.write_text(json.dumps(bilan, ensure_ascii=False), "utf-8"))  # en dernier : copie complète
    return racine, bilan


def trouver(dossier):
    """Copies contenues dans un dossier choisi : lui-même, ou ceux qu'il contient."""
    dossier = Path(dossier)
    return [d for d in [dossier, *(x for x in dossier.iterdir() if x.is_dir())] if (d / "pc.json").is_file()]


if __name__ == "__main__":
    choix = [x for x in sys.argv[1:] if x != "--t3"]
    if len(choix) != 1:
        sys.exit(__doc__)
    seul = "--t3" in sys.argv
    ou, resultat = exporter(choix[0], fiches=[] if seul else None, origines={"t3-code"} if seul else ORIGINES)
    print(ou)
    print(json.dumps(resultat, ensure_ascii=False))
