#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
builder.py — Moniteur de stress énergétique multi-actifs (l0g.fr)

Construit un snapshot statique (snapshot.json) à partir de sources primaires.
Tout en stdlib : aucune dépendance externe, aucune clé exposée au navigateur.

Philosophie "zen" : tout le travail (clés, fetch, calcul des z-scores et de
l'indice composite) se fait ici, côté serveur, lancé par un timer systemd.
Le front ne lit que du JSON pré-calculé + deux flux live sans clé.

Sources (toutes vérifiées) :
  - EIA  v2 petroleum    : Brent et WTI spot quotidiens              (clé EIA_KEY)
  - EIA  v2 /seriesid/   : Henry Hub et stocks brut US               (clé EIA_KEY)
  - GIE  AGSI+           : stockage gaz Europe (% full)               (clé GIE_KEY, header x-key)
  - ENTSO-E              : prix day-ahead FR + DE-LU (A44)            (token ENTSOE_TOKEN)
  - CFTC  Socrata legacy : positionnement non-commercial WTI/NatGas  (sans clé)
  - ODRE  éCO2mix        : mix France + intensité CO2                 (sans clé)

Robustesse : chaque source est isolée dans un try/except. Si une source tombe,
on conserve la valeur du snapshot précédent. Elle reste exploitable tant que sa
date respecte la cadence normale de publication, puis passe "stale". Le build
ne plante jamais sur une seule source en échec.
"""

import os
import sys
import json
import math
import statistics
import urllib.request
import urllib.parse
import urllib.error
import tempfile
import xml.etree.ElementTree as ET
from datetime import datetime, timezone, timedelta, date
from time import monotonic

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

HERE = os.path.dirname(os.path.abspath(__file__))
OUT_PATH = os.environ.get("ENERGIE_OUT", os.path.join(HERE, "web", "snapshot.json"))
HTTP_TIMEOUT = int(os.environ.get("ENERGIE_TIMEOUT", "25"))
# Marge pour terminer le calcul et l'écriture avant TimeoutStartSec=180.
HTTP_BUDGET_SECONDS = 150
EIA_BUDGET_SECONDS = 60
_HTTP_DEADLINE = None
_EIA_DEADLINE = None
USER_AGENT = "l0g-energie-monitor/1.0 (+https://l0g.fr)"

# Clés (jamais loggées, jamais écrites dans le snapshot)
EIA_KEY = os.environ.get("EIA_KEY", "").strip()
GIE_KEY = os.environ.get("GIE_KEY", "").strip()
ENTSOE_TOKEN = os.environ.get("ENTSOE_TOKEN", "").strip()

# Le timer général reste à 30 min pour les sources intrajournalières, mais
# l'EIA est reconsultée quand le cache expire. La première panne de transport
# peut être retentée au cycle suivant, jamais dans la même exécution.
EIA_MIN_REFRESH_SECONDS = int(os.environ.get("ENERGIE_EIA_MIN_REFRESH_SECONDS", "14400"))
EIA_CACHE_DIR = os.environ.get(
    "ENERGIE_EIA_CACHE_DIR", os.path.join(HERE, ".cache", "eia"))
EIA_FETCH_META = {}

# Fenêtre d'historique pour les z-scores (jours calendaires)
HIST_DAYS = 365 * 3            # on tire ~3 ans
ZSCORE_WINDOW = 252            # z calculé sur ~1 an glissant (jours ouvrés)
MOMENTUM_LAG = 20             # momentum = variation sur 20 points

# Codes contrat CFTC legacy futures-only
CFTC_WTI = "067651"            # WTI Crude Oil — NYMEX
CFTC_NATGAS = "023651"         # Natural Gas — NYMEX

# EIC zones ENTSO-E
EIC_FR = "10YFR-RTE------C"
EIC_DE = "10Y1001A1001A82H"    # DE-LU bidding zone

# Pondérations de l'indice composite (documentées dans le README)
WEIGHTS = {
    "petrole": 0.30,
    "gaz": 0.25,
    "electricite": 0.20,
    "positionnement": 0.15,
    "contexte": 0.10,
}


# ---------------------------------------------------------------------------
# Utilitaires HTTP / parsing
# ---------------------------------------------------------------------------

MAX_BYTES = 24 * 1024 * 1024  # plafond de lecture (anti-DoS ; XML ENTSO-E DE-LU volumineux)


class _HTTPSRedirectOnly(urllib.request.HTTPRedirectHandler):
    """Refuse toute redirection qui quitterait HTTPS (anti-downgrade)."""
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if not newurl.lower().startswith("https://"):
            raise urllib.error.URLError("redirection non-HTTPS refusée: %s" % newurl)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


_OPENER = urllib.request.build_opener(_HTTPSRedirectOnly())


class _BudgetExpired(TimeoutError):
    """Le cycle de collecte n'autorise plus de nouvelle connexion."""


def http_get(url, headers=None, timeout=HTTP_TIMEOUT):
    if not url.lower().startswith("https://"):
        raise urllib.error.URLError("URL non-HTTPS refusée: %s" % url)
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, **(headers or {})})
    if _HTTP_DEADLINE is not None:
        remaining = _HTTP_DEADLINE - monotonic()
        if remaining <= 0:
            raise _BudgetExpired("délai de collecte écoulé")
        timeout = min(timeout, remaining)
    with _OPENER.open(req, timeout=timeout) as r:
        data = r.read(MAX_BYTES + 1)
        if len(data) > MAX_BYTES:
            raise urllib.error.URLError("réponse trop volumineuse (> %d octets)" % MAX_BYTES)
        return data


def http_json(url, headers=None, timeout=HTTP_TIMEOUT):
    return json.loads(http_get(url, headers=headers, timeout=timeout).decode("utf-8"))


def _eia_json(url, probe=False):
    timeout = min(5 if probe else 25, HTTP_TIMEOUT)
    # Reporter plutôt que lancer un historique avec un délai amputé.
    if _EIA_DEADLINE is not None and _EIA_DEADLINE - monotonic() < timeout:
        raise _BudgetExpired("phase EIA terminée")
    return http_json(url, timeout=timeout)


