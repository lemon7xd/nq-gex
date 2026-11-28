#!/usr/bin/env python3
"""GEX-Karte fuer GitHub Actions: holt CBOE-Daten, rechnet, schreibt data.json.

Keine Abhaengigkeiten ausser der Standardbibliothek — laeuft auf jedem Runner.

Erzeugt docs/data.json mit:
  spot/basis, Regime, Call Wall, Put Wall, Flip, GEX 1-10 (in NQ-Punkten)
"""
from __future__ import annotations

import json
import math
import re
import ssl
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

KOPF = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)",
    "Accept": "application/json,text/plain,*/*",
    "Referer": "https://www.cboe.com/",
    "Origin": "https://www.cboe.com",
}
MUSTER = re.compile(r"^([A-Z]+)(\d{6})([CP])(\d{8})$")
ZIEL = Path(__file__).resolve().parent.parent / "docs" / "data.json"


def hole(symbol: str) -> dict:
    pfad = "QQQ" if symbol == "QQQ" else f"_{symbol}"
    url = f"https://cdn.cboe.com/api/global/delayed_quotes/options/{pfad}.json"
    ctx = ssl.create_default_context()
    req = urllib.request.Request(url, headers=KOPF)
    with urllib.request.urlopen(req, timeout=60, context=ctx) as r:
        return json.loads(r.read())["data"]


def bs_gamma(s: float, k: float, t: float, sigma: float) -> float:
    if s <= 0 or k <= 0 or t <= 0 or sigma <= 0:
        return 0.0
    d1 = (math.log(s / k) + 0.5 * sigma * sigma * t) / (sigma * math.sqrt(t))
    return math.exp(-0.5 * d1 * d1) / math.sqrt(2 * math.pi) / (s * sigma * math.sqrt(t))


def kontrakte(daten: dict, maxdte: int | None = None) -> list:
    heute = datetime.now(timezone.utc).date()
    out = []
    for o in daten.get("options", []):
        m = MUSTER.match(o.get("option", "") or "")
        if not m:
            continue
        try:
            verfall = datetime.strptime("20" + m.group(2), "%Y%m%d").date()
        except ValueError:
            continue
        tage = (verfall - heute).days
        if tage < 0:
            continue
        if maxdte is not None and tage > maxdte:
            continue
        iv = float(o.get("iv") or 0)
        oi = float(o.get("open_interest") or 0)
        if oi <= 0 or iv <= 0 or iv > 5:
            continue
        out.append((int(m.group(4)) / 1000.0, tage, iv, oi, m.group(3) == "C"))
    return out


def rechnen(symbol: str, maxdte: int | None = None) -> dict:
    d = hole(symbol)
    spot = float(d.get("current_price") or 0)
    ks = kontrakte(d, maxdte)
    if not ks or spot <= 0:
        raise RuntimeError(f"{symbol}: keine Kontrakte")

    gex, put_oi = {}, {}
    for strike, tage, iv, oi, call in ks:
        g = bs_gamma(spot, strike, max(tage, 1) / 365.0, iv)
        v = oi * g * spot * spot * 100 * (1 if call else -1)
        gex[strike] = gex.get(strike, 0.0) + v
        if not call:
            put_oi[strike] = put_oi.get(strike, 0.0) + oi

    def gesamt(s: float) -> float:
        return sum(
            oi * bs_gamma(s, k, max(t, 1) / 365.0, iv) * s * s * 100 * (1 if c else -1)
            for k, t, iv, oi, c in ks
        )

    band = spot * 0.10
    ueber = {k: v for k, v in gex.items() if spot < k <= spot + band and v > 0}
    unten = {k: v for k, v in put_oi.items() if spot - band <= k < spot}
    call_wall = max(ueber, key=ueber.get) if ueber else 0.0
    put_wall = max(unten, key=unten.get) if unten else 0.0

    flip, gefunden = 0.0, False
    lo, hi = spot * 0.85, spot * 1.15
    flo, fhi = gesamt(lo), gesamt(hi)
    if flo * fhi < 0:
        for _ in range(70):
            mitte = (lo + hi) / 2
            fm = gesamt(mitte)
            if flo * fm <= 0:
                hi = mitte
            else:
                lo, flo = mitte, fm
        flip, gefunden = (lo + hi) / 2, True

    nah = {k: v for k, v in gex.items() if abs(k - spot) <= band}
    top = sorted(nah.items(), key=lambda x: -abs(x[1]))[:10]

    return {
        "symbol": symbol,
        "spot": round(spot, 2),
        "netto": gesamt(spot),
        "call_wall": call_wall,
        "put_wall": put_wall,
        "flip": round(flip, 2),
        "flip_gefunden": gefunden,
        "top": [[round(k, 2), v] for k, v in top],
    }


def _serie(symbol: str) -> dict:
    import urllib.parse as up
    u = (f"https://query1.finance.yahoo.com/v8/finance/chart/{up.quote(symbol)}"
         "?interval=1m&range=1d")
    req = urllib.request.Request(u, headers={"User-Agent": "Mozilla/5.0"})
    d = json.loads(urllib.request.urlopen(req, timeout=30).read())
    r = d["chart"]["result"][0]
    ts = r.get("timestamp") or []
    cl = (r.get("indicators", {}).get("quote") or [{}])[0].get("close") or []
    return {t: c for t, c in zip(ts, cl) if c is not None}


def basis() -> float:
    """NQ - NDX, nur mit identischem Zeitstempel (sonst 100+ Punkte Fehler)."""
    try:
        a, b = _serie("NQ=F"), _serie("^NDX")
        gemeinsam = set(a) & set(b)
        if not gemeinsam:
            return 0.0
        t = max(gemeinsam)
        return float(a[t]) - float(b[t])
    except Exception as e:
        print("Basis nicht abrufbar:", e)
        return 0.0


