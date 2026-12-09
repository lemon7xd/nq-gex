#!/usr/bin/env python3
"""GEX-Karte fuer GitHub Actions: holt CBOE-Daten, rechnet, schreibt data.json.

QUELLE: QQQ-Optionskette (CBOE, 15 min verzoegert). Warum QQQ und nicht NDX:
das Open Interest bei QQQ ist ~70x tiefer (gemessen 2026-12-05: 15,0 Mio gegen
205k Kontrakte) — nur daraus werden Waende zu echten Positionen statt Rauschen.
Unsere 15-Jahres-Historie ist zudem QQQ-basiert, also methodisch gleich.

UMRECHNUNG auf NQ (multiplikativ, nicht additiv wie frueher die Basis):
    NQ-Wert  =  QQQ-Wert  x  quot,     quot = NQ-Kurs / QQQ-Kurs
Der Quotient wird aus zwei Yahoo-Reihen mit IDENTISCHEM Zeitstempel gezogen
(NQ=F und QQQ) — sonst gibt es Sprungfehler wie frueher bei der additiven Basis.

Keine Abhaengigkeiten ausser der Standardbibliothek — laeuft auf jedem Runner.

Erzeugt docs/data.json mit:
  spot/quot, Regime, Call Wall, Put Wall, Flip, GEX 1-10 (alles in NQ-Punkten)
"""
from __future__ import annotations

import json
import math
import re
import ssl
import urllib.request
from datetime import datetime, timezone, date, timedelta
from pathlib import Path

KOPF = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)",
    "Accept": "application/json,text/plain,*/*",
    "Referer": "https://www.cboe.com/",
    "Origin": "https://www.cboe.com",
}
MUSTER = re.compile(r"^([A-Z]+)(\d{6})([CP])(\d{8})$")
ZIEL = Path(__file__).resolve().parent.parent / "docs" / "data.json"
QUELLE = "QQQ"


_KETTE: dict[str, dict] = {}


def hole(symbol: str) -> dict:
    """Rohe Optionskette — mit Laufzeit-Cache.

    Die Kette ist ~5,6 MB und wird fuer alle Faelligkeiten GLEICH geladen.
    Ohne Cache hat die 0DTE-Schleife sie bis zu 8x gezogen (gemessen 2026-12-07).
    """
    if symbol in _KETTE:
        return _KETTE[symbol]
    pfad = "QQQ" if symbol == "QQQ" else f"_{symbol}"
    url = f"https://cdn.cboe.com/api/global/delayed_quotes/options/{pfad}.json"
    ctx = ssl.create_default_context()
    req = urllib.request.Request(url, headers=KOPF)
    with urllib.request.urlopen(req, timeout=60, context=ctx) as r:
        daten = json.loads(r.read())["data"]
    _KETTE[symbol] = daten
    return daten


def bs_gamma(s: float, k: float, t: float, sigma: float) -> float:
    if s <= 0 or k <= 0 or t <= 0 or sigma <= 0:
        return 0.0
    d1 = (math.log(s / k) + 0.5 * sigma * sigma * t) / (sigma * math.sqrt(t))
    return math.exp(-0.5 * d1 * d1) / math.sqrt(2 * math.pi) / (s * sigma * math.sqrt(t))


def ny_offset(tag: date) -> int:
    """US-Ostkueste als Stunden gegen UTC (-5 EST, -4 EDT).

    Ohne zusaetzliche Pakete, damit der GitHub-Runner (Linux, hat tzdata) und
    Windows (hat meist KEINES) dasselbe Ergebnis liefern.
    """
    m = date(tag.year, 3, 8)                   # zweiter Sonntag im Maerz
    while m.weekday() != 6:
        m += timedelta(days=1)
    n = date(tag.year, 11, 1)                  # erster Sonntag im November
    while n.weekday() != 6:
        n += timedelta(days=1)
    return -4 if m <= tag < n else -5