class _EiaContractError(RuntimeError):
    """Contradiction dans les métadonnées fournies par la source."""


def _eia_diagnostic(series_id, error, probe=False):
    """Retourne la nature de l'erreur sans jamais journaliser de texte externe."""
    if isinstance(error, urllib.error.HTTPError):
        error.close()
        if error.code == 429:
            cause = "http-429"
        elif 500 <= error.code < 600:
            cause = "http-5xx"
        else:
            cause = "http-other"
    elif isinstance(error, _EiaContractError):
        codes = ("invalid-unit", "invalid-series", "invalid-frequency")
        cause = next((code for code in codes if error.args == (code,)), "invalid-history")
    elif isinstance(error, _BudgetExpired):
        cause = "budget"
    elif isinstance(error, OSError):
        reason = error.reason if isinstance(error, urllib.error.URLError) else error
        cause = "timeout" if isinstance(reason, TimeoutError) else "network"
    elif isinstance(error, (ValueError, TypeError, AttributeError)):
        cause = "invalid-history"
    else:
        cause = "unavailable"
    if series_id not in EIA_OIL_SERIES.values() and series_id not in EIA_SERIES.values():
        series_id = "unknown"
    sys.stderr.write("[warn] EIA %s %s %s\n" % (series_id, "probe" if probe else "history", cause))
    return cause


def fnum(x):
    try:
        return float(x)
    except (TypeError, ValueError):
        return None


def iso_to_date(s):
    s = (s or "")[:10]
    try:
        return datetime.strptime(s, "%Y-%m-%d").date()
    except ValueError:
        return None


def age_days(iso_date):
    """Ancienneté en jours du point le plus récent d'une série (None si illisible)."""
    d = iso_to_date(iso_date) if iso_date else None
    if not d:
        return None
    return (datetime.now(timezone.utc).date() - d).days


# ---------------------------------------------------------------------------
# Statistiques : z-score directionnel + momentum -> score de stress 0..100
# ---------------------------------------------------------------------------

def zscore(values, window=ZSCORE_WINDOW):
    """z du dernier point vs fenêtre glissante. values: liste ordonnée ancien->récent."""
    vals = [v for v in values if v is not None]
    if len(vals) < 20:
        return None
    w = vals[-window:] if len(vals) > window else vals
    mu = statistics.fmean(w)
    sd = statistics.pstdev(w)
    if sd == 0:
        return 0.0
    return (vals[-1] - mu) / sd


def momentum_z(values, lag=MOMENTUM_LAG, window=ZSCORE_WINDOW):
    """z de la variation sur `lag` points."""
    vals = [v for v in values if v is not None]
    if len(vals) < lag + 20:
        return None
    diffs = [vals[i] - vals[i - lag] for i in range(lag, len(vals))]
    w = diffs[-window:] if len(diffs) > window else diffs
    mu = statistics.fmean(w)
    sd = statistics.pstdev(w)
    if sd == 0:
        return 0.0
    return (diffs[-1] - mu) / sd


def stress_from_z(z, direction=1.0):
    """Mappe un z-score signé vers 0..100 via logistique.
    direction=+1 : valeur haute = stress haut (prix, spread, positionnement net).
    direction=-1 : valeur haute = stress bas (stockage gaz, marge confortable)."""
    if z is None:
        return None
    x = direction * z
    return round(100.0 / (1.0 + math.exp(-0.9 * x)), 1)


def regime(score):
    if score is None:
        return "n/d"
    if score < 30:
        return "détendu"
    if score < 55:
        return "normal"
    if score < 75:
        return "tendu"
    return "crise"


def pct_change(values, lag):
    vals = [v for v in values if v is not None]
    if len(vals) <= lag or vals[-1 - lag] == 0:
        return None
    return round((vals[-1] / vals[-1 - lag] - 1.0) * 100.0, 2)


def abs_change(values, lag):
    """Variation absolue (pour les spreads : un % sur une base proche de zéro explose)."""
    vals = [v for v in values if v is not None]
    if len(vals) <= lag:
        return None
    return round(vals[-1] - vals[-1 - lag], 2)


# ---------------------------------------------------------------------------
# Collecteurs (un par source). Chacun renvoie une liste (date, valeur) ancien->récent
# ---------------------------------------------------------------------------

# Les caches v1 contiennent des observations écrêtées par le filtre statistique.
# Ils doivent être reconstruits depuis la source, jamais simplement réétiquetés.
EIA_CACHE_SCHEMA = "l0g-energie/eia-cache/v2"
EIA_DATA_POLICY = "official-unfiltered-v1"
EIA_QUERY_POLICY = "utc-end-tail-v1"
EIA_HISTORY = 900
EIA_TAIL = 30
EIA_SERIES = {"henry_hub": "NG.RNGWHHD.D", "crude_stocks_us": "PET.WCESTUS1.W"}


def _eia_day(value):
    """Les routes EIA attendent des jours calendaires, sans heure."""
    if not isinstance(value, str) or len(value) != 10:
        return None
    day = iso_to_date(value)
    return day if day and day.isoformat() == value else None


def _utc_stamp(value):
    try:
        stamp = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        return stamp.astimezone(timezone.utc) if stamp.tzinfo else None
    except (ValueError, OverflowError):
        return None


def _iso(stamp):
    return stamp.isoformat().replace("+00:00", "Z")


def _sorted_eia_pairs(pairs, end):
    """Aucune duplication de poids, extrapolation ou suppression d'extrême."""
    points = {}
    for day, value in pairs:
        if day > end or (day in points and points[day] != value):
            raise ValueError("date future ou observation EIA contradictoire")
        points[day] = value
    return sorted(points.items())


def _check_fields(status, checked_at, history=None, recent=None, failures=0, retry=False):
    return {
        "source_check_status": status,
        "source_check_at": _iso(checked_at) if checked_at else None,
        "source_check_failures": failures,
        "source_retry_pending": retry,
        "source_history_date": history.isoformat() if history else None,
        "source_recent_date": recent.isoformat() if recent else None,
    }


