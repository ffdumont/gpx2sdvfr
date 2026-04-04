# gpx2sdvfr

Replay de traces GPX vers [SDVFR](https://www.sdvfr.com/) via le protocole UDP XGPS2/XATT2.

Simule la connexion d'un simulateur de vol (Microsoft Flight Simulator via SDVfrSimLinkerNext) en rejouant un fichier GPX sur le reseau local. SDVFR recoit les positions comme si elles provenaient du simulateur.

![Screenshot](docs/screenshot.png)

## Fonctionnalites

- Lecture de fichiers GPX standard ou enrichis SDVFR (vitesse, cap, magvar)
- Envoi UDP broadcast ou unicast sur le port 49002
- Carte 2D fond gris (CartoDB Positron) avec overlay aeronautique OpenAIP
- Vue profil vertical (distance en NM / altitude en ft) avec relief au sol
- Navigation interactive : clic sur la carte, le profil ou le slider pour positionner la lecture
- Controle du replay : demarrer, pause, redemarrer, seek
- Vitesse de replay configurable (x1, x2, x10, x20...)
- Frequence d'envoi configurable
- Mode boucle

## Installation

```bash
pip install -r requirements.txt
```

Necessite Python 3.10+ et tkinter (inclus avec Python sur Windows).

## Utilisation

```bash
# Replay en broadcast (auto-decouverte par SDVFR)
python gpx2sdvfr.py trace.gpx

# Replay vers une IP specifique
python gpx2sdvfr.py trace.gpx --ip 192.168.0.8

# Replay accelere x20
python gpx2sdvfr.py trace.gpx --speed 20

# Desactiver l'overlay OpenAIP
python gpx2sdvfr.py trace.gpx --openaip-key ""

# Toutes les options
python gpx2sdvfr.py trace.gpx --ip 192.168.0.8 --port 49002 --hz 10 --speed 5 --loop
```

### Options

| Option | Defaut | Description |
|--------|--------|-------------|
| `gpx_file` | *(requis)* | Fichier GPX a lire |
| `--ip` | broadcast | IP de destination |
| `--port` | 49002 | Port UDP |
| `--hz` | 10 | Frequence d'envoi (Hz) |
| `--speed` | 1.0 | Facteur de vitesse |
| `--loop` | off | Boucler indefiniment |
| `--openaip-key` | *(cle demo)* | Cle API OpenAIP (vide = desactiver) |

## Protocole

L'application emet deux types de messages UDP, au format texte ASCII :

- **XGPS2** : `XGPS2,{longitude},{latitude},{altitude_m},{heading},{groundspeed_m/s}`
- **XATT2** : `XATT2,{true_heading},{pitch},{bank}`

Ce protocole est compatible avec le format X-Plane/ForeFlight utilise par SDVfrSimLinkerNext.

Voir [docs/SDVfrSimLinkerNext_Specification.md](docs/SDVfrSimLinkerNext_Specification.md) pour la specification complete du protocole.

## Licence

MIT