def restzeit_jahre(verfall: date) -> float:
    """Restlaufzeit in Jahren bis 16:00 New York am Verfallstag.

    FRUEHER stand hier `max(tage, 1) / 365` — fuer 0DTE also pauschal ein Tag.
    Das uebertreibt die Ausschlaege am Verfallstag: Gamma reagiert dort
    ausserordentlich auf die VERBLEIBENDEN STUNDEN (so steht es in der
    Branchenanleitung zur GEX-Methodik wortwoertlich). Gemessen 2026-12-08:
    mit der Pauschalannahme schlug unsere Zahl bei 2 % Kursbewegung um 44 %
    durch. Mit echten Stunden wird die Kurve deutlich ruhiger.
    """
    ende = datetime(
        verfall.year, verfall.month, verfall.day, 16, 0,
        tzinfo=timezone(timedelta(hours=ny_offset(verfall))))
    rest = (ende - datetime.now(timezone.utc)).total_seconds()
    if rest <= 0:
        return 1.0 / (365.0 * 24.0)            # abgelaufen: eine Stunde Rest
    return rest / (365.0 * 24.0 * 3600.0)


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
        out.append((int(m.group(4)) / 1000.0, tage, iv, oi, m.group(3) == "C",
                    restzeit_jahre(verfall)))
    return out


def rechnen(symbol: str, maxdte: int | None = None) -> dict:
    d = hole(symbol)
    spot = float(d.get("current_price") or 0)
    ks = kontrakte(d, maxdte)
    if not ks or spot <= 0:
        raise RuntimeError(f"{symbol}: keine Kontrakte")

    gex, call_g, put_g = {}, {}, {}
    for strike, tage, iv, oi, call, t in ks:
        g = bs_gamma(spot, strike, t, iv)
        # EINHEIT wie die Branchenkonvention (SqueezeMetrics 2017, SpotGamma):
        #   GEX = Gamma x OI x 100 x Kurs^2 x 0,01   = Dollar je 1 % Bewegung
        # Frueher fehlte das 0,01 — dann stand "je 1 $" da, und unsere Zahlen
        # waren rund 100x groesser als alles, was man vergleichend liest.
        v = oi * g * spot * spot * 100 * 0.01 * (1 if call else -1)
        gex[strike] = gex.get(strike, 0.0) + v
        gw = oi * g                       # Gamma-Gewicht je Strike (wie in der Historie)
        if call:
            call_g[strike] = call_g.get(strike, 0.0) + gw
        else:
            put_g[strike] = put_g.get(strike, 0.0) + gw

    def gesamt(s: float) -> float:
        return sum(
            oi * bs_gamma(s, k, t, iv) * s * s * 100 * 0.01 * (1 if c else -1)
            for k, _tg, iv, oi, c, t in ks
        )

    band = spot * 0.10
    # Waende = staerkste Gamma-Haeufung je Seite, und zwar AUF DER JEWEILIGEN
    # SEITE DES KURSES: Call Wall UEBER dem Kurs (= Widerstand nach oben),
    # Put Wall UNTER dem Kurs (= Stuetze nach unten). Das ist die Semantik, die
    # der Seitentext verspricht. Auswahlmass: Gamma x OI je Strike und Seite —
    # GLEICHE Definition wie in der 15-Jahres-Historie (analyse/gex_02_historie.py),
    # sonst sind Tageswerte und Historie nicht vergleichbar.
    call_wall = max({k: v for k, v in call_g.items() if spot < k <= spot + band},
                    key=call_g.get, default=0.0)
    put_wall = max({k: v for k, v in put_g.items() if spot - band <= k < spot},
                   key=put_g.get, default=0.0)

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
        "iv30": float(d.get("iv30") or 0),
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


def quot() -> float:
    """NQ je QQQ-Punkt — nur mit identischem Zeitstempel (sonst Sprungfehler)."""
    try:
        a, b = _serie("NQ=F"), _serie("QQQ")
        gemeinsam = set(a) & set(b)
        if gemeinsam:
            t = max(gemeinsam)
            return float(a[t]) / float(b[t])
    except Exception as e:
        print("Quotient aus 1-Min-Reihen nicht abrufbar:", e)
    # Rueckfall: letzte Kurse beider Symbole (leicht asynchron, aber brauchbar)
    try:
        na, nb = _yahoo("NQ=F")["preis"], _yahoo("QQQ")["preis"]
        if na and nb:
            return na / nb
    except Exception as e:
        print("Quotient auch aus Tageskursen nicht abrufbar:", e)
    raise RuntimeError("Umrechnungsfaktor QQQ->NQ nicht bestimmbar")


