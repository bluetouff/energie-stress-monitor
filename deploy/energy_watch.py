"""Private, read-only comparison of EIA observation dates against FRED."""
import csv
from datetime import date, datetime, timedelta, timezone
import http.client
import io
import json
import math
import os
from pathlib import Path
import tempfile
import urllib.request

FRED = {"brent": "DCOILBRENTEU", "wti": "DCOILWTICO", "henry_hub": "DHHNGSP"}
SNAPSHOT = Path("/var/www/html/energie/snapshot.json")
STATE = Path("/var/lib/energie-watch/incidents.json")
MAX_BYTES = 1_000_000


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def parse_fred(data, today):
    if not data or len(data) > MAX_BYTES:
        raise ValueError("Invalid response size")
    rows = csv.reader(io.StringIO(data.decode("utf-8-sig")), strict=True)
    if next(rows, []) != ["observation_date", *FRED.values()]:
        raise ValueError("Unexpected columns")
    latest = {}
    previous = None
    for i, row in enumerate(rows):
        if i >= 20000 or len(row) != 4:
            raise ValueError("Invalid row")
        day = date.fromisoformat(row[0])
        if day > today or day.isoformat() != row[0] or (previous and previous >= day):
            raise ValueError("Invalid dates")
        previous = day
        for key, cell in zip(FRED, row[1:]):
            if cell not in ("", "."):
                if not math.isfinite(float(cell)):
                    raise ValueError("Non-finite observation")
                latest[key] = day.isoformat()
    return latest


def fetch_fred(today):
    start = (today - timedelta(days=45)).isoformat()
    url = ("https://fred.stlouisfed.org/graph/fredgraph.csv?id="
           + ",".join(FRED.values()) + "&cosd=" + start)
    request = urllib.request.Request(url, headers={
        "User-Agent": "l0g-energy-monitor/1.0 (+https://l0g.fr)",
        "Accept": "text/csv",
    })
    with urllib.request.build_opener(NoRedirect()).open(request, timeout=18) as response:
        return parse_fred(response.read(MAX_BYTES + 1), today)


def inspect(snapshot, fred, now):
    """Report differences, never ingest a secondary feed into the score."""
    today = now.date()
    alerts, dates = {}, {}
    stamp = datetime.fromisoformat(snapshot["generated"].replace("Z", "+00:00"))
    if not timedelta() <= now - stamp <= timedelta(minutes=90):
        alerts["snapshot"] = "late-or-future"
    if not isinstance(snapshot["series"], dict):
        raise ValueError("Invalid snapshot")
    for key in (*FRED, "crude_stocks_us", "brent_wti_spread"):
        row = snapshot["series"].get(key) or {}
        try:
            day = date.fromisoformat(row["date"])
            if day.isoformat() != row["date"] or day > today:
                raise ValueError
        except (KeyError, TypeError, ValueError):
            alerts[key] = "missing-date"
            continue
        dates[key] = day.isoformat()
        limit = 7 if key == "henry_hub" else 10
        age = (today - day).days
        if row.get("stale") or age > limit:
            alerts[key] = "excluded"
        elif row.get("fallback_used") or row.get("quality_status") == "cached-current":
            alerts[key] = "fallback"
        elif age >= limit - 1:
            alerts[key] = "near-expiry"
        if row.get("source_check_status") in ("regressed", "divergent", "unavailable"):
            alerts[key + ".check"] = row["source_check_status"]
        if key in FRED:
            if key not in fred:
                alerts["fred." + key] = "unavailable"
            elif fred[key] > dates[key]:
                alerts["fred." + key] = "newer-observation"
    return alerts, dates


def record(path, now, alerts, dates, fred):
    """Keep the last 256 changes, including recoveries. Never persist data values."""
    prior = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
    previous = prior.get("alerts", {})
    history = prior.get("history", [])
    stamp = now.isoformat(timespec="seconds")
    current = {"at": stamp, "alerts": alerts, "dates": dates, "fred": fred}
    if alerts != previous:
        history.append({**current, "resolved": sorted(previous.keys() - alerts.keys())})
    current["history"] = history[-256:]
    with tempfile.NamedTemporaryFile(mode="w", dir=path.parent, delete=False, encoding="utf-8") as tmp:
        try:
            json.dump(current, tmp, allow_nan=False)
            tmp.flush()
            os.fsync(tmp.fileno())
            os.replace(tmp.name, path)
        finally:
            Path(tmp.name).unlink(missing_ok=True)
    if alerts != previous:
        print(json.dumps(history[-1], sort_keys=True))
    elif alerts:
        print(json.dumps(alerts, sort_keys=True))
    else:
        print("EIA / FRED OK")


def main():
    now = datetime.now(timezone.utc)
    try:
        fred = fetch_fred(now.date())
    except (OSError, ValueError, csv.Error, http.client.HTTPException):
        fred = {}
    try:
        with SNAPSHOT.open("rb") as stream:
            raw = stream.read(MAX_BYTES + 1)
        if len(raw) > MAX_BYTES:
            raise ValueError
        alerts, dates = inspect(json.loads(raw), fred, now)
    except (OSError, ValueError, KeyError, TypeError, AttributeError, RecursionError):
        alerts, dates = {"snapshot": "invalid"}, {}
    record(STATE, now, alerts, dates, fred)
    return 1 if alerts else 0


if __name__ == "__main__":
    raise SystemExit(main())