def _eia_cache_path(series_id):
    """Chemin de cache déterministe, limité aux identifiants EIA attendus."""
    if not series_id or any(
            char not in "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789._-"
            for char in series_id):
        raise ValueError("identifiant de série EIA invalide")
    return os.path.join(EIA_CACHE_DIR, series_id + ".json")


def _read_eia_cache(series_id):
    """Lit et valide un cache public EIA; ignore tout fichier incomplet ou altéré."""
    try:
        with open(_eia_cache_path(series_id), "r", encoding="utf-8") as handle:
            cached = json.load(handle)
        if cached.get("schema") != EIA_CACHE_SCHEMA or cached.get("series") != series_id:
            return None
        checked_at = _utc_stamp(cached.get("checked_at"))
        if not checked_at or checked_at > datetime.now(timezone.utc):
            return None
        pairs = []
        for item in cached.get("pairs") or []:
            if not isinstance(item, list) or len(item) != 2:
                return None
            day = _eia_day(item[0])
            value = None if isinstance(item[1], bool) else fnum(item[1])
            if not day or value is None or not math.isfinite(value):
                return None
            pairs.append((day, value))
        pairs = _sorted_eia_pairs(pairs, checked_at.date())
        if not ZSCORE_WINDOW + MOMENTUM_LAG <= len(pairs) <= EIA_HISTORY:
            return None
        # Un v2 antérieur reste un garde-fou contre une régression, mais ne
        # dispense pas de la première requête bornée après déploiement.
        status = cached.get("source_check_status")
        check = None
        if cached.get("query_policy") == EIA_QUERY_POLICY and status in (
                "not-required", "confirmed", "unavailable"):
            tip = pairs[-1][0]
            check = _check_fields(status, checked_at, tip, tip if status == "confirmed" else None)
        return checked_at, pairs, check
    except (OSError, ValueError, TypeError, AttributeError, OverflowError):
        return None


def _write_eia_cache(series_id, pairs, checked_at, status):
    """Écrit atomiquement des données publiques EIA, sans URL ni clé API."""
    os.makedirs(EIA_CACHE_DIR, mode=0o750, exist_ok=True)
    payload = {
        "schema": EIA_CACHE_SCHEMA,
        "series": series_id,
        "checked_at": _iso(checked_at),
        "query_policy": EIA_QUERY_POLICY,
        "source_check_status": status,
        "pairs": [[day.isoformat(), value] for day, value in pairs],
    }
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(
                mode="w", encoding="utf-8", dir=EIA_CACHE_DIR,
                prefix=".eia-", suffix=".tmp", delete=False) as handle:
            temporary = handle.name
            json.dump(payload, handle, ensure_ascii=False, separators=(",", ":"))
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(temporary, 0o600)
        os.replace(temporary, _eia_cache_path(series_id))
    except Exception:
        if temporary:
            try:
                os.unlink(temporary)
            except OSError:
                pass
        raise


def _fetch_eia_cached(series_id, fetch, previous, delay_days):
    """Un historique entier. Une fenêtre courte peut le contredire, pas le compléter."""
    cached = _read_eia_cache(series_id)
    now = datetime.now(timezone.utc)
    end = now.date()
    previous = previous or {}
    published = _eia_day(previous.get("date"))
    if published and published > end:
        published = None
    old_tip = cached[1][-1][0] if cached else None
    latest = max(published or date.min, old_tip or date.min)

    def within_ttl(stamp):
        return stamp and 0 <= (now - stamp).total_seconds() < EIA_MIN_REFRESH_SECONDS

    def use(pairs, checked_at, mode, check, fallback=False):
        EIA_FETCH_META[series_id] = {
            "checked_at": _iso(checked_at), "refresh_mode": mode,
            "fallback_used": fallback, **check,
        }
        return pairs

    def reject(check):
        # Ni écrasement du cache, ni remise à zéro de l'âge du point conservé.
        if cached and old_tip == latest:
            return use(cached[1], cached[0], "cache", check, fallback=True)
        EIA_FETCH_META[series_id] = check
        raise RuntimeError("historique EIA non validé")

    if cached and cached[2] and within_ttl(cached[0]):
        if old_tip < latest:
            return reject(_check_fields("regressed", cached[0], old_tip))
        return use(cached[1], cached[0], "cache", cached[2])

    # Le délai d'incident repart du dernier essai et non du succès. Une panne
    # antérieure sans compteur a déjà consommé le premier essai.
    last_check = _utc_stamp(previous.get("source_check_at"))
    status = previous.get("source_check_status")
    failed = previous.get("fallback_used") is True or previous.get("quality_status") == "unavailable"
    failures = previous.get("source_check_failures") if failed else 0
    legacy = failed and failures is None and status == "unavailable"
    if type(failures) is not int or failures < 0:
        failures = 1 if failed else 0
    pending = status == "unavailable" and (legacy or previous.get("source_retry_pending") is True)
    if (failed and not pending and status in ("regressed", "divergent", "unavailable")
            and within_ttl(last_check)):
        return reject(_check_fields(status, last_check,
                                    _eia_day(previous.get("source_history_date")),
                                    _eia_day(previous.get("source_recent_date")), failures))

    try:
        pairs = fetch(series_id, EIA_HISTORY, end)
        if not ZSCORE_WINDOW + MOMENTUM_LAG <= len(pairs) <= EIA_HISTORY:
            raise ValueError("historique EIA incomplet")
    except _BudgetExpired as error:
        # Aucune requête envoyée. Conserver la date du contrôle réel et la
        # place de la série dans la file, sans lui compter une panne de plus.
        _eia_diagnostic(series_id, error)
        stamp = last_check or _utc_stamp(previous.get("source_checked_at"))
        if stamp is None and cached:
            stamp = cached[0]
        check = _check_fields("unavailable", stamp,
                              _eia_day(previous.get("source_history_date")),
                              _eia_day(previous.get("source_recent_date")), failures, retry=True)
        check["source_check_deferred"] = True
        return reject(check)
    except Exception as error:
        cause = _eia_diagnostic(series_id, error)
        limit = STALE_MAX_AGE_DAYS if series_id in EIA_OIL_SERIES.values() else delay_days
        usable = (end - latest).days <= limit
        retry = cause in ("timeout", "network", "http-5xx") and (not usable or failures == 0)
        check = _check_fields("unavailable", datetime.now(timezone.utc),
                              failures=failures + 1, retry=retry)
        if cached:
            return reject(check)
        EIA_FETCH_META[series_id] = check
        raise

    tip = pairs[-1][0]
    recent = None
    status = "not-required"
    if (end - tip).days > delay_days or tip < latest:
        try:
            tail = fetch(series_id, EIA_TAIL, end, probe=True)
        except Exception as error:
            _eia_diagnostic(series_id, error, probe=True)
            # L'absence de contre-vérification ne contredit pas une réponse
            # principale complète dont la dernière observation progresse.
            status = "unavailable"
        else:
            recent = tail[-1][0]
            status = "confirmed" if tail == pairs[-len(tail):] else "divergent"
    if tip < latest and status != "divergent":
        status = "regressed"
    checked_at = datetime.now(timezone.utc)
    check = _check_fields(status, checked_at, tip, recent)
    if status in ("regressed", "divergent"):
        check["source_check_failures"] = failures + 1
        return reject(check)
    try:
        _write_eia_cache(series_id, pairs, checked_at, status)
    except OSError:
        sys.stderr.write("[warn] cache EIA non écrit\n")
    return use(pairs, checked_at, "network", check)