def _yahoo(sym: str) -> dict:
    """Letzte Kurse und Tagesdaten fuer ein Symbol (kostenlos, kein Key)."""
    import urllib.parse as up
    u = (f"https://query1.finance.yahoo.com/v8/finance/chart/{up.quote(sym)}"
         "?interval=5d&range=10d")
    req = urllib.request.Request(u, headers={"User-Agent": "Mozilla/5.0"})
    d = json.loads(urllib.request.urlopen(req, timeout=25).read())
    r = d["chart"]["result"][0]
    meta = r["meta"]
    q = (r.get("indicators", {}).get("quote") or [{}])[0]
    kerzen = [(t, o, h, l, c) for t, o, h, l, c in zip(
        r.get("timestamp") or [], q.get("open") or [], q.get("high") or [],
        q.get("low") or [], q.get("close") or []) if c is not None]
    return {"preis": float(meta.get("regularMarketPrice") or 0),
            "prev": float(meta.get("chartPreviousClose") or 0),
            "kerzen": kerzen}


def naechster_handelstag(d):
    import datetime as dt
    while d.weekday() >= 5:
        d += dt.timedelta(days=1)
    return d


def analyse(spot_qqq: float, spot_nq: float, iv30: float, q: float) -> dict:
    """Pre-Market-Brief: Kurskontext, VIX, Sektoren, erwartete Bewegung, Pivot.

    Alles aus kostenlosen Quellen und aus wenigen, festen Regeln — keine
    Prognose, sondern Kontext. Wird als Klartext auf die Seite geschrieben,
    damit der User den Zusammenhang sieht statt nur Zahlen.
    Kerzenbasis ist QQQ, alle Ausgaben in NQ-Punkten (x q).
    """
    import datetime as dt
    jetzt = dt.datetime.now(dt.timezone.utc)
    heute = naechster_handelstag(jetzt.date())

    tage = ["Montag", "Dienstag", "Mittwoch", "Donnerstag", "Freitag", "Samstag", "Sonntag"]
    out = {"gueltig": heute.strftime("%Y-%m-%d"),
           "gueltig_text": f"{tage[heute.weekday()]}, {heute:%d.%m.}",
           "bullets": []}

    b = out["bullets"]

    # ── Kurs + Pivot aus der letzten QQQ-Kerze (klassisch: P = (H+L+C)/3) ──
    try:
        kerz = _yahoo("QQQ")["kerzen"]
        if len(kerz) >= 2:
            t, o, h, l, c = kerz[-2]        # letzte ABGESCHLOSSENE Kerze
            p = (h + l + c) / 3.0
            r1 = 2 * p - l
            s1 = 2 * p - h
            gestern = c
            tag = (spot_qqq - gestern) / gestern * 100 if gestern else 0
            out["pivot"] = round(p * q, 1)          # in NQ
            out["r1"] = round(r1 * q, 1)
            out["s1"] = round(s1 * q, 1)
            out["gestern"] = round(gestern * q, 2)
            out["tag_prozent"] = round(tag, 2)
            b.append(f"Vortagsschluss {gestern * q:,.0f} (NQ) — heute {tag:+.2f} % davon entfernt.")
            b.append(f"Pivot (NQ): {out['pivot']:,.0f} · S1 {out['s1']:,.0f} · R1 {out['r1']:,.0f}")
    except Exception as e:
        b.append(f"Pivot nicht berechenbar ({type(e).__name__}).")

    # ── Erwartete Tagesbewegung aus IV ──
    if iv30 > 0:
        em = spot_nq * (iv30 / 100.0) * (1 / math.sqrt(252))
        out["erwartet_pts"] = round(em, 0)
        out["erwartet_proz"] = round(em / spot_nq * 100, 2)
        b.append(f"Erwartete Tagesbewegung ±{em:,.0f} Punkte ({em / spot_nq * 100:.2f} %) aus IV {iv30:.1f} %.")

    # ── VIX: nicht nur die Zahl, sondern WAS man bei ihr erwarten soll ──
    try:
        v = _yahoo("^VIX")
        vix = float(v["preis"])
        out["vix"] = round(vix, 2)
        # 1 Sigma pro Tag aus der annualisierten Zahl (252 Handelstage)
        tag_proz = vix / math.sqrt(252)
        tag_pts = spot_nq * tag_proz / 100.0

        # Skala: was bei welchem VIX zu erwarten ist. Werte aus der langen
        # VIX-Verteilung (VIX ~ Vola p.a.; Tagesrange ~ 1,3 x 1-Sigma).
        skala = [
            (15, "unter 15", "sehr ruhig", "~0,9 %",
             "Boxen eng, Trends zäh — kleine Ziele, enge Stops, viel Geduld."),
            (20, "15 – 20", "normal", "1,0 – 1,25 %",
             "Normalbetrieb — normale Stops und Ziele, alles wie besprochen."),
            (30, "20 – 30", "nervös", "1,25 – 1,9 %",
             "Stops aufweiten, nicht zu früh aussteigen — die Ausschläge sind größer als dein Abstand."),
            (40, "30 – 40", "Angst", "1,9 – 2,5 %",
             "Bewegungen übertreiben — große Ziele denken, Position kleiner halten."),
            (999, "über 40", "Panik", "über 2,5 %",
             "Normale Regeln greifen nicht mehr — nur zuschauen oder extrem klein handeln."),
        ]
        stufe, eintraege = len(skala) - 1, []
        for i, (grenze, bereich, zustand, tagesrange, hinweis) in enumerate(skala):
            if vix < grenze:
                stufe = i
                break
        for i, (grenze, bereich, zustand, tagesrange, hinweis) in enumerate(skala):
            eintraege.append({"bereich": bereich, "zustand": zustand,
                              "tagesrange": tagesrange, "hinweis": hinweis,
                              "aktiv": i == stufe})
        zustand = skala[stufe][2]
        out["vix_block"] = {
            "vix": round(vix, 2),
            "zustand": zustand,
            "tag_proz": round(tag_proz, 2),
            "tag_pts": round(tag_pts, 0),
            "hinweis": skala[stufe][4],
            "skala": eintraege,
        }
        b.append(f"VIX {vix:.1f} = <b>{zustand}</b> · erwartet <b>±{tag_pts:,.0f} Punkte "
                 f"({tag_proz:.2f} %)</b> als normale Tagesbewegung. {skala[stufe][4]}")
    except Exception:
        pass

    # ── Sektoren (Rosme guckt XLK/XLY) ──
    sect = []
    for sym, name in (("XLK", "Tech"), ("XLY", "Konsum"), ("SMH", "Halbleiter")):
        try:
            d = _yahoo(sym)
            if d["prev"]:
                pct = (d["preis"] - d["prev"]) / d["prev"] * 100
                sect.append((name, round(pct, 2)))
        except Exception:
            pass
    if sect:
        out["sektoren"] = sect
        schlecht = [n for n, p in sect if p < -0.3]
        b.append("Sektoren: " + ", ".join(f"{n} {p:+.2f} %" for n, p in sect) +
                 (" — drückt den Markt." if schlecht else " — trägt den Markt."))

    # ── Zusammenhang in einem Satz ──
    return out


