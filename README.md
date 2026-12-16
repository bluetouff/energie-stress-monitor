# Moniteur de stress énergétique

Un tableau de bord qui mesure, en un seul chiffre de 0 à 100, le niveau de tension
des marchés de l'énergie (pétrole, gaz, électricité), à partir de sources de données
officielles. En ligne : [energie.l0g.fr](https://energie.l0g.fr).

L'interface reprend la palette sombre de [l0g.fr](https://l0g.fr), sa marque et sa
hiérarchie éditoriale. Le logo et les liens de l'en-tête et du pied de page ramènent
vers l0g. L'en-tête, sa navigation et le liseré dégradé suivent YCT ; les favicons
SVG, ICO, PNG et Apple reprennent les fichiers servis par l0g.fr. Les polices restent
locales au système, sans téléchargement externe.

---

## C'est quoi, en clair ?

Les prix de l'énergie bougent tout le temps, sur plein de marchés différents : le
baril de pétrole, le gaz, l'électricité, sans compter les paris des financiers. Difficile
de savoir, d'un coup d'œil, si la situation est calme ou si ça chauffe.

Cette appli répond à une question simple : **est-ce que le marché de l'énergie est tendu
en ce moment, oui ou non ?**

Elle agrège une douzaine d'indicateurs officiels en un **indice unique de 0 à 100** et
un code couleur en quatre niveaux :

- **Détendu** (cyan) — tout va bien, prix bas et stables.
- **Normal** (ambre) — rien d'anormal.
- **Tendu** (orange) — ça commence à chauffer.
- **Crise** (rose) — forte tension, à surveiller de près.

Sous ce chiffre global, cinq « jauges » détaillent d'où vient la tension :

1. **Pétrole** — prix du Brent et du WTI, écart entre les deux, stocks américains.
2. **Gaz** — prix de référence US (Henry Hub), niveau de remplissage des stockages européens.
3. **Électricité** — prix de gros France et Allemagne, part des énergies fossiles dans le mix français.
4. **Positionnement** — ce que parient les gros fonds spéculatifs (sont-ils massivement
   acheteurs ou vendeurs ?).
5. **Contexte** — le taux de change euro/dollar, qui pèse sur les prix.

Chaque indicateur est comparé à son propre passé : on ne regarde pas juste « le prix est
haut », mais « le prix est-il anormalement haut **par rapport à d'habitude**, et dans
quelle direction il bouge ». C'est ça qui transforme une douzaine de chiffres bruts en
une lecture de tension compréhensible.

> Important : l'indice mesure la **dynamique de stress de marché** (écart à la normale +
> momentum), pas le niveau de risque géopolitique brut. En période de crise qui se calme,
> les prix peuvent rester élevés mais l'indice redescendre, parce que la tension reflue.

L'outil est une aide à la surveillance, pas un conseil en investissement.

---

## Architecture

Conception « snapshot » : tout le travail se fait côté serveur, le navigateur ne lit qu'un
fichier statique. Aucune clé d'API n'atteint jamais le navigateur, et les visiteurs ne
contactent aucun service tiers (leurs adresses IP ne fuitent pas vers les fournisseurs de
données).

```
            Serveur (Debian + Apache)
  +-------------------------------------------+
  |  timer systemd (toutes les 30 min)        |
  |     -> builder.py  (venv, stdlib only)    |
  |          EIA (cache 4 h), GIE, ENTSO-E    |
  |          CFTC, ODRE (sans clé)            |
  |          calcule z-scores + composite     |
  |     -> /var/www/html/energie/snapshot.json|
  +----------------------+--------------------+
                         | Apache (statique, CSP stricte)
                         v
        navigateur : index.html + app.js
            - lit snapshot.json (même origine)
            - 2 flux live sans clé : Frankfurter (EUR/USD), Carbon Intensity UK
```

Le builder n'a **aucune dépendance externe** (bibliothèque standard Python uniquement),
ce qui élimine tout risque de chaîne d'approvisionnement. Il dégrade gracieusement : si
une source tombe, la dernière valeur connue est conservée. Elle reste dans le calcul avec
le statut `cached-current` tant que sa date respecte la cadence normale de publication de
la source ; elle passe ensuite `stale` et sort du score. Le build ne plante jamais sur une
source en échec.

---

## Sources et indicateurs

Toutes primaires, toutes gratuites.