def main() -> int:
    ndx = rechnen("NDX")
    qqq = rechnen("QQQ")
    b = basis()
    spot_nq = ndx["spot"] + b

    level = []
    for i, (strike, gex) in enumerate(ndx["top"], start=1):
        nq = strike + b
        level.append({
            "rank": i,
            "ndx": strike,
            "nq": round(nq, 2),
            "gex": gex,
            "positiv": gex > 0,
            "abstand": round(nq - spot_nq, 1),
            "prozent": round((nq - spot_nq) / spot_nq * 100, 2),
        })

    # ── 0DTE: nur heute verfallende Kontrakte ────────────────────────
    # Am Wochenende existiert kein 0DTE-Verfall. Dann den NAECHSTEN Verfall
    # nehmen (z. B. Montag) — sonst haette man am Sonntagabend keine Werte.
    d0, d0_dte = None, 0
    for dte in range(0, 8):
        try:
            kandidat = rechnen("NDX", maxdte=dte)
        except Exception:
            continue
        if kandidat["call_wall"] or kandidat["put_wall"] or kandidat["top"]:
            d0, d0_dte = kandidat, dte
            break

    d0_block = {"vorhanden": False, "dte": d0_dte}
    if d0 and (d0["call_wall"] or d0["put_wall"] or d0["top"]):
        d0_level = []
        for i, (strike, gex) in enumerate(d0["top"], start=1):
            nq0 = strike + b
            d0_level.append({
                "rank": i,
                "nq": round(nq0, 2),
                "gex": gex,
                "positiv": gex > 0,
                "abstand": round(nq0 - spot_nq, 1),
                "prozent": round((nq0 - spot_nq) / spot_nq * 100, 2),
            })
        d0_block = {
            "vorhanden": True,
            "dte": d0_dte,
            "netto_mrd": round(d0["netto"] / 1e9, 2),
            "regime": "negativ" if d0["netto"] < 0 else "positiv",
            "call_wall": {
                "nq": round(d0["call_wall"] + b, 2) if d0["call_wall"] else 0,
                "abstand": round(d0["call_wall"] + b - spot_nq, 1) if d0["call_wall"] else 0,
                "prozent": round((d0["call_wall"] + b - spot_nq) / spot_nq * 100, 2) if d0["call_wall"] else 0,
            },
            "put_wall": {
                "nq": round(d0["put_wall"] + b, 2) if d0["put_wall"] else 0,
                "abstand": round(d0["put_wall"] + b - spot_nq, 1) if d0["put_wall"] else 0,
                "prozent": round((d0["put_wall"] + b - spot_nq) / spot_nq * 100, 2) if d0["put_wall"] else 0,
            },
            "flip": {
                "vorhanden": d0["flip_gefunden"],
                "nq": round(d0["flip"] + b, 2) if d0["flip_gefunden"] else 0,
                "abstand": round(d0["flip"] + b - spot_nq, 1) if d0["flip_gefunden"] else 0,
                "prozent": round((d0["flip"] + b - spot_nq) / spot_nq * 100, 2) if d0["flip_gefunden"] else 0,
            },
            "level": d0_level,
        }

    daten = {
        "stand": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "basis": round(b, 1),
        "spot_ndx": ndx["spot"],
        "spot_nq": round(spot_nq, 2),
        "netto_mrd": round(ndx["netto"] / 1e9, 2),
        "regime": "negativ" if ndx["netto"] < 0 else "positiv",
        "call_wall": {
            "ndx": ndx["call_wall"],
            "nq": round(ndx["call_wall"] + b, 2),
            "abstand": round(ndx["call_wall"] + b - spot_nq, 1),
            "prozent": round((ndx["call_wall"] + b - spot_nq) / spot_nq * 100, 2),
        },
        "put_wall": {
            "ndx": ndx["put_wall"],
            "nq": round(ndx["put_wall"] + b, 2),
            "abstand": round(ndx["put_wall"] + b - spot_nq, 1),
            "prozent": round((ndx["put_wall"] + b - spot_nq) / spot_nq * 100, 2),
        },
        "flip": {
            "vorhanden": ndx["flip_gefunden"],
            "ndx": ndx["flip"],
            "nq": round(ndx["flip"] + b, 2) if ndx["flip_gefunden"] else 0,
            "abstand": round(ndx["flip"] + b - spot_nq, 1) if ndx["flip_gefunden"] else 0,
            "prozent": round((ndx["flip"] + b - spot_nq) / spot_nq * 100, 2) if ndx["flip_gefunden"] else 0,
        },
        "level": level,
        "d0": d0_block,
        "qqq": {
            "spot": qqq["spot"],
            "regime": "negativ" if qqq["netto"] < 0 else "positiv",
            "call_wall": qqq["call_wall"],
            "put_wall": qqq["put_wall"],
            "flip": qqq["flip"] if qqq["flip_gefunden"] else 0,
        },
    }

    ZIEL.parent.mkdir(parents=True, exist_ok=True)
    ZIEL.write_text(json.dumps(daten, indent=2, ensure_ascii=False), encoding="utf-8")
    print(f"geschrieben: {ZIEL}")
    print(f"NQ {spot_nq:,.0f} | Regime {daten['regime']} | CW {daten['call_wall']['nq']:,.0f} | "
          f"PW {daten['put_wall']['nq']:,.0f} | Flip {daten['flip']['nq']:,.0f}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
