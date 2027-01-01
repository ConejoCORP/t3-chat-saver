# Nouveautés

## 1.9.0

- **Onglet Paramètres**, en bas à gauche. Le dossier et l'heure d'envoi, le réimport, la version et l'arrêt y sont rangés : la colonne ne garde que tes conversations et le bouton d'envoi.
- **Mises à jour** : bouton de recherche, recherche automatique, installation automatique si tu l'actives, liste des nouveautés.
- **Affichage** : taille du texte, ouverture sur le résumé ou sur les derniers messages, conversations récentes seulement, logiciels montrés dans la colonne.
- **Programme** : lancer avec Windows, réduire ou non près de l'horloge, redémarrer, journal des erreurs, place prise sur le PC.
- L'appli prévient si l'envoi automatique échoue, une fois par jour au plus. Ça se règle aussi.
- Une conversation supprimée de T3 pendant qu'elle travaillait ne s'affiche plus « en cours » pour toujours.

## 1.8.0

- **Clic droit** sur une conversation, un sous-agent ou un projet : copier son chemin, sur ce PC ou dans le dossier d'envoi, copier son nom, ouvrir son dossier. Une conversation s'envoie aussi de là.

## 1.7.0

- **Contexte max de chaque agent** : taille maximale, seuil de compactage automatique quand T3 le note, et contexte le plus plein atteint. C'est dans l'export pour chaque fil et chaque tour, et en haut de la conversation dans l'appli.
- **Entrées de T3** : si tu en as plusieurs pour un même agent, l'export donne leur nom et leur limite de contexte.
- Une mise à jour n'attend plus la fin d'un long envoi : il s'interrompt et reprend au suivant.

## 1.6.0

- **Effort réel de chaque agent** : l'appli relève dans les journaux de Claude, Codex et Antigravity l'effort vraiment utilisé à chaque réponse. Il s'affiche en haut de la conversation et, dans l'export, pour chaque fil et sous-agent, à côté de l'effort demandé.
- L'effort demandé est écrit en toutes lettres : « effort medium », ou « effort non précisé » si T3 n'en donne pas.
- Les journaux encore présents sur le PC sont relus une fois, pour compléter les anciennes conversations.

## 1.5.2

- **Deux ordis, un seul dossier d'envoi** : une conversation importée d'un autre ordi ne remplace plus sur le NAS la copie plus récente que cet ordi envoie lui-même.

## 1.5.1

- **Envoi bien plus rapide** : l'appli retient ce qu'elle a déjà envoyé et ne copie que les nouveautés, sans tout recomparer à l'arrivée. Le premier envoi après la mise à jour fait une dernière comparaison complète.
- Le bouton d'une conversation la compare toujours à sa copie, pour réparer un fichier effacé là-bas.

## 1.5.0

- **Codex et Antigravity** : comme pour Claude, l'appli lit aussi le journal que ces agents gardent sur le PC quand T3 les lance. L'export a donc leurs jetons à chaque réponse.
- **Compactages de Codex** : taille du contexte avant et après, et les messages gardés mot pour mot. Le résumé lui-même est chiffré par Codex, donc illisible.
- **Ce que l'IA a vraiment reçu** est aussi mesuré pour Codex, quand une sortie a été coupée avant de lui arriver.
- Les longues sorties d'Antigravity, dont T3 ne garde que la fin, sont complétées.

## 1.4.1

- Le déroulé d'un sous-agent Claude ne reprend plus les messages de la conversation principale.
- L'appli reste légère même avec des centaines de conversations : la liste n'est relue que si elle change, et les dossiers déjà écrits ne sont pas refaits à chaque démarrage.
- Le bouton « Autre ordi » est retiré, pour garder l'appli simple.

## 1.4.0

- **Deux dossiers séparés** à l'arrivée : « T3 Code » et « Claude Desktop ». Les conversations T3 déjà envoyées y sont déplacées au prochain envoi.
- **Dossier et heure d'envoi** se règlent en bas de l'appli. Un interrupteur coupe l'envoi de chaque jour.

## 1.3.0

- **Autre ordi** : prépare une copie des conversations d'un ordi, puis importe-la sur un autre. Aucun code de connexion n'est copié, et réimporter ne crée pas de doublon.
- Dans la frise, chaque compactage est un trait violet qui traverse toutes les pistes.

## 1.2.0

- **Côté Claude Desktop** : en plus de T3 Code, l'appli archive les conversations de l'onglet Code de Claude. Chaque côté a son interrupteur.
- **Résumé et frise** en haut de chaque conversation : les demandes, où ça en est, ce qui a pris du temps, et une piste par type d'étape. Un clic dans la frise amène au bon moment.
- **Réimporter l'existant** : récupère les conversations d'avant. Un avertissement, visible aussi par l'IA qui lit le dossier, dit qu'il peut manquer des infos.

## 1.1.0

Première version publique.

- **Capture en direct** des conversations T3 Code : messages, réflexion, commandes, outils, fichiers, sous-agents et compactages.
- **Dossiers prêts pour une IA**, avec un bilan et un journal de chaque action et des jetons.
- **Dossier d'envoi au choix** (NAS, cloud, disque), mis à jour chaque nuit. Sans dossier choisi, tout reste sur ce PC.
- **Installateur Windows** : un seul fichier à lancer, et des mises à jour proposées dans l'appli.
