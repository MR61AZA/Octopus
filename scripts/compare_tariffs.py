#!/usr/bin/env python3
"""
Price your last 12 months of real half-hourly usage on every Octopus tariff
available in your region today, and write data/compare.json for the dashboard.

Every tariff, including your own, is priced the same way: your past year's usage
at today's prices. Time-of-use tariffs use their current half-hourly pattern;
Agile and Tracker use the average of their last 30 days of prices for each slot.
"""
import json
import sys
from collections import defaultdict
from datetime import datetime, timedelta

import fetch_octopus as fo

UTC = fo.UTC
API = fo.API

REQUIREMENTS = [
    ("INTELLI", "Needs a compatible EV or charger"),
    ("GO", "Needs an EV or home battery"),
    ("COSY", "Needs a heat pump"),
    ("FLUX", "Needs solar and a battery"),
    ("SNUG", "Needs storage or electric heating"),
    ("POWER-PACK", "Needs an eligible EV"),
]
SKIP_WORDS = ("ZERO", "EXPORT", "OUTGOING", "PREPAY", "BUSINESS", "BB-", "FAMILY", "SPORT")


def requirement(code):
    for key, text in REQUIREMENTS:
        if key in code.upper():
            return text
    return None


def kind_of(p):
    code = p["code"].upper()
    if "AGILE" in code:
        return "Agile (changes every half hour)"
    if p.get("is_tracker") or "SILVER" in code or "TRACKER" in code:
        return "Tracker (changes daily)"
    if p.get("is_variable"):
        return "Variable"
    term = p.get("term")
    return f"Fixed {term} months" if term else "Fixed"


def slot(t):
    return t.hour * 2 + (1 if t.minute >= 30 else 0)


def slot_rates(rates, now):
    """48 half-hour prices (pence, inc VAT) from rates covering the last 30 days."""
    start = now - timedelta(days=30)
    sums, counts = [0.0] * 48, [0] * 48
    for r in rates:
        vf = fo.parse(r["valid_from"])
        vt = fo.parse(r.get("valid_to")) or now + timedelta(days=1)
        a, b = max(vf, start), min(vt, now + timedelta(days=1))
        if a >= b:
            continue
        t = a.replace(minute=0 if a.minute < 30 else 30, second=0, microsecond=0)
        steps = 0
        while t < b and steps < 48 * 31:
            sums[slot(t)] += r["value_inc_vat"]
            counts[slot(t)] += 1
            t += timedelta(minutes=30)
            steps += 1
    if not any(counts):
        return None
    avg = sum(sums) / sum(counts)
    return [sums[i] / counts[i] if counts[i] else avg for i in range(48)]


def latest(rates):
    if not rates:
        return None
    return max(rates, key=lambda r: r["valid_from"])["value_inc_vat"]


def window(now):
    return {"period_from": fo.iso(now - timedelta(days=31)),
            "period_to": fo.iso(now + timedelta(days=1)), "page_size": 1500}


def price_tariff(fuel_path, product, tariff_code, two_rate, usage, now):
    base = f"{API}/products/{product}/{fuel_path}/{tariff_code}"
    w = window(now)
    standing = latest(fo.get_all(base + "/standing-charges/", w, auth=False))
    if standing is None:
        return None
    if two_rate:
        day = latest(fo.get_all(base + "/day-unit-rates/", w, auth=False))
        night = latest(fo.get_all(base + "/night-unit-rates/", w, auth=False))
        if day is None or night is None:
            return None
        rate_at = lambda t: night if fo.is_night(t) else day
        detail = f"{day:.2f}p day, {night:.2f}p night"
    else:
        slots = slot_rates(fo.get_all(base + "/standard-unit-rates/", w, auth=False), now)
        if slots is None:
            return None
        rate_at = lambda t: slots[slot(t)]
        lo, hi = min(slots), max(slots)
        detail = f"{lo:.2f}p" if hi - lo < 0.01 else f"{lo:.2f}p to {hi:.2f}p"
    units = sum(kwh * rate_at(t) for t, kwh in usage) / 100
    days = len({t.date() for t, _ in usage})
    total = units + standing * days / 100
    return {"annual_cost": round(total * 365 / days, 2), "unit_rates": detail,
            "standing_charge": round(standing, 2)}