| Indicateur | Source | Clé | Voie |
|---|---|---|---|
| Brent, WTI | EIA Petroleum `RBRTE` / `RWTC`, spot quotidien en $/bbl | oui | builder |
| Stocks bruts US (hors SPR) | EIA `PET.WCESTUS1.W` | oui | builder |
| Henry Hub (spot) | EIA `NG.RNGWHHD.D` | oui | builder |
| Stockage gaz Europe (% plein) | GIE AGSI+ `?continent=eu` (champ `full`) | oui (`x-key`) | builder |
| Prix day-ahead FR / DE-LU | ENTSO-E A44 (+ `BusinessType=A62`) | token | builder |
| Net spéculatif WTI / NatGas | CFTC legacy `6dca-aqww` (067651 / 023651) | non | builder |
| Part fossile + CO2 France | ODRE `eco2mix-national-tr` | non | builder |
| EUR/USD | Frankfurter (BCE) | non | navigateur (live) |
| Intensité carbone UK | National Grid Carbon Intensity | non | navigateur (live) |

---

## Méthodologie

- **z-score** de chaque série sur une fenêtre glissante (~252 points) : combien d'écarts-types
  la valeur actuelle est au-dessus/au-dessous de sa moyenne récente.
- **momentum** : même logique sur la variation à 20 points (la tendance récente).
- **score de série** = 70 % niveau (z) + 30 % momentum, ramené sur une échelle 0-100 (logistique).
- **Séries inversées** (`direction = -1`) : stockage gaz et stocks de brut. Un niveau bas
  accroît le stress (moins de coussin de sécurité).
- **Sous-indices** = moyenne des scores de leurs composants, **hors séries `stale`**.
- **Composite** = moyenne pondérée des sous-indices disponibles, renormalisée :
  pétrole 30 %, gaz 25 %, électricité 20 %, positionnement 15 %, contexte 10 %.
- **Régimes** : détendu < 30, normal 30-55, tendu 55-75, crise > 75.

Les observations EIA valides sont conservées, même lorsqu'elles sont extrêmes :
un seuil statistique ne prouve pas une erreur de source et supprimerait les épisodes
de stress que l'indice doit mesurer. Les valeurs manquantes ou non finies restent
exclues ; le pétrole conserve ses contrôles de série, de fréquence et d'unité.
Le spread Brent-WTI utilise uniquement les dates communes et sort du score si sa
dernière observation commune dépasse le seuil de fraîcheur du pétrole.
La part fossile France utilise une **baseline de ~5 jours** (pagination ODRE) pour
capter le cycle jour/nuit au lieu de subir le bruit intraday.

---

## Sécurité

Revue des points sensibles et des mesures en place.

**Secrets.** Les clés d'API vivent dans `/etc/energie/env` (`chmod 640`, `root:energie`),
lisibles par le seul utilisateur de service, jamais par Apache (`www-data`) ni par le
navigateur. Le snapshot publié ne contient que des valeurs dérivées, aucun secret. Le dépôt
ne contient aucune clé (`.gitignore` couvre `env`, `*.key`, `*.pem`) ; seul `env.example`
vide est versionné.

**Surface d'exécution.** Le builder est en bibliothèque standard pure (aucune dépendance,
donc aucun risque de chaîne d'approvisionnement). Il tourne sous un utilisateur système
dédié sans shell ni home, dans un bac à sable systemd durci : `NoNewPrivileges`,
`ProtectSystem=strict`, `SystemCallFilter=@system-service`, `MemoryDenyWriteExecute`,
`CapabilityBoundingSet=` (vide) et `RestrictAddressFamilies` limité. Seuls le snapshot et
le cache EIA public géré par `CacheDirectory=energie` sont accessibles en écriture.

**Réseau.** `http_get` refuse toute URL non-HTTPS et toute redirection qui quitterait HTTPS
(anti-downgrade), et borne la lecture à 24 Mo par requête (anti-DoS mémoire).

**Navigateur.** CSP stricte servie par Apache : `default-src 'none'`, `script-src 'self'`,
`style-src 'self'` (aucun inline, ni JS ni CSS), `connect-src` limité aux deux seuls flux
live légitimes. Plus `X-Content-Type-Options: nosniff`, `X-Frame-Options: DENY`,
`Referrer-Policy: no-referrer`, et HSTS sur le vhost TLS. Zéro CDN, zéro police externe,
zéro traceur.

**Intégrité.** Écriture atomique du snapshot (`os.replace`) : le fichier servi n'est jamais
partiellement écrit. Le cache EIA est également atomique, validé avant réutilisation et ne
stocke ni URL ni clé. Les messages d'erreur masquent les clés (`_safe_err`).

---

## Déploiement pas à pas (Debian + Apache)

### Mise à jour de l'interface seule

