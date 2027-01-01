"""Vérifie les cas rares avec une fausse base T3 : python -m unittest"""
import io
import json
import os
import re
import shutil
import sqlite3
import tempfile
import unittest
import zipfile
from argparse import Namespace
from contextlib import closing
from datetime import datetime, timedelta
from pathlib import Path
from unittest import mock

import journal
import maj
import t3save
import transfert

OPUS = {"instanceId": "claudeAgent", "model": "opus", "options": []}
CODEX = {"instanceId": "codex", "model": "gpt", "options": [{"id": "effort", "value": "high"}]}


class FausseBase:
    def __init__(self, chemin):
        self.c, self.seq = sqlite3.connect(chemin), 0
        self.c.execute("""create table orchestration_events(sequence integer, aggregate_kind text, stream_id text,
                          event_type text, occurred_at text, payload_json text)""")
        self.c.execute("create table projection_projects(project_id text, title text, workspace_root text)")
        for table, cle, fil in t3save.TABLES.values():
            colonnes = f"{cle} text primary key" + ("" if fil == cle else f", {fil} text")
            self.c.execute(f"create table {t3save.PROJ}{table}({colonnes}, payload_json text)")

    def mettre(self, genre, type_, **d):
        table, cle, fil = t3save.TABLES[genre]
        f = d["id"] if genre == "fil" else d["threadId"]
        self.seq += 1
        self.c.execute("insert into orchestration_events values(?,?,?,?,?,?)",
                       (self.seq, "thread", f, type_, d.get("startedAt") or "2026-01-01T10:00:00.000Z", json.dumps(d)))
        valeurs = (d["id"], json.dumps(d)) if genre == "fil" else (d["id"], f, json.dumps(d))
        self.c.execute(f"insert or replace into {t3save.PROJ}{table} values({','.join('?' * len(valeurs))})", valeurs)
        self.c.commit()

    def fil(self, i, titre, parent=None, **plus):
        self.mettre("fil", "thread.metadata-updated", id=i, title=titre, modelSelection=OPUS, createdAt="2026-01-01T10:00:00.000Z",
                    lineage={"parentThreadId": parent, "relationshipToParent": "subagent" if parent else None}, **plus)

    def element(self, i, minute, fil="fil-a", **d):
        self.mettre("element", "turn-item.updated", id=i, threadId=fil, startedAt=f"2026-01-01T10:{minute:02d}:00.000Z", **d)


class Base(unittest.TestCase):
    def setUp(self):
        t = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(t.cleanup)
        self.d = Path(t.name)
        self.t3 = FausseBase(self.d / "t3.sqlite")
        self.addCleanup(self.t3.c.close)
        self.app = t3save.Application(Namespace(source=self.d / "t3.sqlite", donnees=self.d, destination=self.d / "nas" / "saver",
                                                sessions=self.d / "sessions", codex=self.d / "codex"))
        self.t3.fil("fil-a", "Projet: test?")

    def elements(self, fil="fil-a"):
        self.app.capture.passer()
        with closing(self.app.archive.ouvrir()) as c:
            return {e["id"]: e for e in t3save.deroule(c, fil)}


