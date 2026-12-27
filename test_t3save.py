"""Vérifie les cas rares avec une fausse base T3 : python -m unittest"""
import io
import json
import sqlite3
import tempfile
import unittest
import zipfile
from argparse import Namespace
from contextlib import closing
from datetime import datetime
from pathlib import Path

import journal
import maj
import t3save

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
                                                sessions=self.d / "sessions"))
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
        self.assertEqual(titres, ["Agent : claudeAgent · opus",
                                  "Changement d'agent : claudeAgent · opus → codex · gpt (high)"])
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
        self.assertEqual([x.name for x in nas.iterdir()], ["Sans projet"])
        dossiers = list(nas.glob("*/*"))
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
        self.assertEqual([x.relative_to(nas).as_posix().split(" (")[0] for x in nas.glob("*/*")],
                         ["Projet/2026-01-01 Nouveau nom"])
        self.assertEqual([x.name for x in nas.iterdir()], ["Projet"])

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

    def test_creneau_de_nuit(self):
        self.assertEqual(t3save.creneau(datetime(2026, 1, 2, 2, 59), 3), "2026-01-01T03:00:00")
        self.assertEqual(t3save.creneau(datetime(2026, 1, 2, 3, 0), 3), "2026-01-02T03:00:00")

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

    def test_versions(self):
        self.assertGreater(maj.nombres("v1.10.0"), maj.nombres("1.9.3"))


if __name__ == "__main__":
    unittest.main()
