# Open Prompter

A web teleprompter you drive from another device. One computer writes and controls, a tablet shows the mirrored, scrolling text. Pure Python 3 standard library: nothing to install.

Un prompteur web qui se pilote à distance. Un ordinateur écrit et commande, une tablette affiche le texte défilant (miroir possible). Un seul fichier Python, rien à installer.

## Lancer

```bash
python3 prompteur.py
```

Le programme affiche deux adresses :

- **poste maître** (écrire et piloter) : `http://IP-DE-L-ORDINATEUR:3000`
- **tablette** : `http://IP-DE-L-ORDINATEUR:3000/prompter`

Les deux appareils doivent être sur le même réseau. Python 3.7 ou plus récent.

Options, par variables d'environnement :

| Variable | Effet |
|---|---|
| `PORT=3001` | autre port |
| `PIN=1234` | code d'accès, demandé une fois par appareil |

Les réglages et le texte sont conservés dans `prompteur-etat.json`, à côté du programme.

## Écrire

- Une ligne `## Titre` devient une **section** : elle s'affiche en gris, en majuscules, sur la tablette et on peut y sauter depuis le poste maître.
- Une ligne `[entre crochets]` est une **indication** : elle s'affiche en rouge brique et plus petit, et n'est pas comptée dans la durée.

## Piloter

La vitesse se règle en **mots par minute** (40 à 400, 150 par défaut). La durée affichée est le nombre de mots divisé par la vitesse. La vitesse réelle rejoint la vitesse demandée en douceur, donc on peut la changer en pleine lecture sans à-coup.

| Geste | Effet |
|---|---|
| `Espace` (hors du texte), `Ctrl`/`⌘` + `Entrée` | lecture, pause |
| `↑` / `↓` | vitesse de 5 mots/min (`Maj` : 20). Dans le texte, ajouter `Alt` |
| maintenir `→` | accélère de 40 %, la vitesse revient au relâchement |
| maintenir `←` | ralentit de 40 %, la vitesse revient au relâchement |
| `1` à `4` | rappelle une vitesse mémorisée (`Maj` + chiffre pour mémoriser) |
| `Début` | retour au début |
| `Page ↑` / `Page ↓` | quatre lignes |

Sur la tablette : toucher l'écran lance ou arrête, glisser fait défiler à la main. Le bouton réglages permet de changer la taille, la ligne de lecture, le miroir et le plein écran.

## Tablette en plein écran

- Le bouton **Plein écran** du panneau de réglages masque la barre d'adresse.
- Sur iPad : Partager, puis « Sur l'écran d'accueil », et ouvrir l'icône.
- L'écran reste allumé automatiquement seulement en HTTPS (limite des navigateurs). En réseau local sans HTTPS, régler la mise en veille de la tablette sur « jamais ».

## Sécurité

Ce programme est fait pour un réseau local de confiance. Il n'a pas de chiffrement (HTTP) et le code `PIN` n'est qu'une protection légère. Ne l'expose pas sur Internet.

## Construire depuis les sources

Le dossier `src/` contient le serveur et les deux pages. `prompteur.py` est le résultat de leur assemblage :

```bash
python3 build.py
```

## Licence

MIT, voir `LICENSE`.