class Cas(Base):
    def test_sortie_expiree_conservee(self):
        self.t3.element("x", 1, type="command_execution", input="ls", output="contenu précieux")
        self.elements()
        self.t3.element("x", 1, type="command_execution", input="ls", output="", outputExpired=True)
        self.assertIn(["Sortie", "contenu précieux"], self.elements()["x"]["sections"])
        self.assertNotIn("effacée", self.elements()["x"]["titre"])

    def test_element_retire_conserve(self):
        self.t3.element("x", 1, type="assistant_message", text="annulé")
        self.elements()
        self.t3.c.execute(f"delete from {t3save.PROJ}turn_items")
        self.t3.element("y", 2, type="assistant_message", text="suite")
        e = self.elements()
        self.assertTrue(e["x"]["retire"])
        self.assertFalse(e["y"]["retire"])

    def test_changement_agent_et_compactage(self):
        for n, m in enumerate((OPUS, OPUS, CODEX), 1):
            self.t3.mettre("tour", "run.created", id=f"r{n}", threadId="fil-a", ordinal=n, modelSelection=m,
                           requestedAt=f"2026-01-01T10:0{n}:00.000Z", status="completed")
        self.t3.element("c", 2, type="compaction", beforeTokenCount=367073, afterTokenCount=16753)
        e = self.elements()
        titres = [x["titre"] for x in e.values() if x["genre"] == "changement"]
        self.assertEqual(titres, ["Agent : claudeAgent · opus (effort non précisé)",
                                  "Changement d'agent : claudeAgent · opus (effort non précisé) → codex · gpt (effort high)"])
        self.assertEqual(e["c"]["genre"], "compactage")

    def test_type_inconnu_garde_tout(self):
        self.t3.element("z", 1, type="nouveaute_t3", secret_champ="valeur")
        self.assertIn("valeur", self.elements()["z"]["sections"][0][1])

    def test_journal_purge_avant_lancement(self):
        self.t3.element("x", 1, type="assistant_message", text="ancien")
        self.t3.c.execute("delete from orchestration_events where sequence < 2")
        self.t3.c.commit()
        self.assertEqual(self.elements()["x"]["texte"], "ancien")

    def test_envoi_nas(self):
        self.t3.element("x", 1, type="command_execution", input="ls", output="ligne\n" * 500)
        self.t3.fil("fil-b", "Aide", parent="fil-a")
        self.t3.element("s", 1, fil="fil-b", type="assistant_message", text="réponse du sous-agent")
        self.elements()
        self.app.verrou_envoi.acquire()
        self.app.capture_a_jour = lambda: None
        self.app._envoyer(None)
        self.assertFalse(self.app.envoi["ok"])  # dossier injoignable
        self.assertIn("injoignable", self.app.envoi["message"])

        nas = self.d / "nas" / "saver"
        nas.parent.mkdir()
        self.app.verrou_envoi.acquire()
        self.app._envoyer(None)
        self.assertTrue(self.app.envoi["ok"], self.app.envoi)
        self.assertEqual([x.name for x in nas.iterdir()], ["T3 Code"])
        dossiers = list(nas.glob("*/*/*"))
        self.assertEqual(len(dossiers), 1)
        self.assertTrue(dossiers[0].name.startswith("2026-01-01 Projet test ("))
        self.assertIn("réponse du sous-agent", next((dossiers[0] / "sous-agents").glob("*.md")).read_text("utf-8"))
        self.assertEqual(next((dossiers[0] / "sorties").iterdir()).read_text("utf-8"), "ligne\n" * 500)
        self.assertTrue(self.app.conversations()[0]["envoi"]["a_jour"])

        # Titre et projet changés : le dossier est déplacé, pas dupliqué.
        self.t3.c.execute("insert into projection_projects values('p1', 'Projet', 'Y:')")
        self.t3.fil("fil-a", "Nouveau nom", projectId="p1")
        self.elements()
        self.app.verrou_envoi.acquire()
        self.app._envoyer(None)
        self.assertEqual([x.relative_to(nas).as_posix().split(" (")[0] for x in nas.glob("*/*/*")],
                         ["T3 Code/Projet/2026-01-01 Nouveau nom"])
        self.assertEqual([x.name for x in (nas / "T3 Code").iterdir()], ["Projet"])

    def test_chemins_du_clic_droit(self):
        self.t3.fil("fil-b", "Aide", parent="fil-a")
        self.t3.element("s", 1, fil="fil-b", type="assistant_message", text="réponse du sous-agent")
        self.elements()
        dossier = self.app.chemin("fil-a")
        self.assertTrue((dossier / "A-LIRE-EN-PREMIER.md").is_file())
        self.assertIn("réponse du sous-agent", self.app.chemin("fil-b").read_text("utf-8"))
        self.assertEqual(self.app.chemin("fil-a", projet=True), dossier.parent)
        with self.assertRaisesRegex(OSError, "ne répond pas"):
            self.app.chemin("fil-a", copie=True)
        with self.assertRaisesRegex(OSError, "introuvable"):
            self.app.chemin("inconnu")

        nas = self.d / "nas" / "saver"
        nas.mkdir(parents=True)
        with self.assertRaisesRegex(OSError, "Pas encore de copie"):
            self.app.chemin("fil-a", copie=True)
        self.app.capture_a_jour = lambda: None
        self.app.verrou_envoi.acquire()
        self.app._envoyer(None)
        copie = self.app.chemin("fil-a", copie=True)
        self.assertEqual(copie.relative_to(nas).parts[0], "T3 Code")
        self.assertEqual(self.app.chemin("fil-b", copie=True).parent.parent, copie)
        ailleurs = copie.with_name(copie.name.replace("Projet test", "Autre nom"))  # rangée autrement par l'autre ordi
        copie.rename(ailleurs)
        self.assertEqual(self.app.chemin("fil-a", copie=True), ailleurs)

    def test_reglages(self):
        self.assertEqual(self.app.reglages, {"maj_auto": True, "maj_installer": False, "reduire": True, "prevenir": "echec"})
        for cle, valeur in (("maj_auto", 1), ("maj_auto", "oui"), ("prevenir", "parfois"), ("prevenir", True), ("destination", "x"), (None, None), ("demarrage", "oui")):
            self.assertFalse(self.app.regler(cle, valeur), (cle, valeur))
        self.assertTrue(self.app.regler("maj_installer", True))
        self.assertTrue(self.app.regler("prevenir", "toujours"))
        self.assertEqual((self.app.lire("maj_installer"), self.app.lire("prevenir"), self.app.lire("destination")), (True, "toujours", None))
        self.elements()
        self.app.documents.ecrire(self.app.conversations()[0])
        place = self.app.place_prise()
        self.assertEqual(place["conversations"], sum(f.stat().st_size for f in (self.d / "conversations").rglob("*") if f.is_file()))
        self.assertEqual(self.app.lieu("conversations"), self.d / "conversations")
        for nom in ("envoi", "ailleurs"):
            with self.assertRaises(OSError):
                self.app.lieu(nom)

    def test_lancer_avec_windows(self):
        self.app.lien = self.d / "Démarrage d'essai" / "T3 Chat Saver.lnk"
        self.app.lien.parent.mkdir()
        self.assertTrue(self.app.regler("demarrage", True))
        contenu = self.app.lien.read_bytes().replace(b"\0", b"")
        self.assertIn(b"pythonw.exe", contenu)
        self.assertIn(b't3save.py" --reduite', contenu)
        self.app.regler("demarrage", False)
        self.app.regler("demarrage", False)
        self.assertFalse(self.app.lien.exists())

    def test_prevenir_de_l_envoi(self):
        bulles = []
        self.app.prevenir = bulles.append

        def nuit(jour, ok, message="détail"):
            self.app.envoi.update(ok=ok, message=message)
            self.app.signaler_envoi(jour)
            return len(bulles)
        self.assertEqual([nuit("lundi", False), nuit("lundi", False), nuit("lundi", True), nuit("mardi", False), nuit("mercredi", None)], [1, 1, 1, 2, 2])
        self.app.regler("prevenir", "jamais")
        self.assertEqual(nuit("jeudi", False), 2)
        self.app.regler("prevenir", "toujours")
        self.assertEqual(nuit("vendredi", True), 3)

    def test_supprimee_n_est_plus_en_cours(self):
        self.t3.mettre("tour", "run.updated", id="r", threadId="fil-a", status="running", ordinal=1)
        self.elements()
        self.assertTrue(self.app.conversations()[0]["actif"])
        self.t3.fil("fil-a", "Projet: test?", deletedAt="2026-01-01T11:00:00.000Z")
        self.elements()
        self.assertFalse(self.app.conversations()[0]["actif"])

    def test_documents_sans_reecriture_inutile(self):
        ecrits = []
        self.app.documents.ecrire = lambda conv: ecrits.append(conv["rev_totale"])
        self.t3.mettre("tour", "run.updated", id="r", threadId="fil-a", status="running")

        def passer(minutes):
            self.app.rendus = {i: (rev, quand - minutes * 60) for i, (rev, quand) in self.app.rendus.items()}
            self.app.capture.passer()
            self.app.ecrire_documents()
            return len(ecrits)

        self.assertEqual(passer(0), 1)
        self.t3.element("x", 1, type="assistant_message", text="a")
        self.assertEqual(passer(5), 1)  # l'agent travaille encore : on attend
        self.assertEqual(passer(6), 2)  # au plus tard toutes les 10 minutes
        self.t3.mettre("tour", "run.updated", id="r", threadId="fil-a", status="completed")
        self.assertEqual(passer(2), 3)  # il a fini : tout de suite
        self.assertEqual(passer(60), 3)  # rien de neuf : rien à écrire

    def test_choix_du_dossier(self):
        self.t3.element("x", 1, type="assistant_message", text="a")
        self.elements()
        with closing(self.app.archive.ouvrir()) as c, c:
            t3save.ecrire_meta(c, "envoi:fil-a", {"date": "", "rev": 999})
        self.app.changer_destination(None)
        self.assertFalse(self.app.envoyer())  # aucun dossier : rien ne part, même la nuit
        self.app.noter("nuit", "2020-01-01T03:00:00")
        self.app.envoi_de_nuit()
        self.assertEqual(self.app.lire("nuit"), "2020-01-01T03:00:00")
        self.app.changer_destination(self.d / "conversations")
        self.assertIsNone(self.app.destination)  # pas dans les originaux
        self.app.changer_destination(self.d)
        self.assertEqual(self.app.destination, self.d / "T3 Chat Saver")
        self.assertIsNone(self.app.conversations()[0]["envoi"])  # nouveau dossier : tout est à renvoyer
        relance = t3save.Application(Namespace(source=self.d / "t3.sqlite", donnees=self.d, destination=None, sessions=self.d))
        self.assertEqual(relance.destination, self.d / "T3 Chat Saver")

    def session(self, nom, *lignes, origine="claude-desktop", sous=None):
        f = self.d / "projets" / "C--appli" / (f"{sous}/subagents/agent-{nom}.jsonl" if sous else f"{nom}.jsonl")
        f.parent.mkdir(parents=True, exist_ok=True)
        with open(f, "a", encoding="utf-8", newline="\n") as s:
            for d in lignes:
                s.write(json.dumps({"uuid": f"{nom}-{f.stat().st_size}-{s.tell()}", "cwd": "C:\\code\\appli", "entrypoint": origine,
                                    **d}, separators=(",", ":")) + "\n")
        return f

    def test_cote_claude(self):
        def ia(quand, *blocs, fin="tool_use", **d):
            return {"type": "assistant", "timestamp": quand, "effort": "high", "message": {
                "id": "msg" + quand, "model": "claude-x", "stop_reason": fin, "content": list(blocs),
                "usage": {"input_tokens": 10, "output_tokens": 5, "cache_read_input_tokens": 100}}, **d}

        def outil(i, nom, **entree):
            return {"type": "tool_use", "id": i, "name": nom, "input": entree}

        def rendu(quand, i, texte, erreur=False):
            return {"type": "user", "timestamp": quand, "message": {"role": "user", "content": [
                {"type": "tool_result", "tool_use_id": i, "content": texte, "is_error": erreur}]}}
        t = lambda s: f"2026-01-01T10:00:{s:02d}.000Z"
        f = self.session("aaaaaaaa-1", {"type": "custom-title", "customTitle": "Mon titre"},
                         {"type": "user", "timestamp": t(0), "origin": {"kind": "human"}, "message": {
                             "role": "user", "content": "Corrige le bug<system-reminder>caché</system-reminder>"}},
                         ia(t(2), {"type": "thinking", "thinking": "je cherche"}), ia(t(3), outil("o1", "Bash", command="ls", description="Liste")),
                         rendu(t(5), "o1", "Exit code 2\nrien", True), ia(t(6), outil("o2", "Edit", file_path="a.py", old_string="x", new_string="y\nz")),
                         rendu(t(7), "o2", "ok"), ia(t(8), outil("o3", "Agent", description="Aide", prompt="va")),
                         {"type": "attachment", "timestamp": t(9), "attachment": {
                             "type": "queued_command", "prompt": "et vite", "source_uuid": "q1", "timestamp": t(9), "origin": {"kind": "human"}}},
                         {"type": "system", "subtype": "compact_boundary", "timestamp": t(10), "compactMetadata": {"preTokens": 900, "postTokens": 90}},
                         {"type": "user", "timestamp": t(1), "isCompactSummary": True, "message": {"role": "user", "content": "le résumé"}})
        self.session("zz", {"type": "attachment", "timestamp": t(1), "isSidechain": True, "attachment": {"type": "queued_command", "prompt": "RAPPEL DU FIL",
                                "source_uuid": "q0", "isMeta": True, "forwardedIntent": {"source": "typed"}}},
                     {"type": "user", "timestamp": t(8), "isSidechain": True, "message": {"role": "user", "content": "va"}},
                     ia(t(9), {"type": "text", "text": "voilà"}, fin="end_turn", isSidechain=True), sous="aaaaaaaa-1")
        f.with_suffix("").joinpath("subagents", "agent-zz.meta.json").write_text('{"description": "Aide", "toolUseId": "o3"}', "utf-8")
        self.session("bbbbbbbb-2", {"type": "user", "timestamp": t(0), "message": {"role": "user", "content": "de T3"}}, origine="t3-code")
        self.app.capture.desktop.dossier = self.d / "projets"
        passer = lambda: (setattr(self.app.capture, "presse", True), self.app.capture.passer())
        cotes = lambda: [x for x in self.app.conversations() if x["cote"] == "claude"]

        passer()
        self.assertEqual(cotes(), [])  # coupé tant qu'on ne l'active pas
        self.app.activer("claude", True)
        os.utime(f, (1, 1))
        passer()
        self.assertEqual(cotes(), [])  # ce qui existait avant attend un réimport
        self.app.reimporter("claude")
        self.app.capture.passer()
        self.app.suivre_imports()
        self.assertEqual(self.app.imports["claude"]["nouvelles"], 1)
        conv, = cotes()
        self.assertEqual((conv["titre"], conv["projet"], len(conv["sous"]), conv["actif"]), ("Mon titre", "appli", 1, False))
        self.assertTrue(conv["importe"])
        with closing(self.app.archive.ouvrir()) as c:
            es = {e["id"]: e for e in t3save.deroule(c, conv["id"])}
            self.assertEqual([e["genre"] for e in es.values()], ["changement", "utilisateur", "reflexion", "commande", "fichier", "sousagent",
                                                                  "utilisateur", "compactage"])
            self.assertEqual(next(e["texte"] for e in es.values() if e["genre"] == "utilisateur"), "Corrige le bug")
            self.assertTrue(es["o1"]["echec"])
            self.assertEqual(es["o1"]["duree"], 2)
            self.assertIn("+2 −1", es["o2"]["titre"])
            self.assertEqual(es["o3"]["lien"], "claude-agent:zz")
            self.assertEqual(t3save.jetons(c, conv["id"])["sortie"], 20)
        d = self.app.documents.ecrire(conv)
        self.assertEqual(d.parent.parent.name, "Claude Desktop")
        self.assertIn("réimportée", (d / "A-LIRE-EN-PREMIER.md").read_text("utf-8"))
        self.assertIn("le résumé", next((d / "sorties").glob("resume-*.md")).read_text("utf-8"))

        nb = conv["nb"]
        self.session("aaaaaaaa-1", rendu(t(20), "o3", "fait"), ia(t(21), {"type": "text", "text": "Fini."}, fin="end_turn"))
        self.app.activer("claude", False)
        passer()
        self.assertEqual(cotes()[0]["nb"], nb)  # coupé : on n'écoute plus
        self.app.activer("claude", True)
        passer()
        self.assertEqual(cotes()[0]["nb"], nb + 1)  # rattrapé, sans doublon
        relance = t3save.Application(Namespace(source=self.d / "t3.sqlite", donnees=self.d, destination=None, sessions=self.d / "projets", fiches=[]))
        relance.capture.passer()
        self.assertEqual([x["nb"] for x in relance.conversations() if x["cote"] == "claude"], [nb + 1])

    def test_autre_ordi(self):
        self.t3.element("x", 1, type="command_execution", input="ls", output="là-bas")
        self.t3.c.execute("create table auth_pairing_links(credential text)")
        self.t3.c.execute("insert into auth_pairing_links values('CODE-SECRET')")
        self.t3.c.commit()
        quand = "2026-01-01T10:00:00.000Z"
        message = {"type": "user", "timestamp": quand, "message": {"role": "user", "content": "Bonjour"}}
        self.session("aaaaaaaa-1", message, {"type": "bridge-session", "cle": "CODE-SECRET"})
        self.session("cccccccc-3", message, origine="cli")
        fiches = self.d / "fiches" / "a" / "b"
        fiches.mkdir(parents=True)
        (fiches / "local_1.json").write_text(json.dumps({"cliSessionId": "aaaaaaaa-1", "title": "Titre", "jeton": "CODE-SECRET"}), "utf-8")
        racine, bilan = transfert.exporter(self.d / "cle", self.d, self.d / "projets", [self.d / "fiches"])
        self.assertEqual(bilan["t3"], 0)  # la base ne porte pas le nom attendu : rien à copier
        (self.d / "statev2.sqlite").write_bytes((self.d / "t3.sqlite").read_bytes())
        racine, bilan = transfert.exporter(self.d / "cle", self.d, self.d / "projets", [self.d / "fiches"])
        self.assertEqual((bilan["t3"], bilan["sessions"], bilan["ignorees"]), (1, 1, {"cli": 1}))
        self.assertFalse([f for f in racine.rglob("*") if f.is_file() and b"CODE-SECRET" in f.read_bytes()])

        local = FausseBase(self.d / "local.sqlite")
        self.addCleanup(local.c.close)
        local.c.commit()
        ici = t3save.Application(Namespace(source=self.d / "local.sqlite", donnees=self.d / "ici", destination=self.d / "nas2", sessions=self.d / "vide"))
        copie, = transfert.trouver(self.d / "cle")
        ici.capture.importer(copie, lambda x: None)
        self.assertEqual([c["titre"] for c in ici.conversations()], ["Projet: test?"])  # le côté Claude est coupé
        ici.activer("claude", True)
        for _ in range(2):  # la seconde fois ne change rien
            ici.capture.importer(copie, lambda x: None)
            ici.capture.passer()  # la capture normale ne change pas la provenance
            convs = {c["titre"]: c for c in ici.conversations()}
            self.assertEqual(sorted(convs), ["Projet: test?", "Titre"])
        for c in convs.values():
            self.assertEqual((c["pc"], c["actif"]), (bilan["pc"], False))
            self.assertIn("autre ordi", t3save.avertir(c))

    def test_deux_ordis_meme_dossier(self):
        self.t3.element("x", 1, type="assistant_message", text="au moment de l'import")
        self.t3.c.commit()
        (self.d / "statev2.sqlite").write_bytes((self.d / "t3.sqlite").read_bytes())
        transfert.exporter(self.d / "cle", self.d, self.d / "projets", [])
        local = FausseBase(self.d / "local.sqlite")
        self.addCleanup(local.c.close)
        local.c.commit()
        nas = self.d / "nas"
        ici = t3save.Application(Namespace(source=self.d / "local.sqlite", donnees=self.d / "ici", destination=nas, sessions=self.d / "vide"))
        ici.capture.importer(transfert.trouver(self.d / "cle")[0], lambda x: None)
        nas.mkdir()

        def envoyer(app, ident=None):
            app.capture_a_jour = lambda: None
            app.verrou_envoi.acquire()
            app._envoyer(ident)
            self.assertTrue(app.envoi["ok"], app.envoi)
            return app.envoi["message"]

        self.assertIn("1 conversation envoyée", envoyer(ici))
        with mock.patch.object(t3save.Documents, "FORMAT", 99):
            self.assertIn("1 conversation envoyée", envoyer(ici))  # l'autre ordi n'envoie rien : on continue ici

        # L'autre ordi envoie à son tour, avec un message et un titre plus récents.
        self.app.destination = nas
        self.t3.element("y", 2, type="assistant_message", text="la suite")
        self.t3.fil("fil-a", "Nouveau nom")
        self.elements()
        self.assertIn("1 conversation envoyée", envoyer(self.app))
        dossier, = nas.glob("*/*/*")
        avant = t3save.lister(dossier)
        self.assertEqual(envoyer(ici), "Rien de nouveau à envoyer")
        self.assertIn("l'autre ordi", envoyer(ici, "fil-a"))
        with mock.patch.object(t3save.Documents, "FORMAT", 99):
            self.assertEqual(envoyer(ici), "Rien de nouveau à envoyer")
        self.assertEqual([d for d in nas.glob("*/*/*")], [dossier])
        self.assertIn("Nouveau nom", dossier.name)
        self.assertEqual(t3save.lister(dossier), avant)
        shutil.rmtree(dossier)  # plus de copie du tout : la nôtre vaut mieux que rien
        self.assertIn("1 conversation envoyée", envoyer(ici))

    def test_creneau_de_nuit(self):
        self.assertEqual(t3save.creneau(datetime(2026, 1, 2, 2, 59), "03:00"), "2026-01-01T03:00:00")
        self.assertEqual(t3save.creneau(datetime(2026, 1, 2, 3, 0), "03:00"), "2026-01-02T03:00:00")

    def test_heure_choisie(self):
        maintenant = datetime.now()
        passee = f"{(maintenant - timedelta(minutes=2)):%H:%M}"
        self.app.envoi_de_nuit()  # premier lancement : note le passage en cours
        lances = []
        self.app.envoyer = lambda nuit: lances.append(nuit) or True
        self.app.changer_heure(passee)
        self.app.envoi_de_nuit()
        self.assertEqual(lances, [])  # régler l'heure ne déclenche rien
        self.app.noter("nuit", "2020-01-01T03:00:00")
        self.app.changer_heure("04:30")
        self.app.envoi_de_nuit()
        self.assertEqual(len(lances), 1)  # un envoi manqué reste à faire
        relance = t3save.Application(Namespace(source=self.d / "t3.sqlite", donnees=self.d, destination=None, sessions=self.d))
        self.assertEqual((relance.heure_envoi, relance.envoi_actif), ("04:30", True))
        self.app.activer_envoi(False)
        self.app.noter("nuit", "2020-01-01T03:00:00")
        self.app.envoi_de_nuit()
        self.assertEqual(len(lances), 1)  # coupé : rien ne part tout seul
        self.app.activer_envoi(True)
        self.app.envoi_de_nuit()
        self.assertEqual(len(lances), 1)  # relancé : au prochain passage seulement

    def test_historique_des_envois(self):
        self.t3.element("x", 1, type="command_execution", input="ls", output="ligne\n" * 500)
        self.elements()
        self.app.capture_a_jour = lambda: None
        (self.d / "nas").mkdir()
        compares, lister = [], t3save.lister

        def espion(dossier, prefixe=""):
            if not prefixe and "nas" in Path(dossier).parts:
                compares.append(dossier)
            return lister(dossier, prefixe)

        def envoyer(ident=None):
            compares.clear()
            self.app.verrou_envoi.acquire()
            with mock.patch.object(t3save, "lister", espion):
                self.app._envoyer(ident)
            self.assertTrue(self.app.envoi["ok"], self.app.envoi)
            return self.app.envoi["message"]

        self.assertIn("1 conversation envoyée", envoyer())
        self.assertEqual(len(compares), 1)  # premier envoi : on regarde ce qui est déjà là
        self.assertEqual(envoyer(), "Rien de nouveau à envoyer")
        self.assertEqual(compares, [])

        # Un message de plus : seuls les fichiers changés partent, sans relire le NAS.
        dossier = next((self.d / "nas" / "saver").glob("*/*/*"))
        sortie = next((dossier / "sorties").iterdir())
        sortie.unlink()
        self.t3.element("y", 2, type="assistant_message", text="la suite")
        self.elements()
        self.assertIn("1 conversation envoyée", envoyer())
        self.assertEqual(compares, [])
        self.assertIn("la suite", (dossier / "conversation.md").read_text("utf-8"))
        self.assertFalse(sortie.exists())
        self.assertIn("1 fichier mis", envoyer("fil-a"))  # envoyée seule : comparée à sa copie, donc réparée
        self.assertTrue(sortie.exists())

        # Dossier effacé du NAS : il est renvoyé en entier.
        shutil.rmtree(dossier)
        self.assertIn("1 conversation envoyée", envoyer())
        self.assertTrue(sortie.exists())

        # Documents d'une nouvelle forme : renvoyés même si la conversation n'a pas bougé.
        with mock.patch.object(t3save.Documents, "FORMAT", 99):
            self.assertIn("1 conversation envoyée", envoyer())
        self.assertIn("1 conversation envoyée", envoyer())

    def test_un_dossier_par_logiciel(self):
        self.t3.element("x", 1, type="assistant_message", text="a")
        self.elements()
        nas = self.d / "nas" / "saver"
        conv = self.app.conversations()[0]
        vieux = nas / conv["dossier"]
        vieux.mkdir(parents=True)
        (vieux / "note.txt").write_text("à garder", "utf-8")
        with closing(self.app.archive.ouvrir()) as c, c:
            t3save.ecrire_meta(c, "envoi:fil-a", {"date": "", "rev": conv["rev_totale"], "forme": t3save.Documents.FORMAT})
        self.app.capture_a_jour = lambda: None
        self.app.verrou_envoi.acquire()
        self.app._envoyer(None, "2020-01-01T03:00:00")  # rien de nouveau, mais l'ancien rangement est corrigé
        self.assertEqual((nas / "T3 Code" / conv["dossier"] / "note.txt").read_text("utf-8"), "à garder")
        self.assertEqual([x.name for x in nas.iterdir()], ["T3 Code"])

    def test_envoi_de_nuit(self):
        self.t3.element("x", 1, type="assistant_message", text="bonjour")
        self.elements()
        self.app.capture_a_jour = lambda: None
        lances = []
        self.app.envoyer = lambda nuit: lances.append(nuit) or True

        def controle():
            self.app.prochain_controle = 0
            self.app.envoi_de_nuit()
            return len(lances)

        self.assertEqual(controle(), 0)  # premier lancement : rien avant la nuit suivante
        self.app.noter("nuit", "2020-01-01T03:00:00")
        self.assertEqual(controle(), 1)  # nuit manquée : rattrapée

        def envoyer():
            self.app.verrou_envoi.acquire()
            self.app._envoyer(None, lances[0])
            return self.app.envoi["message"]

        self.assertIn("Nouvel essai", envoyer())  # dossier injoignable : la nuit reste à faire
        self.assertEqual(controle(), 2)
        (self.d / "nas").mkdir()
        self.assertIn("1 conversation envoyée", envoyer())
        self.assertEqual(controle(), 2)
        self.assertEqual(envoyer(), "Rien de nouveau à envoyer")