def _eia_pairs(response, series_id, end, probe):
    oil = series_id in EIA_OIL_SERIES.values()
    frequency = "weekly" if series_id == EIA_SERIES["crude_stocks_us"] else "daily"
    # /seriesid/ peut omettre la fréquence, le code et l'unité. En revanche,
    # la route petroleum doit toujours renseigner ces trois champs.
    observed_frequency = response.get("frequency")
    if oil and observed_frequency != "daily":
        raise _EiaContractError("invalid-frequency")
    if not oil and observed_frequency is not None and str(observed_frequency).lower() not in (
            frequency, frequency[0]):
        raise _EiaContractError("invalid-frequency")
    rows = response.get("data")
    if not isinstance(rows, list) or not rows or len(rows) > (EIA_TAIL if probe else EIA_HISTORY):
        raise ValueError("taille de réponse EIA invalide")
    out = []
    if not oil:
        code = series_id.split(".")[1]
        units = ({"MBBL", "KB", "THOUSAND BARRELS"} if frequency == "weekly" else
                 {"$/MMBTU", "DOLLARS PER MILLION BTU", "DOLLARS PER MILLION BRITISH THERMAL UNITS"})
    for row in rows:
        if oil:
            if row.get("series") != series_id or row.get("units") != "$/BBL":
                continue
        else:
            if row.get("series") not in (None, series_id, code):
                raise _EiaContractError("invalid-series")
            unit = row.get("units")
            if unit is not None and str(unit).strip().upper() not in units:
                raise _EiaContractError("invalid-unit")
        day = _eia_day(row.get("period"))
        value = None if isinstance(row.get("value"), bool) else fnum(row.get("value"))
        if day and value is not None and math.isfinite(value):
            out.append((day, value))
    if not out:
        raise ValueError("aucune observation EIA exploitable")
    return _sorted_eia_pairs(out, end)


def _fetch_eia_series_uncached(series_id, length, end, probe=False):
    if not EIA_KEY:
        raise RuntimeError("EIA_KEY absente")
    qs = urllib.parse.urlencode({
        "api_key": EIA_KEY,
        "length": str(length),
        "end": end.isoformat(),
        "sort[0][column]": "period",
        "sort[0][direction]": "desc",
    })
    url = "https://api.eia.gov/v2/seriesid/%s?%s" % (urllib.parse.quote(series_id), qs)
    data = _eia_json(url, probe)
    return _eia_pairs(data.get("response") or {}, series_id, end, probe)


def fetch_eia_series(series_id, length=EIA_HISTORY, previous=None):
    if series_id not in EIA_SERIES.values():
        raise ValueError("série EIA non autorisée")
    if type(length) is not int or not 1 <= length <= EIA_HISTORY:
        raise ValueError("longueur EIA invalide")
    if length != EIA_HISTORY:
        return _fetch_eia_series_uncached(series_id, length, datetime.now(timezone.utc).date())
    name = next(key for key, code in EIA_SERIES.items() if code == series_id)
    return _fetch_eia_cached(series_id, _fetch_eia_series_uncached, previous, FALLBACK_MAX_AGE_DAYS[name])


# Seuil d'ancienneté (jours) au-delà duquel une carte pétrole est marquée stale.
# Il signale une donnée qui cesse vraiment d'avancer (flux EIA cassé, clé morte),
# pas son délai de publication normal. Défaut 10 j = marge au-dessus du lag EIA.
STALE_MAX_AGE_DAYS = int(os.environ.get("ENERGIE_STALE_MAX_AGE", "10"))

# Une observation EIA de moins de quatre jours est nominale (week-end inclus).
# Au-delà, elle reste valide mais son retard est publié explicitement.
EIA_OIL_DELAY_DAYS = int(os.environ.get("ENERGIE_EIA_OIL_DELAY_DAYS", "3"))

# Ancienneté maximale d'un point déjà publié pour qu'un échec de collecte
# ponctuel ne l'exclue pas à tort du composite. Ces seuils suivent la cadence
# normale de chaque source, pas la fréquence du timer (30 min).
FALLBACK_MAX_AGE_DAYS = {
    "brent": STALE_MAX_AGE_DAYS,
    "wti": STALE_MAX_AGE_DAYS,
    "crude_stocks_us": 10,   # EIA hebdomadaire
    "henry_hub": 7,          # EIA quotidienne, avec week-ends et délai de publication
    "gas_storage_eu": 2,     # GIE quotidienne, deux publications le soir
    "elec_fr": 1,            # ENTSO-E day-ahead
    "elec_de": 1,
    "fossil_share_fr": 1,    # ODRE quasi temps réel
    "co2_fr": 1,
    "cftc_wti_net": 12,      # données du mardi publiées le vendredi
    "cftc_natgas_net": 12,
}