`deploy/activate-web-release.py` publie uniquement HTML, CSS, JavaScript et icônes. Il ne
modifie ni `snapshot.json`, ni le builder, ni les secrets, ni Apache ou systemd.
Créer une archive du commit validé avec un préfixe `energie-web-REVISION/`, contenant
seulement `web/index.html`, les assets de `WEB_ASSETS` dans `web/` et cet activateur. `REVISION`
désigne le SHA Git complet de 40 caractères, `SHA256` l'empreinte de cette archive.

Après transfert par la voie autorisée, vérifier SHA256 avant d'extraire l'activateur,
puis contrôler sans privilège :

```bash
python3 deploy/activate-web-release.py ARCHIVE SHA256 REVISION --verify-only
```

L'administrateur active avec la même commande sans `--verify-only`, via `sudo`.
L'activateur vérifie les chemins, types de fichiers, empreintes et son propre contenu.
Il sauvegarde l'index et le manifeste sous `/var/backups/energie-web-*`, publie des
assets nommés par révision pour éviter le cache précédent, puis remplace atomiquement
l'index. Il restaure l'index et le manifeste en cas d'échec. Les anciens assets restent
disponibles pour les pages déjà ouvertes. `web-release.json` permet de contrôler la
révision et les empreintes réellement servies en HTTPS. Pour un retour manuel,
restaurer l'index sauvegardé et le manifeste s'il existait ; ne pas toucher au snapshot.

### 0. Clés d'API

- **EIA** (immédiat) : https://www.eia.gov/opendata/register.php
- **GIE AGSI+** (immédiat) : https://agsi.gie.eu/account
- **ENTSO-E** (délai ~1-2 j) : compte sur transparency.entsoe.eu, puis mail à
  `transparency@entsoe.eu`, objet « Restful API access », en précisant l'e-mail du compte.
  Optionnel : l'appli tourne sans, en marquant les prix élec indisponibles.

### 1. Utilisateur dédié et arborescence

```bash
sudo useradd --system --no-create-home --shell /usr/sbin/nologin energie
sudo mkdir -p /opt/energie /var/www/html/energie /etc/energie

# code : root propriétaire, lisible par le groupe energie
sudo cp builder.py /opt/energie/
sudo chown -R root:energie /opt/energie
sudo chmod 750 /opt/energie && sudo chmod 640 /opt/energie/builder.py

# venv (aucune dépendance, mais isole l'interpréteur)
sudo python3 -m venv /opt/energie/venv
sudo chown -R root:energie /opt/energie/venv

# web : energie écrit, www-data lit ; setgid pour l'héritage de groupe
sudo cp web/index.html web/app.css web/app.js web/snapshot.json /var/www/html/energie/
sudo chown -R energie:www-data /var/www/html/energie
sudo chmod 2750 /var/www/html/energie
sudo find /var/www/html/energie -type f -exec chmod 640 {} \;
```

### 2. Clés

```bash
sudo cp env.example /etc/energie/env
sudo nano /etc/energie/env            # renseigner EIA_KEY et GIE_KEY (ENTSOE_TOKEN si dispo)
sudo chown root:energie /etc/energie/env /etc/energie
sudo chmod 640 /etc/energie/env && sudo chmod 750 /etc/energie
```

Vérifier que le service peut lire et pas Apache :

```bash
sudo runuser -u energie -- cat /etc/energie/env >/dev/null && echo "energie lit OK"
sudo runuser -u www-data -- cat /etc/energie/env 2>/dev/null && echo "PROBLEME" || echo "www-data bloqué OK"
```

### 3. Premier build en test (avant tout service)

```bash
sudo runuser -u energie -- bash -c 'set -a; . /etc/energie/env; set +a; exec /opt/energie/venv/bin/python3 /opt/energie/builder.py'
```

Attendu : `[ok] snapshot écrit ... composite=NN`. Les `[warn]` listent les sources
momentanément indisponibles. Un point déjà publié reste `cached-current` dans sa fenêtre
normale de fraîcheur, puis passe automatiquement `stale` ; `elec_fr`/`elec_de` sans token
ENTSO-E sont donc absents au premier build, ce qui est normal.

Le timer continue de calculer toutes les 30 minutes. Une série EIA contrôlée avec succès
reste dans le cache pendant quatre heures par défaut. Si le transport échoue,
le moniteur conserve la date du dernier succès et signale le repli. Il réessaie
au cycle suivant. Après un nouvel échec, il espace les essais de quatre heures
quand un historique encore valide permet de calculer le score.

