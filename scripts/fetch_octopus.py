#!/usr/bin/env python3
"""
Fetch Octopus Energy smart meter data and build data/summary.json for the dashboard.

Needs only two secrets:
  OCTOPUS_API_KEY   your key (sk_live_...)
  OCTOPUS_ACCOUNT   your account number (A-XXXXXXXX)

Meter numbers and tariffs are discovered from your account automatically.
Standard library only, so no pip install is needed.
"""
import base64
import bisect
import csv
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

API = (os.environ.get("OCTOPUS_API_BASE") or "https://api.oegb-kraken.energy/v1").rstrip("/")
KEY = os.environ.get("OCTOPUS_API_KEY", "").strip()
ACCOUNT = os.environ.get("OCTOPUS_ACCOUNT", "").strip()
# How far back to keep history. Octopus only has readings from when your smart meter started
# sending them (and you were with Octopus), so a large number just means "as far back as possible".
DAYS_BACK = int(os.environ.get("DAYS_BACK") or 3650)
# SMETS2 gas meters report cubic metres, SMETS1 report kWh. Check against your bill.
GAS_UNIT = (os.environ.get("GAS_UNIT") or "m3").strip().lower()
GAS_CV = float(os.environ.get("GAS_CALORIFIC_VALUE") or 39.1)
DATA = Path(os.environ.get("DATA_DIR", "data"))

UTC = timezone.utc
LONDON = ZoneInfo("Europe/London")


# ---------- HTTP ----------

def get(url, auth=True):
    req = urllib.request.Request(url, headers={"User-Agent": "octopus-dashboard"})
    if auth:
        token = base64.b64encode(f"{KEY}:".encode()).decode()
        req.add_header("Authorization", "Basic " + token)
    for attempt in range(4):
        try:
            with urllib.request.urlopen(req, timeout=60) as r:
                return json.load(r)
        except urllib.error.HTTPError as e:
            if e.code in (429, 500, 502, 503, 504) and attempt < 3:
                time.sleep(5 * (attempt + 1))
                continue
            if e.code == 401:
                sys.exit("Octopus rejected the API key (401). Check the OCTOPUS_API_KEY secret.")
            if e.code == 404 and "/accounts/" in url:
                sys.exit("Account not found (404). Check the OCTOPUS_ACCOUNT secret, e.g. A-1234ABCD.")
            raise


def get_all(url, params, auth=True):
    nxt = url + "?" + urllib.parse.urlencode(params)
    out = []
    while nxt:
        page = get(nxt, auth)
        out.extend(page.get("results", []))
        nxt = page.get("next")
    return out


# ---------- helpers ----------

def parse(ts):
    if ts is None:
        return None
    return datetime.fromisoformat(ts.replace("Z", "+00:00")).astimezone(UTC)


def iso(dt):
    return dt.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def tariff_parts(code):
    # E-1R-AGILE-24-10-01-C -> ("1R", "AGILE-24-10-01")
    p = code.split("-")
    return p[1], "-".join(p[2:-1])


# ---------- discovery ----------

def discover():
    acct = get(f"{API}/accounts/{ACCOUNT}/")
    props = acct.get("properties", [])
    if not props:
        sys.exit("No properties found on this account.")
    current = [p for p in props if not p.get("moved_out_at")] or props
    prop = max(current, key=lambda p: p.get("moved_in_at") or "")

    supplies = {}
    elec = [m for m in prop.get("electricity_meter_points", []) if not m.get("is_export")]
    if elec:
        m = elec[0]
        supplies["electricity"] = {
            "id": m["mpan"],
            "serials": [x["serial_number"] for x in m.get("meters", [])],
            "agreements": m.get("agreements", []),
            "path": "electricity-meter-points",
            "tariff_path": "electricity-tariffs",
        }
    gas = prop.get("gas_meter_points", [])
    if gas:
        m = gas[0]
        supplies["gas"] = {
            "id": m["mprn"],
            "serials": [x["serial_number"] for x in m.get("meters", [])],
            "agreements": m.get("agreements", []),
            "path": "gas-meter-points",
            "tariff_path": "gas-tariffs",
        }
    return supplies


def pick_serial(s):
    # Accounts often list old meters too. Use the newest one that has data.
    for serial in reversed(s["serials"]):
        url = f"{API}/{s['path']}/{s['id']}/meters/{serial}/consumption/"
        if get(url + "?page_size=1").get("results"):
            return serial
    return None


# ---------- consumption ----------

def csv_path(fuel):
    return DATA / f"{fuel}.csv"