EIA_OIL_SERIES = {
    "brent": "RBRTE",
    "wti": "RWTC",
}


def _fetch_eia_oil_spot_uncached(series, length, end, probe=False):
    """Prix spot quotidien EIA v2 natif, ancien vers récent."""
    if not EIA_KEY:
        raise RuntimeError("EIA_KEY absente")
    qs = urllib.parse.urlencode([
        ("api_key", EIA_KEY),
        ("frequency", "daily"),
        ("data[0]", "value"),
        ("facets[series][]", series),
        ("end", end.isoformat()),
        ("sort[0][column]", "period"),
        ("sort[0][direction]", "desc"),
        ("length", str(length)),
    ])
    url = "https://api.eia.gov/v2/petroleum/pri/spt/data/?" + qs
    data = _eia_json(url, probe)
    return _eia_pairs(data.get("response") or {}, series, end, probe)


def fetch_eia_oil_spot(series, length=EIA_HISTORY, previous=None):
    if series not in EIA_OIL_SERIES.values():
        raise ValueError("série pétrole EIA non autorisée")
    if type(length) is not int or not 1 <= length <= EIA_HISTORY:
        raise ValueError("longueur EIA invalide")
    if length != EIA_HISTORY:
        return _fetch_eia_oil_spot_uncached(series, length, datetime.now(timezone.utc).date())
    return _fetch_eia_cached(series, _fetch_eia_oil_spot_uncached, previous, EIA_OIL_DELAY_DAYS)


def fetch_brent(previous=None):
    """Brent Europe spot EIA quotidien (RBRTE)."""
    return fetch_eia_oil_spot(EIA_OIL_SERIES["brent"], previous=previous)


def fetch_wti(previous=None):
    """WTI Cushing spot EIA quotidien (RWTC)."""
    return fetch_eia_oil_spot(EIA_OIL_SERIES["wti"], previous=previous)


def fetch_gie_eu_storage():
    """GIE AGSI+ agrégat EU : (date, % full). header x-key."""
    if not GIE_KEY:
        raise RuntimeError("GIE_KEY absente")
    url = "https://agsi.gie.eu/api?continent=eu&size=400"
    data = http_json(url, headers={"x-key": GIE_KEY})
    rows = data.get("data", [])
    out = []
    for row in rows:
        d = iso_to_date(row.get("gasDayStart"))
        v = fnum(row.get("full"))   # % de remplissage
        if d and v is not None:
            out.append((d, v))
    out.sort(key=lambda t: t[0])
    return out


def fetch_entsoe_dayahead(eic, days=360):
    """ENTSO-E A44 day-ahead. Renvoie [(date, moyenne journalière €/MWh), ...]."""
    if not ENTSOE_TOKEN:
        raise RuntimeError("ENTSOE_TOKEN absent")
    end = datetime.now(timezone.utc)
    start = end - timedelta(days=days)
    params = {
        "securityToken": ENTSOE_TOKEN,
        "documentType": "A44",
        "businessType": "A62",          # contournement bug REST 12.1.D (depuis 01/2026)
        "in_Domain": eic,
        "out_Domain": eic,
        "periodStart": start.strftime("%Y%m%d") + "0000",
        "periodEnd": end.strftime("%Y%m%d") + "2300",
    }
    url = "https://web-api.tp.entsoe.eu/api?" + urllib.parse.urlencode(params)
    raw = http_get(url)
    # Parsing namespace-agnostique
    root = ET.fromstring(raw)
    def local(tag):
        return tag.split("}", 1)[-1]
    daily = {}
    for ts in root.iter():
        if local(ts.tag) != "TimeSeries":
            continue
        for period in ts:
            if local(period.tag) != "Period":
                continue
            day = None
            for child in period:
                if local(child.tag) == "timeInterval":
                    for c in child:
                        if local(c.tag) == "start":
                            day = iso_to_date(c.text)
            if not day:
                continue
            for pt in period:
                if local(pt.tag) != "Point":
                    continue
                price = None
                for c in pt:
                    if local(c.tag) == "price.amount":
                        price = fnum(c.text)
                if price is not None:
                    daily.setdefault(day, []).append(price)
    out = [(d, statistics.fmean(vs)) for d, vs in daily.items() if vs]
    out.sort(key=lambda t: t[0])
    return out


def fetch_cftc_net(contract_code, limit=200):
    """CFTC legacy futures-only : net non-commercial (long - short). Socrata, sans clé."""
    where = "cftc_contract_market_code='%s'" % contract_code
    qs = urllib.parse.urlencode({
        "$where": where,
        "$order": "report_date_as_yyyy_mm_dd DESC",
        "$limit": str(limit),
    })
    url = "https://publicreporting.cftc.gov/resource/6dca-aqww.json?" + qs
    rows = http_json(url)
    out = []
    for row in rows:
        d = iso_to_date(row.get("report_date_as_yyyy_mm_dd"))
        lo = fnum(row.get("noncomm_positions_long_all"))
        sh = fnum(row.get("noncomm_positions_short_all"))
        if d and lo is not None and sh is not None:
            out.append((d, lo - sh))
    out.sort(key=lambda t: t[0])
    return out