def flow_block(daten: dict) -> dict:
    """FLOW: was HEUTE an Optionen durch die Boerse gegangen ist.

    Warum das nicht das GEX ersetzt, sondern daneben gehoert:
    das GEX haengt am Open Interest — und das veroeffentlicht die OCC nur
    1x/Tag (Tagesende), mehr gibt es auch gegen Geld nicht. Diese Zahl hier
    haengt am VOLUMEN, und das kommt minuetlich an. Sie bewegt sich also
    wirklich intraday, waehrend das OI stillsteht.

    GERECHNET wird der PRAeMIEN-Druck, nicht die Kontraktzahl: 10.000
    OTM-Scheine fuer 5 Cent sagen weniger als 200 ATM-Kontrakte.
        score_tag = 100 x (Call-Prämie - Put-Prämie) / (Call + Put)

    EHRLICHE GRENZE (gemessen 2026-12-07): die Kette zeigt KEINE
    Aggressor-Seite — ob ein Kontrakt aggressiv GEKAUFT oder VERKAUFT wurde,
    laesst sich daraus nicht lesen. Dafuer braeuchte man Tickdaten mit
    Bid/Ask-Seite, und die gibt es fuer CME-Optionen gratis nirgends.
    Gemessen wird also Aktivitaet + Seite (Call vs. Put) + Dringlichkeit
    (0DTE-Anteil), nicht Kauf gegen Verkauf.
    """
    heute = datetime.now(timezone.utc).date()
    cv = pv = cp = pp = dv = n0 = 0.0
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
        vol = float(o.get("volume") or 0)
        if vol <= 0:
            continue
        bid = float(o.get("bid") or 0)
        ask = float(o.get("ask") or 0)
        mid = (bid + ask) / 2.0 if (bid > 0 and ask > 0) else float(o.get("last_trade_price") or 0)
        praemie = vol * mid * 100.0
        dv += vol * float(o.get("delta") or 0)
        if tage == 0:
            n0 += vol
        if m.group(3) == "C":
            cv += vol
            cp += praemie
        else:
            pv += vol
            pp += praemie
    gesamt = cp + pp
    vol_ges = cv + pv
    return {
        "score_tag": round(100.0 * (cp - pp) / gesamt, 1) if gesamt > 0 else 0.0,
        "dte0": round(n0 / vol_ges * 100.0, 1) if vol_ges > 0 else 0.0,
        "cv": int(cv),
        "pv": int(pv),
        "cp_mio": round(cp / 1e6, 2),
        "pp_mio": round(pp / 1e6, 2),
        "dv_k": round(dv / 1e3, 1),
    }