Les séries EIA sont examinées dans l’ordre du dernier contrôle, en commençant
par le plus ancien. Le moniteur ne lance une requête que si son délai prévu
tient dans les 60 premières secondes de la collecte. Une requête reportée garde
sa place pour le cycle suivant et son compteur d’échecs reste inchangé. Le champ
`source_check_deferred` permet de distinguer ce report d’une tentative infructueuse.
Les autres familles disposent ainsi d’une plage réservée dans le budget de
150 secondes. Les cartes de contexte sans score passent en dernier.

### 4. systemd

```bash
sudo cp deploy/energie-snapshot.service deploy/energie-snapshot.timer /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl start energie-snapshot.service      # build via systemd (durcissement actif)
sudo journalctl -u energie-snapshot.service -n 10 --no-pager
sudo systemctl enable --now energie-snapshot.timer
systemctl list-timers energie-snapshot.timer
```

### 5. Apache + TLS

Important : déployer d'abord le vhost **HTTP seul**, puis laisser certbot générer le vhost
TLS. Ne jamais activer un `<VirtualHost *:443>` avec `SSLEngine on` sans certificat, Apache
refuserait de démarrer (et ferait tomber les autres sites).

```bash
sudo a2enmod headers ssl rewrite
sudo cp deploy/energie.l0g.fr.conf /etc/apache2/sites-available/
sudo a2ensite energie.l0g.fr
sudo apache2ctl configtest && sudo systemctl reload apache2

# vérifier que la page sort en HTTP avant le TLS
curl -sI http://energie.l0g.fr/ | head -1
curl -s  http://energie.l0g.fr/snapshot.json | head -c 80; echo

# certbot crée le vhost :443 avec cert + redirection
sudo certbot --apache -d energie.l0g.fr      # à l'invite : choisir "Redirect"
```

Puis ajouter HSTS au vhost SSL généré (`energie.l0g.fr-le-ssl.conf`) :

```apache
Header always set Strict-Transport-Security "max-age=31536000; includeSubDomains"
```

### Mise à jour d'une release existante

`deploy/activate-release.sh` est destiné au serveur Zen. Il reçoit une archive Git de la
révision fusionnée, son SHA-256 et le SHA Git complet. Avant installation, il contrôle le
préfixe et l'empreinte de l'archive, compile le builder, exécute les tests et valide les
unités systemd. Il sauvegarde ensuite le builder et les unités actifs dans
`/var/backups/energie-*`, sans modifier `/etc/energie/env`. Un échec après activation
restaure automatiquement la version précédente. La réussite exige enfin un service sans
erreur, un timer actif et un snapshot contenant les contrats EIA Brent/WTI attendus.

La correction du filtre EIA impose le cache `l0g-energie/eia-cache/v2` : les caches
v1 sont ignorés et renouvelés depuis l'EIA au prochain calcul. Chaque série EIA
recalculée porte `source_data_policy=official-unfiltered-v1`. Si cette collecte
échoue, un ancien snapshot sans cette preuve ne peut pas alimenter le nouveau
score ; la série reste indisponible avec une explication dans `notes`. Les archives
historiques ne sont pas réécrites comme si ce recalcul avait été connu à leur date.

### 6. Vérification finale

```bash
curl -sI https://energie.l0g.fr/ | grep -i content-security-policy
curl -s  "https://energie.l0g.fr/snapshot.json?$(date +%s)" | python3 -m json.tool | head
```

Ouvrir https://energie.l0g.fr/ : jauge composite, cinq rails, cartes par actif, deux cartes live.

---

## Activer ENTSO-E plus tard

Quand le token arrive :

```bash
sudo sed -i 's/^ENTSOE_TOKEN=$/ENTSOE_TOKEN=COLLE_LE_TOKEN/' /etc/energie/env
sudo systemctl start energie-snapshot.service
sudo journalctl -u energie-snapshot.service -n 5 --no-pager
```

Les avertissements `elec_fr`/`elec_de` disparaissent, l'électricité repart sur deux vraies
jambes (prix day-ahead FR + DE-LU) et entre pleinement dans le composite.

---

## Dépannage (pièges rencontrés en production)

- **ODRE renvoie HTTP 400** : le mirror `odre.opendatasoft.com` plafonne `limit` à 100. Le
  builder pagine par lots de 100 (`offset`). Ne pas dépasser.
- **GIE renvoie `total:0`** : l'agrégat Europe est `continent=eu`, pas `country=eu`.
- **ENTSO-E HTTP 400 sur les prix** : bug REST connu sur 12.1.D depuis janvier 2026,
  contourné par `BusinessType=A62` (déjà dans le builder).