def fetch_odre_france():
    """ODRE éCO2mix national temps réel : dernier point (mix + CO2). Sans clé.
    Renvoie un dict {fossil_share, co2, conso, gen_total, date}."""
    base = "https://odre.opendatasoft.com/api/explore/v2.1/catalog/datasets/eco2mix-national-tr/records"
    recs = []
    for page in range(5):  # 5 x 100 = ~5 jours au pas 15 min : capte le cycle jour/nuit
        qs = urllib.parse.urlencode({
            "order_by": "date_heure DESC",
            "where": "nucleaire IS NOT NULL",
            "limit": "100",
            "offset": str(page * 100),
        }, quote_via=urllib.parse.quote)
        batch = http_json(base + "?" + qs).get("results", [])
        if not batch:
            break
        recs.extend(batch)
    # historique de la part fossile pour z-score
    hist = []
    latest = None
    for rec in recs:
        gaz = fnum(rec.get("gaz")) or 0.0
        charbon = fnum(rec.get("charbon")) or 0.0
        fioul = fnum(rec.get("fioul")) or 0.0
        nuc = fnum(rec.get("nucleaire")) or 0.0
        hydro = fnum(rec.get("hydraulique")) or 0.0
        eol = fnum(rec.get("eolien")) or 0.0
        sol = fnum(rec.get("solaire")) or 0.0
        bio = fnum(rec.get("bioenergies")) or 0.0
        gen = gaz + charbon + fioul + nuc + hydro + eol + sol + bio
        if gen <= 0:
            continue
        fossil = (gaz + charbon + fioul) / gen * 100.0
        d = rec.get("date_heure")
        if not _utc_stamp(d):
            raise ValueError("horodatage ODRE invalide")
        hist.append(fossil)
        if latest is None:
            latest = {
                "date": d,
                "fossil_share": round(fossil, 2),
                "co2": fnum(rec.get("taux_co2")),
                "conso": fnum(rec.get("consommation")),
                "gen_total": round(gen, 0),
            }
    hist.reverse()  # ancien->récent
    if latest is not None:
        latest["fossil_hist"] = hist
    return latest


# ---------------------------------------------------------------------------
# Construction d'une série standardisée
# ---------------------------------------------------------------------------

def build_series(pairs, unit, direction, label, change_mode="pct"):
    """pairs: [(date, value)] ancien->récent. Renvoie le dict série + métriques.
    change_mode='abs' pour les spreads (variation en unité, pas en %)."""
    values = [v for _, v in pairs]
    last_date = pairs[-1][0].isoformat() if pairs else None
    last = values[-1] if values else None
    z = zscore(values)
    mz = momentum_z(values)
    # score de stress: 70% niveau, 30% momentum
    comps = [s for s in (stress_from_z(z, direction), stress_from_z(mz, direction)) if s is not None]
    if stress_from_z(z, direction) is not None and stress_from_z(mz, direction) is not None:
        score = round(0.7 * stress_from_z(z, direction) + 0.3 * stress_from_z(mz, direction), 1)
    elif comps:
        score = comps[0]
    else:
        score = None
    # variation : absolue pour les spreads, sinon en %
    chg = abs_change if change_mode == "abs" else pct_change
    # mini-historique (90 derniers points) pour sparkline front
    spark = [round(v, 4) for v in values[-90:]]
    return {
        "label": label,
        "unit": unit,
        "value": round(last, 4) if last is not None else None,
        "date": last_date,
        "chg_1d": chg(values, 1),
        "chg_20d": chg(values, MOMENTUM_LAG),
        "chg_mode": change_mode,
        "z": round(z, 2) if z is not None else None,
        "momentum_z": round(mz, 2) if mz is not None else None,
        "score": score,
        "regime": regime(score),
        "direction": direction,
        "spark": spark,
        "stale": False,
    }


def derived_spread(a_pairs, b_pairs, unit, label):
    """Spread = série A - série B sur dates communes. Variation en absolu."""
    bmap = {d: v for d, v in b_pairs}
    pairs = [(d, v - bmap[d]) for d, v in a_pairs if d in bmap]
    pairs.sort(key=lambda t: t[0])
    spread = build_series(pairs, unit, direction=1.0, label=label, change_mode="abs")
    age = age_days(spread["date"])
    spread["age_days"] = age
    spread["stale"] = age is None or age < 0 or age > STALE_MAX_AGE_DAYS
    spread["quality_status"] = (
        "stale" if spread["stale"] else
        "official-delayed" if age > EIA_OIL_DELAY_DAYS else "nominal"
    )
    spread["source_warning"] = (
        "brent_wti_spread: dernière observation commune absente, future ou périmée (%s)"
        % spread["date"] if spread["stale"] else None
    )
    return spread


# ---------------------------------------------------------------------------
# Orchestration
# ---------------------------------------------------------------------------