class Journal(Base):
    OUTIL = {"driver": "claudeAgent", "nativeId": "tu1"}

    def session(self, *lignes):
        f = self.d / "sessions" / "projet" / "sess-1.jsonl"
        f.parent.mkdir(parents=True, exist_ok=True)
        with open(f, "a", encoding="utf-8", newline="\n") as s:
            for x in lignes:
                s.write(json.dumps(x, separators=(",", ":")) + "\n")

    def lignes(self):
        self.app.capture.presse = True
        self.app.capture.passer()
        conv = self.app.conversations()[0]
        dossier = self.app.documents.ecrire(conv)
        return dossier, [json.loads(x) for x in (dossier / "journal.jsonl").read_text("utf-8").splitlines()]

    def test_journal_complet(self):
        self.t3.mettre("fil_agent", "provider-thread.updated", id="pt", threadId="fil-a", appThreadId="fil-a", driver="claudeAgent",
                       nativeThreadRef={"nativeId": "sess-1"})
        self.t3.mettre("tour", "run.updated", id="r1", threadId="fil-a", ordinal=1, status="interrupted", modelSelection=OPUS,
                       startedAt="2026-01-01T10:00:30.000Z", completedAt="2026-01-01T10:09:00.000Z")
        self.t3.element("a", 1, runId="r1", type="command_execution", input="cd /d; grep -n mot doc.md", output="1:mot\n5:mot",
                        status="completed", completedAt="2026-01-01T10:01:02.000Z")
        self.t3.element("b", 2, runId="r1", type="dynamic_tool", toolName="Read", input={"file_path": "doc.md"}, status="completed",
                        nativeItemRef=self.OUTIL,
                        output={"type": "text", "file": {"content": "x" * 100, "startLine": 5, "numLines": 3, "totalLines": 20}})
        self.t3.element("c", 3, runId="r1", type="compaction", beforeTokenCount=900, afterTokenCount=100,
                        completedAt="2026-01-01T10:03:30.000Z")
        usage = {"input_tokens": 2, "cache_creation_input_tokens": 8, "cache_read_input_tokens": 50, "output_tokens": 1}
        appel = {"type": "assistant", "timestamp": "2026-01-01T10:01:00.000Z", "message": {"id": "m1", "model": "opus", "usage": usage}}
        self.session(appel, {**appel, "message": {**appel["message"], "usage": {**usage, "output_tokens": 7}}},
                     {"type": "user", "timestamp": "2026-01-01T10:02:01.000Z", "message": {"content": [
                         {"type": "tool_result", "tool_use_id": "tu1", "content": "coupé"}]}},
                     {"type": "user", "isCompactSummary": True, "uuid": "u1", "timestamp": "2026-01-01T10:03:30.000Z",
                      "message": {"content": "ce qui est gardé"}})
        dossier, l = self.lignes()
        par = {x["action"]: x for x in l}
        self.assertEqual([x["action"] for x in l],
                         ["début du tour", "commande", "jetons", "lecture", "compactage", "fin du tour"])
        cherche = par["commande"]["recherches"][0]
        self.assertEqual((cherche["mots"], cherche["ou"], cherche["resultats"], cherche["fichier_ouvert_apres"]),
                         ("mot", "/d/doc.md", 2, "doc.md"))
        self.assertEqual((par["commande"]["duree_s"], par["commande"]["statut"], par["commande"]["caracteres"]), (2.0, "réussie", 11))
        lu = par["lecture"]
        self.assertEqual((lu["premiere_ligne"], lu["derniere_ligne"], lu["caracteres"], lu["caracteres_recus"]), (5, 7, 100, 5))
        self.assertEqual((par["compactage"]["contexte_avant"], par["compactage"]["contexte_apres"]), (900, 100))
        self.assertEqual((dossier / par["compactage"]["resume_fichier"]).read_text("utf-8"), "ce qui est gardé")
        fin = par["fin du tour"]
        self.assertEqual([fin[k] for k in ("jetons_lus", "jetons_relus_du_cache", "jetons_ecrits")], [10, 50, 7])
        self.assertIn("l'IA n'en a reçu que 5", (dossier / "journal.md").read_text("utf-8"))
        # La suite du journal de session est lue sans tout relire ni compter deux fois.
        self.session({**appel, "message": {**appel["message"], "id": "m2"}})
        self.assertEqual(sum(x["action"] == "jetons" for x in self.lignes()[1]), 2)

    def test_effort_reel(self):
        self.t3.mettre("fil_agent", "provider-thread.updated", id="pt", threadId="fil-a", appThreadId="fil-a", driver="claudeAgent",
                       nativeThreadRef={"nativeId": "sess-1"})
        self.t3.mettre("tour", "run.updated", id="r1", threadId="fil-a", ordinal=1, status="completed",
                       modelSelection={**OPUS, "options": [{"id": "effort", "value": "medium"}, {"id": "ultracode", "value": False}]},
                       startedAt="2026-01-01T10:00:00.000Z", completedAt="2026-01-01T10:09:00.000Z")

        def reponse(n, **d):
            return {"type": "assistant", "timestamp": f"2026-01-01T10:0{n}:00.000Z", **d,
                    "message": {"id": f"m{n}", "model": "opus", "usage": {"input_tokens": 1, "output_tokens": 1}}}
        self.session(reponse(1, effort="high"), reponse(2, effort="high"), reponse(3, effort="medium"))
        attendu = "high (2 réponses), medium (1 réponse)"
        dossier, l = self.lignes()
        self.assertEqual([x["effort"] for x in l if x["action"] == "jetons"], ["high", "high", "medium"])
        self.assertEqual([x["effort"] for x in l if x["action"] == "fin du tour"], [attendu])
        self.assertIn(attendu, (dossier / "A-LIRE-EN-PREMIER.md").read_text("utf-8"))
        self.assertIn("opus (effort medium)", (dossier / "conversation.md").read_text("utf-8"))

        # Journaux lus par une version qui ne relevait pas l'effort : ils sont relus une fois, sans doublon.
        with closing(self.app.archive.ouvrir()) as c, c:
            for r, d in t3save.entites(c, "appel"):
                d.pop("effort")
                c.execute("update entites set json=? where genre='appel' and id=?", (json.dumps(d), r["id"]))
            t3save.ecrire_meta(c, "session:sess-1.jsonl", t3save.lire_meta(c, "session:sess-1.jsonl")[:2])
        self.assertEqual([x["effort"] for x in self.lignes()[1] if x["action"] == "jetons"], ["high", "high", "medium"])

    def test_contexte_max_et_entrees(self):
        (self.d / "settings.json").write_text(json.dumps({"providerInstances": {"claudeAgent": {
            "driver": "claudeAgent", "displayName": "M2", "jeton": "CODE-SECRET", "environment": [
                {"name": "CLAUDE_CODE_AUTO_COMPACT_WINDOW", "value": "200000"}, {"name": "ANTHROPIC_API_KEY", "value": "CODE-SECRET"},
                {"name": "CONTEXT_KEY", "value": "CODE-SECRET"}]}}}), "utf-8")
        for n, seuil in ((1, None), (2, 167000)):
            debut, fin = f"2026-01-01T10:0{n}:00.000Z", f"2026-01-01T10:0{n}:30.000Z"
            self.t3.mettre("tour", "run.updated", id=f"r{n}", threadId="fil-a", ordinal=n, status="completed", modelSelection=OPUS,
                           startedAt=debut, completedAt=fin)
            self.t3.mettre("tour_agent", "provider-turn.updated", id=f"t{n}", threadId="fil-a", startedAt=debut, completedAt=fin,
                           tokenUsage={"maxTokens": 1000000, "usedTokens": 50000 * n, **({"autoCompactThreshold": seuil} if seuil else {})})
        self.t3.element("c", 3, type="compaction", beforeTokenCount=166500, afterTokenCount=9000)
        self.assertEqual(journal.contexte([], [{"contextUsage": {"maxTokens": 1048576, "usedTokens": 5}}, {}]),
                         {"max": [1048576], "seuils": [], "plein": 5})
        dossier, l = self.lignes()
        fins = [x for x in l if x["action"] == "fin du tour"]
        self.assertEqual([(x["contexte"], x["contexte_max"], x.get("seuil_compactage")) for x in fins], [(50000, 1000000, None), (100000, 1000000, 167000)])
        bilan = (dossier / "A-LIRE-EN-PREMIER.md").read_text("utf-8")
        plat = re.sub(r"\s", " ", bilan)
        self.assertIn("| 166 500 | 1 000 000, compacté à 167 000 |", plat)
        self.assertIn("« M2 », CLAUDE_CODE_AUTO_COMPACT_WINDOW réglé à 200 000", plat)
        with closing(self.app.archive.ouvrir()) as c:
            self.assertNotIn("SECRET", "".join(r[0] for r in c.execute("select json from entites")))

    def test_arret_pendant_un_envoi(self):
        self.t3.element("x", 1, type="assistant_message", text="a")
        self.elements()
        (self.d / "nas").mkdir()
        self.app.capture_a_jour = lambda: None
        self.app.arret.set()
        self.app.verrou_envoi.acquire()
        self.app._envoyer(None)
        self.assertIn("interrompu", self.app.envoi["message"])
        self.assertFalse(self.app.verrou_envoi.locked())  # la mise à jour n'attend pas la fin de l'envoi
        self.assertIsNone(self.app.conversations()[0]["envoi"])

    def test_effort_antigravity(self):
        self.assertEqual(journal.efforts([{"quand": "", "modele": "gemini-4-low"}]), "low")
        self.assertEqual(journal.efforts([{"quand": "", "modele": "opus"}]), "")

    def agent(self, driver, ident):
        self.t3.mettre("fil_agent", "provider-thread.updated", id="pt", threadId="fil-a", appThreadId="fil-a", driver=driver,
                       nativeThreadRef={"nativeId": ident})
        self.t3.mettre("tour", "run.updated", id="r1", threadId="fil-a", ordinal=1, status="completed", modelSelection=CODEX,
                       startedAt="2026-01-01T10:00:00.000Z", completedAt="2026-01-01T10:09:00.000Z")

    def ecrire(self, chemin, *lignes):
        f = self.d / chemin
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text("".join(json.dumps(x, separators=(",", ":")) + "\n" for x in lignes), "utf-8")
        return f

    IDENT = "01a28a3e-0000-7000-8000-000000000001"

    def codex(self):
        self.agent("codex", self.IDENT)
        for n, (i, sortie) in enumerate((("exec-1", "x" * 1000), ("exec-2", "y" * 3000), ("exec-3", "z" * 1000)), 1):
            self.t3.element(i, 1, ordinal=n, runId="r1", type="command_execution", input="ls", output=sortie, status="completed",
                            nativeItemRef={"driver": "codex", "nativeId": i}, completedAt=f"2026-01-01T10:01:0{n}.000Z")
        self.t3.element("c", 4, runId="r1", type="compaction", completedAt="2026-01-01T10:05:00.000Z")

        def ligne(quand, genre, **p):
            return {"timestamp": f"2026-01-01T{quand}Z", "type": genre, "payload": p}

        def jetons(quand, total, lus, relus, ecrits, contexte):
            return ligne(quand, "event_msg", type="token_count", rate_limits={"plan": "SECRET"}, info={
                "total_token_usage": {"total_tokens": total},
                "last_token_usage": {"input_tokens": lus, "cached_input_tokens": relus, "output_tokens": ecrits, "total_tokens": contexte}})

        def appel(quand, ident, texte, *items):
            return [ligne(quand, "response_item", type="custom_tool_call", call_id=ident, name="exec", input=""),
                    *(ligne(quand, "event_msg", type="item_completed", item={"type": "CommandExecution", "id": i}) for i in items),
                    ligne(quand, "response_item", type="custom_tool_call_output", call_id=ident, output=[{"type": "input_text", "text": texte}])]
        entete = "Script completed\nWall time 1 seconds\nOutput:\n"
        gardes = [{"type": "message", "role": "developer", "content": [{"type": "input_text", "text": "SECRET"}]},
                  {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "ma demande"}]},
                  {"type": "compaction", "encrypted_content": "SECRET" * 10}]
        self.ecrire(f"codex/sessions/2026/01/01/rollout-2026-01-01T10-00-00-{self.IDENT}.jsonl",
                    ligne("10:00:00.000", "session_meta", id=self.IDENT, base_instructions="SECRET"),
                    ligne("10:00:01.000", "turn_context", model="gpt", effort="medium", user_instructions="SECRET"),
                    *appel("10:01:10.000", "a", entete + "x" * 100, "exec-1"), jetons("10:01:11.000", 110, 100, 60, 10, 110),
                    jetons("10:01:12.000", 110, 100, 60, 10, 110),
                    *appel("10:01:20.000", "b", entete + "Warning: truncated output (original token count: 9)\n" + "y" * 948, "exec-2", "exec-3"),
                    ligne("10:05:00.000", "compacted", message="", replacement_history=gardes), jetons("10:05:00.100", 110, 0, 0, 0, 30),
                    jetons("10:09:00.500", 160, 45, 40, 5, 50))

    def verifier_codex(self, dossier, l):
        par = {}
        for x in l:
            par.setdefault(x["action"], []).append(x)
        self.assertEqual([(x["modele"], x["jetons_lus"], x["jetons_relus_du_cache"], x["jetons_ecrits"]) for x in par["jetons"]],
                         [("gpt", 40, 60, 10), ("gpt", 5, 40, 5)])  # le relevé répété n'est pas compté deux fois
        self.assertEqual([x["effort"] for x in par["jetons"]], ["medium"] * 2)
        bilan = (dossier / "A-LIRE-EN-PREMIER.md").read_text("utf-8")
        self.assertIn("| medium | 1 |", bilan)  # effort réel, même s'il n'est pas celui demandé
        fin = par["fin du tour"][0]  # la dernière réponse, arrivée dans la seconde, compte dans le tour
        self.assertEqual((fin["jetons_lus"], fin["jetons_relus_du_cache"], fin["jetons_ecrits"]), (45, 100, 15))
        c = par["compactage"][0]
        self.assertEqual((c["contexte_avant"], c["contexte_apres"], c["resume_chiffre"]), (110, 30, True))
        garde = (dossier / c["resume_fichier"]).read_text("utf-8")
        self.assertIn("ma demande", garde)
        self.assertIn("60 caractères chiffrés", garde)
        self.assertNotIn("SECRET", garde)
        self.assertEqual([(x["caracteres_recus"], x.get("actions_rendues_ensemble")) for x in par["commande"]],
                         [(100, None), (750, 2), (250, 2)])

    def test_codex(self):
        self.codex()
        self.verifier_codex(*self.lignes())

    def test_codex_venu_d_un_autre_ordi(self):
        """Mêmes mesures depuis la copie allégée, où ne restent ni consignes, ni compte, ni contenu chiffré."""
        self.codex()
        t3 = self.d / "userdata"
        t3.mkdir()
        self.t3.c.commit()
        shutil.copyfile(self.d / "t3.sqlite", t3 / "statev2.sqlite")
        self.ecrire("codex/archived_sessions/rollout-2026-01-01T10-00-00-01a28a3e-0000-7000-8000-000000000002.jsonl", {"type": "SECRET"})
        copie, bilan = transfert.exporter(self.d / "nas", t3, self.d / "sessions", [], codex=self.d / "codex")
        self.assertEqual(bilan["codex"], 1)  # l'autre session n'a pas été lancée par T3
        self.assertNotIn("SECRET", "".join(f.read_text("utf-8") for f in (copie / "codex").rglob("*.jsonl")))
        self.app = t3save.Application(Namespace(source=self.d / "rien" / "x.sqlite", donnees=self.d / "ici", destination=None,
                                                sessions=self.d / "vide", codex=self.d / "vide", fiches=[]))
        self.app.capture.importer(copie, lambda x: None)
        self.verifier_codex(*self.lignes())

    def test_antigravity(self):
        self.agent("antigravity", "conv-1")
        entiere = "début " + "a" * 9000 + " fin de la sortie"
        self.t3.element("a", 1, runId="r1", type="command_execution", input="ls", status="completed",
                        output="[Earlier output truncated]\n" + entiere[-8000:], nativeItemRef={"driver": "antigravity", "nativeId": "call_1"})
        base = {"source": "MODEL", "status": "DONE"}
        self.ecrire("providers/antigravity/x/antigravity-acp/brain/conv-1/.system_generated/logs/transcript_full.jsonl",
                    {**base, "step_index": 0, "type": "PLANNER_RESPONSE", "created_at": "2026-01-01T10:00:59Z", "model": "gemini",
                     "input_tokens": 30, "cache_read_tokens": 20, "output_tokens": 4},
                    {**base, "step_index": 1, "type": "GENERIC", "created_at": "2026-01-01T10:01:00Z",
                     "content": "Created At: hier\nCompleted At: hier\n" + entiere},
                    {**base, "step_index": 2, "type": "SYSTEM_MESSAGE", "created_at": "2026-01-01T10:02:00Z", "content": "tâche finie"})
        dossier, l = self.lignes()
        par = {x["action"]: x for x in l}
        self.assertEqual([par[k]["jetons_relus_du_cache"] for k in ("jetons", "fin du tour")], [20, 20])
        self.assertEqual(par["commande"]["caracteres"], len(entiere))  # la sortie coupée par T3 est complétée
        self.assertIn("tâche finie", (dossier / "conversation.md").read_text("utf-8"))

    def test_analyse_des_commandes(self):
        lus, cherches, _ = journal.analyser("""cd "/a b"; sed -n '1,5p;9p' x.md | head -c 90; cat $F; cat > n.md <<'E'\ncat faux.md\nE\ntail -n 3 y.md""")
        self.assertEqual([(x["fichier"], x["portion"]) for x in lus],
                         [("/a b/x.md", "lignes 1 à 5, 9, puis head -c 90"), ("/a b/y.md", "tail -n 3")])
        self.assertEqual(cherches, [])
        _, cherches, seule = journal.analyser("grep -rn -A 3 'a|b' src lib && ls")
        self.assertEqual((cherches[0]["mots"], cherches[0]["ou"], seule), ("a|b", "src lib", False))
        self.assertEqual(journal.analyser("find . -not -path '*/.git*'")[1], [])
        self.assertEqual(journal.analyser("sed -i 's/a/b/' x.md")[0], [])
        journal.analyser("echo 'pas fermé \\")  # ne doit pas planter