- **certbot casse Apache** : un vhost `:443` avec `SSLEngine on` sans certificat empêche le
  démarrage. Déployer en HTTP seul, laisser certbot créer le bloc TLS.
- **Permission refusée sur `/etc/energie/env`** : vérifier que le **dossier** `/etc/energie`
  est bien `root:energie 750` (sinon le service ne peut pas traverser jusqu'au fichier).
- **Pétrole inchangé pendant plusieurs jours** : le WTI et le Brent viennent exclusivement
  du spot quotidien officiel EIA. L’historique demandé s’arrête à la date UTC du calcul.
  Au-delà de trois jours, le moniteur compare aussi les derniers points à une fenêtre
  de 30 observations de la même série. Un différé de publication maintient le prix dans
  le score jusqu’à dix jours inclus. Une divergence ou un recul de la date interdit
  de remplacer le dernier historique validé. La série Henry Hub reste admissible sept
  jours et les stocks américains de brut dix jours, même si la source répond normalement.
- **Lire la qualité**. Chaque série EIA distingue la date de l’observation, la dernière
  collecte réussie et le dernier contrôle. `official-delayed` indique un décalage
  de publication. `fallback_used` signale la réutilisation après incident. Un cache
  encore valable lors du cycle normal ne constitue pas un repli. Les listes
  `expected` et `included` détaillent la couverture de chaque famille du composite.
- **Vérifier les dates**. Un contrôle séparé rapproche les dates du Brent, du WTI
  et de Henry Hub des séries FRED [DCOILBRENTEU](https://fred.stlouisfed.org/series/DCOILBRENTEU),
  [DCOILWTICO](https://fred.stlouisfed.org/series/DCOILWTICO) et
  [DHHNGSP](https://fred.stlouisfed.org/series/DHHNGSP). Ces observations ne sont
  jamais injectées dans le calcul.
- **Limiter la charge EIA**. L’historique est réutilisé pendant quatre heures après
  validation. Le moniteur ne redemande pas le même historique deux fois dans un
  cycle. En cas de limitation de débit ou de divergence, il attend quatre heures
  avant de reprendre le contrôle. La vérification courte reste conditionnelle.
- **ENTSO-E HTTP 400 « larger than maximum allowed period 'P1Y' »** : la fenêtre demandée
  dépasse 1 an. Le builder borne à 360 jours (`fetch_entsoe_dayahead(days=360)`).
- **« réponse trop volumineuse »** : `MAX_BYTES` (24 Mo) trop bas pour un gros XML ENTSO-E.
  Le XML day-ahead DE-LU sur ~1 an est volumineux ; ne pas redescendre sous ~16 Mo.
- **Page bloquée sur « chargement »** : souvent le cache navigateur ou une extension qui se
  cogne à la CSP. Forcer le rechargement (Ctrl+Maj+R) ; tester en navigation privée.

---

## Structure du dépôt

```
energie-stress-monitor/
├── builder.py                 # collecte + scoring + snapshot (stdlib only)
├── gen_sample.py              # génère un snapshot d'exemple pour l'aperçu local
├── env.example                # gabarit des clés (à copier vers /etc/energie/env)
├── deploy/
│   ├── energie-snapshot.service
│   ├── energie-snapshot.timer
│   ├── activate-release.sh       # activation sauvegardée avec rollback
│   └── energie.l0g.fr.conf
└── web/
    ├── index.html
    ├── app.css                # identité "terminal éditorial" (l0g.fr)
    ├── app.js
    └── snapshot.json          # échantillon synthétique (remplacé en prod)
```

## Aperçu local sans serveur

```bash
python3 gen_sample.py          # (re)génère web/snapshot.json synthétique
cd web && python3 -m http.server 8000
# ouvrir http://localhost:8000/
```

## Limites connues (v1)

- Pas de prix **TTF** propre en API gratuite : la tension gaz européenne passe par le
  stockage GIE. Carbone **EUA** non inclus (pas de flux gratuit fiable).
- **Pétrole** : historique et dernier point viennent du spot quotidien EIA officiel. Ce
  choix privilégie la provenance, la stabilité et l'absence de blocage ; ce n'est pas du
  quasi temps réel. Chaque carte publie sa série, la date du point et la date du dernier
  contrôle. Une donnée encore compatible avec la cadence EIA reste exploitable et
  signalée `official-delayed`; une vraie rupture passe `stale` et sort du composite.
- `contexte` (EUR/USD) est fetché live côté navigateur, donc absent du composite serveur
  (renormalisé sur les autres sous-indices).

## Licence

MIT — Olivier Laurelli, 2026. Voir [LICENSE](LICENSE).