def load_previous():
    try:
        with open(OUT_PATH, "r", encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def cached_fallback(previous, source_error, max_age_days=None):
    """Qualifie un point conservé après un échec ponctuel de collecte.

    Une valeur encore dans la fenêtre normale de publication reste exploitable
    dans le composite et est signalée ``cached-current``. Elle ne devient
    ``stale`` qu'une fois cette fenêtre dépassée.
    """
    cached = dict(previous)
    stamp = cached.get("date")
    if not (_eia_day(stamp) or _utc_stamp(stamp)):
        cached["date"] = None
    cached_age = age_days(cached.get("date"))
    still_current = (
        max_age_days is not None
        and cached_age is not None
        and 0 <= cached_age <= max_age_days
    )
    cached["stale"] = not still_current
    cached["age_days"] = cached_age
    cached["quality_status"] = "cached-current" if still_current else "stale"
    cached["fallback_used"] = True
    cached["source_warning"] = source_error
    return cached


def _eia_warning(name, status):
    reason = {
        "divergent": "les fenêtres EIA divergent",
        "regressed": "l’historique EIA a reculé",
    }.get(status, "historique EIA indisponible")
    return "%s: %s" % (name, reason)


def annotate_eia_provenance(series, notes):
    """L'âge du point, la dernière collecte et le contrôle de cohérence sont distincts."""
    for name, code in {**EIA_OIL_SERIES, **EIA_SERIES}.items():
        s = series.get(name)
        if not s:
            continue
        meta = EIA_FETCH_META.get(code) or {}
        s["tip_source"] = "eia"
        s["source_series"] = code
        if meta.get("checked_at"):
            s["source_checked_at"] = meta["checked_at"]
            s["source_refresh_mode"] = meta["refresh_mode"]
        s.pop("source_check_deferred", None)
        for field in ("source_check_status", "source_check_at", "source_history_date",
                      "source_recent_date", "source_check_failures", "source_retry_pending",
                      "source_check_deferred"):
            if field in meta:
                s[field] = meta[field]
        if s.get("quality_status") == "unavailable":
            continue

        age = s["age_days"] = age_days(s.get("date"))
        limit = FALLBACK_MAX_AGE_DAYS[name]
        s["fallback_used"] = bool(meta.get("fallback_used") or s.get("fallback_used")
                                  or s.get("quality_status") == "cached-current")
        s["stale"] = age is None or not 0 <= age <= limit
        if s["fallback_used"]:
            s["quality_status"] = "stale" if s["stale"] else "cached-current"
            if not s.get("source_warning"):
                s["source_warning"] = _eia_warning(name, s.get("source_check_status"))
        elif s["stale"]:
            s["quality_status"] = "stale"
            s["source_warning"] = "%s: observation EIA hors délai (%s j, seuil %s j)" % (
                name, age, limit)
        elif name in EIA_OIL_SERIES and age > EIA_OIL_DELAY_DAYS:
            s["quality_status"] = "official-delayed"
            s["source_warning"] = (
                "%s: source EIA quotidienne officielle différée, dernier point %s (%s j)"
                % (name, s.get("date"), age)
            )
        else:
            s["quality_status"] = "nominal"
            s["source_warning"] = None
        if s.get("source_warning") and s["source_warning"] not in notes:
            notes.append(s["source_warning"])


def collect():
    """Limiter les nouvelles requêtes. Le timeout urllib reste propre à chaque opération."""
    global _HTTP_DEADLINE, _EIA_DEADLINE
    start = monotonic()
    _HTTP_DEADLINE = start + HTTP_BUDGET_SECONDS
    _EIA_DEADLINE = start + EIA_BUDGET_SECONDS
    try:
        return _collect()
    finally:
        _HTTP_DEADLINE = None
        _EIA_DEADLINE = None


def _collect():
    prev = load_previous()
    prev_series = prev.get("series", {})
    series = {}
    notes = []
    EIA_FETCH_META.clear()

    def attempt(name, fn, eia_series=None, **build_kwargs):
        """Tente une collecte; sinon qualifie puis réutilise le point précédent."""
        previous = prev_series.get(name)
        if not isinstance(previous, dict):
            previous = None
        if eia_series and previous and (
                previous.get("source_data_policy") != EIA_DATA_POLICY
                or previous.get("source_series", eia_series) != eia_series):
            previous = None
        try:
            pairs = fn(previous) if eia_series else fn()
            if not pairs:
                raise RuntimeError("réponse vide")
            series[name] = build_series(pairs, **build_kwargs)
            if eia_series:
                series[name]["source_series"] = eia_series
                series[name]["source_data_policy"] = EIA_DATA_POLICY
            return pairs
        except Exception:  # noqa: BLE001 — on isole chaque source
            if eia_series:
                meta = EIA_FETCH_META.setdefault(
                    eia_series, _check_fields("unavailable", datetime.now(timezone.utc)))
                msg = _eia_warning(name, meta["source_check_status"])
                if not previous and prev_series.get(name):
                    msg += "; ancien snapshot EIA filtré non réutilisable, nouvelle collecte requise"
                elif not previous or not _eia_day(previous.get("date")):
                    series[name] = {
                        "label": build_kwargs["label"], "unit": build_kwargs["unit"],
                        "date": None, "value": None, "age_days": None, "score": None, "spark": [],
                        "stale": True, "quality_status": "unavailable", "fallback_used": False,
                        "source_data_policy": EIA_DATA_POLICY, "source_warning": msg,
                    }
                    previous = None
            else:
                msg = "%s indisponible: collecte non validée" % name
            if previous:
                fallback = cached_fallback(previous, msg, FALLBACK_MAX_AGE_DAYS.get(name))
                series[name] = fallback
                if eia_series:
                    fallback["source_refresh_mode"] = "cache"
                    checked = _utc_stamp(previous.get("source_checked_at"))
                    fallback["source_checked_at"] = _iso(checked) if checked else None
                if not fallback["stale"]:
                    msg += (
                        "; dernier point %s réutilisé comme encore courant "
                        "(%s j, seuil %s j)"
                        % (fallback.get("date"), fallback.get("age_days"), FALLBACK_MAX_AGE_DAYS[name])
                    )
                    fallback["source_warning"] = msg
            notes.append(msg)
            sys.stderr.write("[warn] " + msg + "\n")
            return None

    def last_control(name):
        row = prev_series.get(name)
        if not isinstance(row, dict):
            row = {}
        stamp = _utc_stamp(row.get("source_check_at")) or _utc_stamp(row.get("source_checked_at"))
        return stamp is not None, stamp, _eia_day(row.get("date")) or date.min

    # Servir d'abord les contrôles les plus anciens. Un cache valide ou un
    # délai d'incident en cours ne consomme aucun créneau réseau.
    requests = {
        "brent": (fetch_brent, EIA_OIL_SERIES["brent"], "$/bbl", 1.0, "Brent · spot EIA"),
        "wti": (fetch_wti, EIA_OIL_SERIES["wti"], "$/bbl", 1.0, "WTI · spot EIA"),
        "crude_stocks_us": (lambda prev: fetch_eia_series(EIA_SERIES["crude_stocks_us"], previous=prev),
                            EIA_SERIES["crude_stocks_us"], "kb", -1.0, "Stocks brut US (hors SPR)"),
        "henry_hub": (lambda prev: fetch_eia_series(EIA_SERIES["henry_hub"], previous=prev),
                      EIA_SERIES["henry_hub"], "$/MMBtu", 1.0, "Henry Hub · spot EIA"),
    }
    histories = {}
    for name in sorted(requests, key=last_control):
        fetch, code, unit, direction, label = requests[name]
        histories[name] = attempt(name, fetch, eia_series=code, unit=unit, direction=direction, label=label)
    brent, wti = histories["brent"], histories["wti"]
    annotate_eia_provenance(series, notes)

    if brent and wti:
        spread = derived_spread(brent, wti, unit="$/bbl", label="Spread Brent-WTI")
        spread["fallback_used"] = any(series[key]["fallback_used"] for key in EIA_OIL_SERIES)
        if spread["fallback_used"] and not spread["stale"]:
            spread["quality_status"] = "cached-current"
            spread["source_warning"] = "brent_wti_spread: reprise d’un historique pétrole vérifié"
        series["brent_wti_spread"] = spread
        if spread["source_warning"]:
            notes.append(spread["source_warning"])

    # --- Gaz ---
    attempt("gas_storage_eu", fetch_gie_eu_storage,
            unit="% plein", direction=-1.0, label="Stockage gaz Europe")

    # --- Électricité ---
    attempt("elec_fr", lambda: fetch_entsoe_dayahead(EIC_FR),
            unit="€/MWh", direction=1.0, label="Day-ahead France")
    attempt("elec_de", lambda: fetch_entsoe_dayahead(EIC_DE),
            unit="€/MWh", direction=1.0, label="Day-ahead Allemagne (DE-LU)")

    # --- Positionnement (CFTC) ---
    attempt("cftc_wti_net", lambda: fetch_cftc_net(CFTC_WTI),
            unit="contrats", direction=1.0, label="Net spéculatif WTI")
    attempt("cftc_natgas_net", lambda: fetch_cftc_net(CFTC_NATGAS),
            unit="contrats", direction=1.0, label="Net spéculatif NatGas")

    # France mix + CO2 (ODRE), hors score, après les séries du composite.
    try:
        fr = fetch_odre_france()
        if fr:
            fh = fr.get("fossil_hist", [])
            z = zscore(fh)
            series["fossil_share_fr"] = {
                "label": "Part fossile mix France", "unit": "%",
                "value": fr.get("fossil_share"), "date": fr.get("date"),
                "z": round(z, 2) if z is not None else None,
                # info seulement : la part fossile France est structurellement <1%,
                # un z-score dessus produit un faux signal de stress. N'entre pas
                # dans le composite (l'électricité y revient avec ENTSO-E).
                "score": None, "regime": "info",
                "spark": [round(x, 2) for x in fh[-90:]], "stale": False,
            }
            series["co2_fr"] = {
                "label": "Intensité CO2 France", "unit": "gCO2/kWh",
                "value": fr.get("co2"), "date": fr.get("date"),
                "score": None, "regime": "info", "spark": [], "stale": False,
            }
    except Exception:  # noqa: BLE001
        msg = "odre_france indisponible: collecte non validée"
        notes.append(msg)
        sys.stderr.write("[warn] " + msg + "\n")
        for k in ("fossil_share_fr", "co2_fr"):
            if k in prev_series:
                fallback = cached_fallback(
                    prev_series[k],
                    msg,
                    FALLBACK_MAX_AGE_DAYS[k],
                )
                series[k] = fallback
                if not fallback["stale"]:
                    fallback["source_warning"] = (
                        "%s; dernier point %s réutilisé comme encore courant "
                        "(%s j, seuil %s j)"
                        % (
                            msg,
                            fallback.get("date"),
                            fallback.get("age_days"),
                            FALLBACK_MAX_AGE_DAYS[k],
                        )
                    )

    return series, notes


def composite(series):
    """Calcule les 5 sous-indices et l'indice composite global."""
    # Part fossile et intensité CO2 sont des cartes d'information, sans score.
    families = {
        "petrole": ["brent", "wti", "brent_wti_spread", "crude_stocks_us"],
        "gaz": ["henry_hub", "gas_storage_eu"],
        "electricite": ["elec_fr", "elec_de"],
        "positionnement": ["cftc_wti_net", "cftc_natgas_net"],
    }
    sub_out = {}
    num = den = 0.0
    for name, weight in WEIGHTS.items():
        expected = families.get(name, [])
        included = [key for key in expected if key in series and not series[key].get("stale")
                    and series[key].get("score") is not None]
        value = round(statistics.fmean(series[key]["score"] for key in included), 1) if included else None
        row = {"score": value, "regime": regime(value), "weight": weight}
        if expected:
            row.update(expected=expected, included=included)
        sub_out[name] = row
        if value is not None:
            num += weight * value
            den += weight
    score = round(num / den, 1) if den > 0 else None
    return {"score": score, "regime": regime(score)}, sub_out


def main():
    series, notes = collect()
    comp, sub = composite(series)
    snapshot = {
        "generated": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "composite": comp,
        "subindices": sub,
        "series": series,
        "notes": notes,
        "methodology": {
            "zscore_window": ZSCORE_WINDOW,
            "momentum_lag": MOMENTUM_LAG,
            "weights": WEIGHTS,
            "regimes": {"détendu": "<30", "normal": "30-55", "tendu": "55-75", "crise": ">75"},
            "blend": "score série = 70% niveau (z) + 30% momentum (z), mappés en 0-100 (logistique)",
        },
        "sources": [
            {"name": "EIA v2", "url": "https://api.eia.gov", "series": "Brent, WTI, Henry Hub, stocks brut US"},
            {"name": "GIE AGSI+", "url": "https://agsi.gie.eu", "series": "stockage gaz Europe"},
            {"name": "ENTSO-E", "url": "https://transparency.entsoe.eu", "series": "prix day-ahead FR/DE"},
            {"name": "CFTC CoT", "url": "https://publicreporting.cftc.gov", "series": "positionnement WTI/NatGas"},
            {"name": "ODRE éCO2mix", "url": "https://opendata.reseaux-energies.fr", "series": "mix + CO2 France"},
            {"name": "Frankfurter (BCE)", "url": "https://frankfurter.dev", "series": "EUR/USD (live front)"},
            {"name": "UK Carbon Intensity", "url": "https://carbonintensity.org.uk", "series": "gCO2/kWh (live front)"},
        ],
    }
    tmp = OUT_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(snapshot, f, ensure_ascii=False, separators=(",", ":"))
    os.replace(tmp, OUT_PATH)  # écriture atomique
    sys.stderr.write("[ok] snapshot écrit: %s (composite=%s, %d séries, %d warnings)\n"
                     % (OUT_PATH, comp.get("score"), len(series), len(notes)))


if __name__ == "__main__":
    main()