class MiseAJour(unittest.TestCase):
    def setUp(self):
        t = tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        self.d = Path(t.name)
        (self.d / "t3save.py").write_text("ancien = 1")
        (self.d / "donnees").mkdir()
        (self.d / "donnees" / "archive.sqlite").write_text("précieux", "utf-8")

    def zip(self, **fichiers):
        b = io.BytesIO()
        with zipfile.ZipFile(b, "w") as z:
            for nom, texte in fichiers.items():
                z.writestr(nom, texte)
        return b.getvalue()

    def test_remplace_et_garde_l_ancienne(self):
        maj.remplacer(self.d, self.zip(**{"t3save.py": "nouveau = 2", "outils/x.ps1": "x"}))
        self.assertEqual((self.d / "t3save.py").read_text(), "nouveau = 2")
        self.assertEqual((self.d / "donnees/version-precedente/t3save.py").read_text(), "ancien = 1")

    def test_refuse_une_mauvaise_version(self):
        for fichiers in ({"t3save.py": "cassé ("}, {"autre.py": "x = 1"}, {"t3save.py": "x = 1", "../dehors.py": "x = 1"},
                         {"t3save.py": "x = 1", "donnees/archive.sqlite": "vide"}):
            with self.assertRaises(maj.Echec):
                maj.remplacer(self.d, self.zip(**fichiers))
        self.assertEqual((self.d / "t3save.py").read_text(), "ancien = 1")
        self.assertEqual((self.d / "donnees/archive.sqlite").read_text("utf-8"), "précieux")

    def test_recherche_et_installation_automatiques(self):
        notes, faits, bulles = {}, [], []
        m = maj.MisesAJour(self.d, "1.0.0", notes.get, notes.__setitem__, lambda: faits.append("redémarre"))

        def tour(**reglages):
            notes.clear(), notes.update(reglages), faits.clear(), bulles.clear()
            m.info = m.release = None
            arret = mock.Mock(is_set=mock.Mock(side_effect=[False, True]))
            with mock.patch.object(maj, "derniere_version", lambda: faits.append("cherche") or {"tag_name": "v1.1.0"}), \
                    mock.patch.object(maj, "telecharger", lambda r: self.zip(**{"t3save.py": "nouveau = 2"})), mock.patch.object(maj, "noter_version"):
                m.surveiller(arret, bulles.append)
            return faits, len(bulles)
        self.assertEqual(tour(), (["cherche"], 1))
        self.assertEqual((self.d / "t3save.py").read_text(), "ancien = 1")
        self.assertEqual(tour(maj_auto=False, maj_installer=True), ([], 0))
        self.assertEqual(tour(maj_installer=True), (["cherche", "redémarre"], 0))
        self.assertEqual((self.d / "t3save.py").read_text(), "nouveau = 2")

    def test_versions(self):
        self.assertGreater(maj.nombres("v1.10.0"), maj.nombres("1.9.3"))


if __name__ == "__main__":
    unittest.main()