def load_usage(fuel, now):
    rows = fo.load_csv(fuel)
    start = now - timedelta(days=365)
    out = []
    for k, v in rows.items():
        t = fo.parse(k)
        if start <= t < now:
            out.append((t, fo.to_kwh(fuel, v)))
    return sorted(out)


def main():
    if not fo.KEY or not fo.ACCOUNT:
        sys.exit("Set OCTOPUS_API_KEY and OCTOPUS_ACCOUNT.")
    now = datetime.now(UTC).replace(minute=0, second=0, microsecond=0)
    supplies = fo.discover()

    current, region = {}, None
    for fuel, s in supplies.items():
        live = [a for a in s["agreements"] if not a.get("valid_to") or fo.parse(a["valid_to"]) > now]
        if live:
            a = max(live, key=lambda a: a["valid_from"])
            current[fuel] = a["tariff_code"]
            region = region or a["tariff_code"][-1]
    if not region:
        sys.exit("Could not work out your region from your tariff.")

    products = fo.get_all(f"{API}/products/", {"is_business": "false", "page_size": 100}, auth=False)
    products = [p for p in products
                if p.get("brand") == "OCTOPUS_ENERGY"
                and p.get("direction", "IMPORT") == "IMPORT"
                and not p.get("is_prepay") and not p.get("is_business")
                and not any(w in p["code"].upper() for w in SKIP_WORDS)]

    out = {"generated": fo.iso(datetime.now(UTC)), "region": region, "fuels": {}}
    for fuel in ("electricity", "gas"):
        if fuel not in supplies:
            continue
        usage = load_usage(fuel, now)
        if len(usage) < 48 * 28:
            print(f"{fuel}: not enough usage data to compare yet")
            continue
        fuel_path = supplies[fuel]["tariff_path"]
        results, seen = [], set()

        # Your own tariff first, priced the same way.
        candidates = []
        if fuel in current:
            reg, prod = fo.tariff_parts(current[fuel])
            match = next((x for x in products if x["code"] == prod), None)
            candidates.append((prod, current[fuel], reg == "2R", match, True))

        for p in products:
            try:
                detail = fo.get(f"{API}/products/{p['code']}/", auth=False)
            except Exception as e:
                print("skip", p["code"], e)
                continue
            key = f"_{region}"
            if fuel == "electricity":
                options = [("single_register_electricity_tariffs", False),
                           ("dual_register_electricity_tariffs", True)]
            else:
                options = [("single_register_gas_tariffs", False)]
            for field, two in options:
                t = (detail.get(field) or {}).get(key, {})
                t = t.get("direct_debit_monthly") or next(iter(t.values()), None)
                if t and t.get("code"):
                    candidates.append((p["code"], t["code"], two, p, False))

        for prod, code, two, p, is_current in candidates:
            if code in seen:
                continue
            seen.add(code)
            try:
                priced = price_tariff(fuel_path, prod, code, two, usage, now)
            except Exception as e:
                print("skip", code, e)
                continue
            if not priced:
                continue
            name = (p or {}).get("display_name") or ("Your current tariff" if is_current else prod)
            if two:
                name += " (day/night)"
            results.append({
                "name": name,
                "tariff_code": code,
                "type": kind_of(p) if p else "Your tariff",
                "requirement": requirement(code),
                "current": is_current or code == current.get(fuel),
                **priced,
            })
        results.sort(key=lambda r: r["annual_cost"])
        out["fuels"][fuel] = {
            "usage_kwh": round(sum(k for _, k in usage), 0),
            "days": len({t.date() for t, _ in usage}),
            "tariffs": results,
        }
        print(f"{fuel}: priced {len(results)} tariffs")

    fo.DATA.mkdir(parents=True, exist_ok=True)
    (fo.DATA / "compare.json").write_text(json.dumps(out, separators=(",", ":")))
    print("Wrote", fo.DATA / "compare.json")


if __name__ == "__main__":
    main()
