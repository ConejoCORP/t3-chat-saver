<div align="center">

<img src="icone.png" width="96" alt="Icône T3 Chat Saver">

# T3 Chat Saver

Enregistre tes conversations T3 Code et Claude Desktop en direct, et les range dans des dossiers qu'une IA peut lire pour te dire quoi optimiser.

[**⬇ Télécharger pour Windows**](https://github.com/ConejoCORP/t3-chat-saver/releases/latest/download/T3-Chat-Saver-Setup.exe)

</div>

## Installer

1. Télécharge et lance `T3-Chat-Saver-Setup.exe` (Windows 10 ou 11, sans droits administrateur).
2. Si Windows affiche « Windows a protégé votre ordinateur », clique sur **Informations complémentaires**, puis **Exécuter quand même** : l'installateur n'est pas signé.
3. L'appli s'ouvre. En haut à gauche, active T3 Code, Claude, ou les deux. Fenêtre fermée, elle continue près de l'horloge.

## Utiliser

- **Voir ce qui s'est passé** : chaque conversation s'ouvre sur son résumé et une frise, avec une piste par type d'étape. Clique dans la frise pour aller à ce moment du déroulé.
- **Récupérer les anciennes conversations** : dans les Paramètres, clique sur « Réimporter l'existant ». Elles sont signalées comme réimportées, dans l'appli et pour l'IA : il peut y manquer des infos.
- **Garder une copie ailleurs** : clique sur « Choisir un dossier d'envoi » (NAS, cloud, disque). La copie se met à jour chaque jour à l'heure que tu veux, ou quand tu cliques. T3 Code et Claude y ont chacun leur dossier.
- **Régler l'appli** : ouvre les Paramètres, en bas à gauche (mises à jour, démarrage avec Windows, envoi, affichage).
- **Faire analyser une conversation** : ouvre son dossier, donne-le à une IA et demande-lui de commencer par `A-LIRE-EN-PREMIER.md`.

Chaque dossier contient un bilan, la conversation complète, celles des sous-agents, et un journal de chaque lecture, recherche, commande et compactage, avec les jetons.

## Confidentialité

Tout reste sur ton PC et dans le dossier que tu choisis. L'appli ne contacte que GitHub, pour chercher ses mises à jour. Elle lit les données de T3 Code et les sessions de Claude, Codex et Antigravity sans les modifier. Le côté Claude est coupé tant que tu ne l'actives pas.

Côté Claude, seules les conversations de l'onglet Code sont enregistrées : les discussions normales restent sur les serveurs de Claude, pas sur ton PC.

⚠️ Les exports contiennent tout ce qui passe dans tes conversations, donc parfois des mots de passe ou des clés. Relis avant de partager.

## Développer

Python 3.11 ou plus récent, sans dépendance : `python t3save.py` lance l'appli, `python -m unittest` les tests.

Projet indépendant, sans lien avec T3 Code ni Anthropic.