def load_csv(fuel):
    rows = {}
    p = csv_path(fuel)
    if p.exists():
        with p.open() as f:
            for r in csv.DictReader(f):
                rows[r["interval_start"]] = float(r["consumption"])
    return rows


def save_csv(fuel, rows):
    DATA.mkdir(parents=True, exist_ok=True)
    with csv_path(fuel).open("w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["interval_start", "consumption"])
        for k in sorted(rows):
            w.writerow([k, rows[k]])


def update_consumption(fuel, s, serial, now):
    rows = load_csv(fuel)
    if rows:
        start = parse(max(rows)) - timedelta(days=3)  # re-pull recent days in case of late readings
    else:
        start = now - timedelta(days=DAYS_BACK)
    url = f"{API}/{s['path']}/{s['id']}/meters/{serial}/consumption/"
    results = get_all(url, {
        "period_from": iso(start), "period_to": iso(now),
        "page_size": 25000, "order_by": "period",
    })
    for r in results:
        rows[iso(parse(r["interval_start"]))] = float(r["consumption"])
    backfill(fuel, s, rows, now)
    save_csv(fuel, rows)
    print(f"{fuel}: {len(results)} readings fetched, {len(rows)} stored")
    return rows


# Remembers how far back we have already asked Octopus, so older history is only fetched once.
HISTORY = DATA / "history.json"


def backfill(fuel, s, rows, now):
    """Fetch readings older than what we have, back to DAYS_BACK, from every meter on the account."""
    target = now - timedelta(days=DAYS_BACK)
    checked = json.loads(HISTORY.read_text()) if HISTORY.exists() else {}
    asked = parse(checked.get(fuel)) if checked.get(fuel) else None
    oldest = parse(min(rows)) if rows else now
    if (asked and asked <= target) or oldest <= target:
        return
    end = min(oldest, asked) if asked else oldest
    added = 0
    for serial in reversed(s["serials"]):  # older meters too, in case the meter was replaced
        url = f"{API}/{s['path']}/{s['id']}/meters/{serial}/consumption/"
        for r in get_all(url, {"period_from": iso(target), "period_to": iso(end),
                               "page_size": 25000, "order_by": "period"}):
            k = iso(parse(r["interval_start"]))
            if k not in rows:
                rows[k] = float(r["consumption"])
                added += 1
    checked[fuel] = iso(target)
    DATA.mkdir(parents=True, exist_ok=True)
    HISTORY.write_text(json.dumps(checked, indent=1))
    first = min(rows)[:10] if rows else "none"
    print(f"{fuel}: history backfill added {added} older readings; data now starts {first}")


def to_kwh(fuel, value):
    if fuel == "gas" and GAS_UNIT == "m3":
        return value * 1.02264 * GAS_CV / 3.6
    return value


# ---------- tariffs ----------

# Economy 7 style night window, in UTC (smart meters do not shift for BST).
NIGHT_START = os.environ.get("NIGHT_START") or "00:30"
NIGHT_END = os.environ.get("NIGHT_END") or "07:30"


def _mins(hhmm):
    h, m = hhmm.split(":")
    return int(h) * 60 + int(m)


def is_night(t):
    m = t.hour * 60 + t.minute
    a, b = _mins(NIGHT_START), _mins(NIGHT_END)
    return a <= m < b if a < b else (m >= a or m < b)


def _lookup(starts, rates, t):
    i = bisect.bisect_right(starts, t) - 1
    if i < 0:
        return None
    r = rates[i]
    vt = parse(r.get("valid_to"))
    if vt is None or t < vt:
        return r["value_inc_vat"]
    return None


def _index(rates):
    rates = sorted(rates, key=lambda r: r["valid_from"])
    return [parse(r["valid_from"]) for r in rates], rates


class RateTable:
    """Unit rates or standing charges, looked up by time, respecting agreement periods."""

    def __init__(self):
        self.blocks = []  # (agreement_from, agreement_to, resolver)

    def add(self, a_from, a_to, rates):
        starts, rs = _index(rates)
        self.blocks.append((a_from, a_to, lambda t: _lookup(starts, rs, t)))

    def add_two_rate(self, a_from, a_to, day, night):
        ds, dr = _index(day)
        ns, nr = _index(night)
        self.blocks.append((a_from, a_to,
                            lambda t: _lookup(ns, nr, t) if is_night(t) else _lookup(ds, dr, t)))

    def at(self, t):
        for a_from, a_to, resolve in self.blocks:
            if t < a_from or (a_to and t >= a_to):
                continue
            return resolve(t)
        return None


def load_tariffs(s, window_from, window_to):
    units, standing = RateTable(), RateTable()
    current_name, unsupported = None, False
    for a in s["agreements"]:
        a_from = parse(a["valid_from"])
        a_to = parse(a.get("valid_to"))
        if a_to and a_to <= window_from:
            continue
        if a_from >= window_to:
            continue
        if max(a_from, window_from) >= min(a_to or window_to, window_to):
            continue  # empty agreement (starts and ends at the same moment)
        reg, product = tariff_parts(a["tariff_code"])
        if a_to is None or a_to > window_to:
            current_name = product
        base = f"{API}/products/{product}/{s['tariff_path']}/{a['tariff_code']}"
        period = {
            "period_from": iso(max(a_from, window_from)),
            "period_to": iso(min(a_to or window_to, window_to)),
            "page_size": 1500,
        }
        try:
            if reg == "1R":
                units.add(a_from, a_to, get_all(base + "/standard-unit-rates/", period, auth=False))
            else:
                unsupported = True  # two-rate: night hours assumed from NIGHT_START/NIGHT_END
                units.add_two_rate(a_from, a_to,
                                   get_all(base + "/day-unit-rates/", period, auth=False),
                                   get_all(base + "/night-unit-rates/", period, auth=False))
            standing.add(a_from, a_to, get_all(base + "/standing-charges/", period, auth=False))
        except urllib.error.HTTPError as e:
            # Public price lists only; no keys or account details in this address.
            detail = e.read().decode(errors="replace")[:300]
            print(f"WARNING: could not get prices for tariff {a['tariff_code']} "
                  f"({period['period_from'][:10]} to {period['period_to'][:10]}): HTTP {e.code} {detail}. "
                  "Costs for those dates will show as £0.")
    return units, standing, current_name, unsupported


# ---------- summary ----------

def build_fuel_summary(fuel, s, rows, now):
    window_from = now - timedelta(days=DAYS_BACK)
    units, standing, tariff, e7 = load_tariffs(s, window_from, now + timedelta(days=1))

    daily = defaultdict(lambda: {"kwh": 0.0, "cost": 0.0, "n": 0})
    halfhourly = []
    recent_from = now - timedelta(days=7)
    for k in sorted(rows):
        t = parse(k)
        if t < window_from:
            continue
        kwh = to_kwh(fuel, rows[k])
        rate = units.at(t)
        cost = kwh * rate / 100 if rate is not None else 0.0
        d = t.astimezone(LONDON).date().isoformat()
        daily[d]["kwh"] += kwh
        daily[d]["cost"] += cost
        daily[d]["n"] += 1
        if t >= recent_from:
            halfhourly.append({"t": t.astimezone(LONDON).strftime("%Y-%m-%dT%H:%M"),
                               "kwh": round(kwh, 3),
                               "rate": rate if rate is None else round(rate, 2)})

    days = []
    for d in sorted(daily):
        midday = datetime.fromisoformat(d + "T12:00").replace(tzinfo=LONDON)
        sc = standing.at(midday.astimezone(UTC))
        v = daily[d]
        days.append({
            "date": d,
            "kwh": round(v["kwh"], 2),
            "cost": round(v["cost"] + (sc or 0) / 100, 2),
            "complete": v["n"] >= 46,  # 48 half hours, 46/50 on clock-change days
        })

    return {
        "tariff": tariff,
        "unit_rate_now": units.at(now),
        "standing_charge": standing.at(now),
        "costs_estimated": e7,
        "gas_unit": GAS_UNIT if fuel == "gas" else None,
        "daily": days,
        "halfhourly": halfhourly,
    }


def main():
    if not KEY or not ACCOUNT:
        sys.exit("Set OCTOPUS_API_KEY and OCTOPUS_ACCOUNT (as GitHub secrets).")
    now = datetime.now(UTC).replace(minute=0, second=0, microsecond=0)
    supplies = discover()
    if not supplies:
        sys.exit("No import meters found on this account.")

    summary = {"updated": iso(datetime.now(UTC)), "night_hours": f"{NIGHT_START} to {NIGHT_END} UTC", "fuels": {}}
    for fuel, s in supplies.items():
        serial = pick_serial(s)
        if not serial:
            print(f"{fuel}: no smart meter data available, skipping")
            continue
        rows = update_consumption(fuel, s, serial, now)
        summary["fuels"][fuel] = build_fuel_summary(fuel, s, rows, now)

    DATA.mkdir(parents=True, exist_ok=True)
    (DATA / "summary.json").write_text(json.dumps(summary, separators=(",", ":")))
    print("Wrote", DATA / "summary.json")


if __name__ == "__main__":
    main()