def marktbild(res: dict, brief: dict) -> str:
    """Klartext: was die Zahlen gerade im Markt bedeuten.

    Erklaert nicht NUR den Zustand, sondern den Mechanismus dahinter —
    damit der User den Zusammenhang versteht statt nur Regeln zu befolgen.
    """
    spot = res["spot_nq"]
    flip = res.get("flip") or 0
    cw = res.get("call_wall") or 0
    pw = res.get("put_wall") or 0
    em = brief.get("erwartet_pts") or 0
    t = []

    if flip:
        ueber = spot > flip
        t.append(
            f"Der Kurs steht {abs(spot - flip):,.0f} Punkte {'über' if ueber else 'unter'} "
            f"der Gamma-Flip-Wall ({flip:,.0f}). "
            + ("Damit ist die Gamma-Lage **positiv**: Die Market Maker hedgen so, dass "
               "Bewegungen abgebremst werden. Der Markt neigt zu engen Ranges — Anstiege "
               "werden verkauft, Rücksetzer werden gekauft."
               if ueber else
               "Damit ist die Gamma-Lage **negativ**: Die Market Maker müssen in "
               "Bewegungsrichtung handeln und heizen Trends an. Rücksetzer werden nicht "
               "gehalten, Bewegungen laufen weiter."))

    if cw and spot:
        ab = cw - spot
        satz = (f"Nach oben ist die **Call Wall {cw:,.0f}** der erste echte Widerstand — "
                f"{ab:,.0f} Punkte Platz ({ab / spot * 100:.2f} %).")
        if em > 0:
            satz += f" Das ist rund {ab / em:.1f}× die erwartete Tagesbewegung (±{em:,.0f} Punkte)."
        t.append(satz)

    if pw and spot:
        ab = spot - pw
        satz = (f"Nach unten fängt die **Put Wall {pw:,.0f}** auf — "
                f"{ab:,.0f} Punkte entfernt ({ab / spot * 100:.2f} %).")
        if em > 0:
            satz += f" Auch das rund {ab / em:.1f}× die erwartete Bewegung."
        t.append(satz)

    d0 = res.get("d0") or {}
    if d0.get("call_wall"):
        t.append(f"Die 0DTE-Wände (Call {d0['call_wall']:,.0f} / Put {d0.get('put_wall') or 0:,.0f}) "
                 f"sind das Tagesgeschäft: sie wachsen über die Session und gelten nur heute.")

    # Was der User daraus macht
    if flip and spot:
        ueber = spot > flip
        t.append("**Was du daraus machst:** "
                 + ("Solange der Kurs über dem Flip bleibt, arbeitest du die Ränder der Box ab — "
                    "Käufe an der Put Wall, Verkäufe an der Call Wall, Stops eng. "
                    "Erst ein klarer Ausbruch über die Call Wall oder unter die Put Wall ändert das Bild."
                    if ueber else
                    "Solange der Kurs unter dem Flip bleibt, handelst du in Trendrichtung — "
                    "Pullbacks sind Einstiege, Fades gegen den Trend scheitern oft an der nächsten Wand. "
                    "Erst zurück über den Flip kippt das Bild."))
    return " ".join(t)


