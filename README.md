<div align="center">

<img src="icone.png" width="96" alt="Icône T3 Chat Saver">

# T3 Chat Saver

Enregistre tes conversations T3 Code en direct, et les range dans des dossiers qu'une IA peut lire pour te dire quoi optimiser.

[**⬇ Télécharger pour Windows**](https://github.com/ConejoCORP/t3-chat-saver/releases/latest/download/T3-Chat-Saver-Setup.exe)

</div>

## Installer

1. Télécharge et lance `T3-Chat-Saver-Setup.exe` (Windows 10 ou 11, sans droits administrateur).
2. Si Windows affiche « Windows a protégé votre ordinateur », clique sur **Informations complémentaires**, puis **Exécuter quand même** : l'installateur n'est pas signé.
3. L'appli s'ouvre et affiche tes conversations T3 Code. Fenêtre fermée, elle continue près de l'horloge.

## Utiliser

- **Garder une copie ailleurs** : clique sur « Choisir un dossier d'envoi » (NAS, cloud, disque). La copie se met à jour chaque nuit à 3 h, ou quand tu cliques.
- **Faire analyser une conversation** : ouvre son dossier, donne-le à une IA et demande-lui de commencer par `A-LIRE-EN-PREMIER.md`.

Chaque dossier contient un bilan, la conversation complète, celles des sous-agents, et un journal de chaque lecture, recherche, commande et compactage, avec les jetons.

## Confidentialité

Tout reste sur ton PC et dans le dossier que tu choisis. L'appli ne contacte que GitHub, pour chercher ses mises à jour. Elle lit les données de T3 Code et les sessions Claude liées à tes conversations T3, sans les modifier.

⚠️ Les exports contiennent tout ce qui passe dans tes conversations, donc parfois des mots de passe ou des clés. Relis avant de partager.

## Développer

Python 3.11 ou plus récent, sans dépendance : `python t3save.py` lance l'appli, `python -m unittest` les tests.

Projet indépendant, sans lien avec T3 Code.