def main() -> int:
    q = quot()                      # NQ je QQQ-Punkt
    qqq = rechnen(QUELLE)           # alle Faelligkeiten, in QQQ-Punkten
    spot_nq = qqq["spot"] * q

    def nq(x: float) -> float:
        """QQQ-Punkte -> NQ-Punkte."""
        return round(x * q, 2)

    level = []
    for i, (strike, gex) in enumerate(qqq["top"], start=1):
        p = nq(strike)
        level.append({
            "rank": i,
            "qqq": strike,
            "nq": p,
            "gex": gex,
            "positiv": gex > 0,
            "abstand": round(p - spot_nq, 1),
            "prozent": round((p - spot_nq) / spot_nq * 100, 2),
        })

    # ── 0DTE: nur heute verfallende Kontrakte ────────────────────────
    # Am Wochenende existiert kein 0DTE-Verfall. Dann den NAECHSTEN Verfall
    # nehmen (z. B. Montag) — sonst haette man am Sonntagabend keine Werte.
    d0, d0_dte = None, 0
    for dte in range(0, 8):
        try:
            kandidat = rechnen(QUELLE, maxdte=dte)
        except Exception:
            continue
        if kandidat["call_wall"] or kandidat["put_wall"] or kandidat["top"]:
            d0, d0_dte = kandidat, dte
            break

    def blk(strike: float, vorhanden: bool = True) -> dict:
        if not strike:
            return {"vorhanden": vorhanden, "qqq": 0, "nq": 0, "abstand": 0, "prozent": 0}
        p = nq(strike)
        return {"vorhanden": vorhanden, "qqq": strike, "nq": p,
                "abstand": round(p - spot_nq, 1),
                "prozent": round((p - spot_nq) / spot_nq * 100, 2)}

    d0_block = {"vorhanden": False, "dte": d0_dte}
    if d0 and (d0["call_wall"] or d0["put_wall"] or d0["top"]):
        d0_level = []
        for i, (strike, gex) in enumerate(d0["top"], start=1):
            p = nq(strike)
            d0_level.append({
                "rank": i,
                "qqq": strike,
                "nq": p,
                "gex": gex,
                "positiv": gex > 0,
                "abstand": round(p - spot_nq, 1),
                "prozent": round((p - spot_nq) / spot_nq * 100, 2),
            })
        d0_block = {
            "vorhanden": True,
            "dte": d0_dte,
            "netto_mrd": round(d0["netto"] / 1e9, 2),
            "regime": "negativ" if d0["netto"] < 0 else "positiv",
            "call_wall": blk(d0["call_wall"]),
            "put_wall": blk(d0["put_wall"]),
            "flip": blk(d0["flip"], vorhanden=d0["flip_gefunden"]),
            "level": d0_level,
        }

    brief = analyse(qqq["spot"], spot_nq, qqq.get("iv30") or 0.0, q)

    # ── FLOW: volumenbasiert, bewegt sich INTRADAY (im Gegensatz zum OI) ──
    flow = flow_block(hole(QUELLE))
    jetzt = datetime.now(timezone.utc).isoformat(timespec="seconds")
    tag = jetzt[:10]

    # Verlauf anhaengen. Er bleibt ueber die Laeufe erhalten, weil data.json
    # im Repo liegt und bei jedem Lauf mitgeschrieben wird — keine zweite
    # Datei noetig. Begrenzt auf die letzten 3 Handelstage.
    verlauf = []
    if ZIEL.exists():
        try:
            verlauf = ((json.loads(ZIEL.read_text(encoding="utf-8")).get("flow") or {})
                       .get("verlauf") or [])
        except Exception:
            verlauf = []
    vorher = verlauf[-1] if verlauf else None
    punkt = {"ts": jetzt, "tag": tag, **flow}

    # MARGINALER Score: was seit dem letzten Lauf DAZUGEKOMMEN ist. Nur
    # vergleichbar, wenn es derselbe Handelstag ist — das Tagesvolumen laeuft
    # jeden Morgen auf 0 zurueck. Ohne Vorlaeufer gilt der Tageswert.
    dcp = dpp = 0.0
    if vorher and vorher.get("tag") == tag:
        dcp = flow["cp_mio"] - vorher.get("cp_mio", 0)
        dpp = flow["pp_mio"] - vorher.get("pp_mio", 0)
    punkt["score"] = (round(100.0 * (dcp - dpp) / (dcp + dpp), 1)
                      if (dcp + dpp) > 0 else flow["score_tag"])
    flow["score"] = punkt["score"]   # auch fuer die Anzeige des aktuellen Punkts

    verlauf.append(punkt)
    letzte_tage = sorted({p["tag"] for p in verlauf})[-3:]
    verlauf = [p for p in verlauf if p["tag"] in letzte_tage]
    flow["verlauf"] = verlauf

    daten = {
        "stand": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "gueltig": brief.get("gueltig", ""),
        "gueltig_text": brief.get("gueltig_text", ""),
        "brief": brief,
        "marktbild": marktbild({
            "spot_nq": spot_nq,
            "flip": nq(qqq["flip"]) if qqq["flip_gefunden"] else 0,
            "call_wall": nq(qqq["call_wall"]) if qqq["call_wall"] else 0,
            "put_wall": nq(qqq["put_wall"]) if qqq["put_wall"] else 0,
            "d0": {
                "call_wall": nq(d0["call_wall"]) if d0 and d0["call_wall"] else 0,
                "put_wall": nq(d0["put_wall"]) if d0 and d0["put_wall"] else 0,
            },
        }, brief),
        "quelle": f"{QUELLE} (CBOE, 15 min verzoegert) — umgerechnet auf NQ",
        "quot": round(q, 4),
        "spot_qqq": qqq["spot"],
        "spot_nq": round(spot_nq, 2),
        "netto_mrd": round(qqq["netto"] / 1e9, 2),
        "regime": "negativ" if qqq["netto"] < 0 else "positiv",
        "call_wall": blk(qqq["call_wall"]),
        "put_wall": blk(qqq["put_wall"]),
        "flip": blk(qqq["flip"], vorhanden=qqq["flip_gefunden"]),
        "level": level,
        "d0": d0_block,
        "flow": flow,
    }

    ZIEL.parent.mkdir(parents=True, exist_ok=True)
    ZIEL.write_text(json.dumps(daten, indent=2, ensure_ascii=False), encoding="utf-8")
    print(f"geschrieben: {ZIEL}")
    print(f"NQ {spot_nq:,.0f} | Regime {daten['regime']} | CW {daten['call_wall']['nq']:,.0f} | "
          f"PW {daten['put_wall']['nq']:,.0f} | Flip {daten['flip']['nq']:,.0f}")
    print(f"FLOW Tag {flow['score_tag']:+.1f} | marginal {punkt['score']:+.1f} | "
          f"0DTE {flow['dte0']:.0f} % | Prämie Call {flow['cp_mio']:.1f} Mio / Put {flow['pp_mio']:.1f} Mio")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
