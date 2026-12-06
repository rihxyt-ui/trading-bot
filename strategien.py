"""
Strategie-Labor: mehrere Handelsregeln unter gleichen Bedingungen vergleichen (nach Gebuehren).

Alle Regeln haben feste Standardwerte und werden NICHT auf die Daten optimiert. Das verringert die
Gefahr, dass ein Ergebnis nur Zufall ist. Es gibt keine Garantie: Vergangenheit sagt nichts sicher
ueber die Zukunft voraus.
"""

import json
import re
import time
import urllib.error
import urllib.request

import numpy as np
import pandas as pd

TAGE = 365                      # Krypto handelt an 365 Tagen
HL_INFO = "https://api.hyperliquid.xyz/info"
MIN_TRADES = 15                 # weniger Trades = Ergebnis nicht aussagekraeftig

# Gebuehren pro Seite (Kauf ODER Verkauf) in Prozent. Slippage = geschaetzter Preisnachteil (Annahme).
KOSTENMODELLE = {
    "hl_spot_taker": {"name": "Hyperliquid Spot, Market-Orders", "fee": 0.070, "slip": 0.05},
    "hl_spot_maker": {"name": "Hyperliquid Spot, Limit-Orders", "fee": 0.040, "slip": 0.02},
    "phantom_swap": {"name": "Phantom In-App-Swap", "fee": 0.85, "slip": 0.10},
}
PERP_TAKER, PERP_SLIP = 0.045, 0.03        # Hyperliquid Perps, Basis-Stufe
FUNDING = {"hebel": 3.0, "ein": 0.08, "aus": 0.02, "fenster": 7}   # Short-Hebel, Ein-/Ausstieg p.a.

# ---- Hebel (nur Richtungsstrategien, long). Perps auf Hyperliquid, isoliertes Margin.
HEBEL_STUFEN = [1, 2, 3, 5, 10, 20, 50]
HEBEL_MAX_STANDARD = {"BTC": 40.0, "ETH": 25.0, "SOL": 20.0}   # Annahme; wird bei Verbindung von Hyperliquid ueberschrieben
FUNDING_STANDARD_TAG = 0.00125 / 100 * 24                      # Annahme ohne Daten: Basiszins 0,00125 % pro Stunde
_MAXH = {}


# ------------------------------------------------------------------ Indikatoren
def ema(s, n):
    return s.ewm(span=n, adjust=False).mean()


def rsi(close, n=14):
    d = close.diff()
    auf = d.clip(lower=0).ewm(alpha=1 / n, adjust=False).mean()
    ab = (-d.clip(upper=0)).ewm(alpha=1 / n, adjust=False).mean()
    with np.errstate(divide="ignore", invalid="ignore"):
        return (100 - 100 / (1 + auf / ab)).fillna(50)


def atr(df, n=14):
    vor = df["Close"].shift(1)
    tr = pd.concat([df["High"] - df["Low"], (df["High"] - vor).abs(), (df["Low"] - vor).abs()], axis=1).max(axis=1)
    return tr.ewm(alpha=1 / n, adjust=False).mean()


# ------------------------------------------------------------------ Signale (0 = Cash, 1 = investiert)
# Rueckgabe: Wunschposition NACH dem Schlusskurs des jeweiligen Tages.
def sig_rsi(df, p=None):
    p = {"n": 14, "kauf": 30, "verkauf": 50, "stop": 10, "max_tage": 15, **(p or {})}
    r, c = rsi(df["Close"], p["n"]).values, df["Close"].values
    out, drin, ein, t0 = np.zeros(len(c)), False, 0.0, 0
    for i in range(len(c)):
        if not drin:
            if i > p["n"] * 3 and r[i] < p["kauf"]:
                drin, ein, t0 = True, c[i], i
        elif r[i] > p["verkauf"] or c[i] < ein * (1 - p["stop"] / 100) or i - t0 >= p["max_tage"]:
            drin = False
        out[i] = 1.0 if drin else 0.0
    return out


def sig_bollinger(df, p=None):
    p = {"n": 20, "k": 2.0, **(p or {})}
    c = df["Close"]
    mitte = c.rolling(p["n"]).mean()
    oben = mitte + p["k"] * c.rolling(p["n"]).std(ddof=0)
    cv, mv, ov = c.values, mitte.values, oben.values
    out, drin = np.zeros(len(cv)), False
    for i in range(len(cv)):
        if np.isnan(ov[i]):
            continue
        if not drin and cv[i] > ov[i]:
            drin = True
        elif drin and cv[i] < mv[i]:
            drin = False
        out[i] = 1.0 if drin else 0.0
    return out


def sig_ema(df, p=None):
    p = {"kurz": 20, "lang": 50, **(p or {})}
    c = df["Close"]
    s = (ema(c, p["kurz"]) > ema(c, p["lang"])).astype(float).to_numpy(copy=True)
    s[: p["lang"]] = 0.0
    return s


def sig_macd(df, p=None):
    p = {"schnell": 12, "langsam": 26, "signal": 9, "atr_faktor": 2.0, **(p or {})}
    c = df["Close"]
    macd = ema(c, p["schnell"]) - ema(c, p["langsam"])
    sg = ema(macd, p["signal"])
    a = atr(df).values
    m, s, cv = macd.values, sg.values, c.values
    out, drin, stop = np.zeros(len(cv)), False, 0.0
    for i in range(p["langsam"] + p["signal"], len(cv)):
        if not drin:
            if m[i] > s[i] and m[i - 1] <= s[i - 1] and m[i] > 0:
                drin, stop = True, cv[i] - p["atr_faktor"] * a[i]
        elif m[i] < s[i] or cv[i] < stop:
            drin = False
        out[i] = 1.0 if drin else 0.0
    return out


def sig_volumen(df, p=None):
    p = {"n": 20, "faktor": 2.5, "haltetage": 5, "stop": 5.0, **(p or {})}
    v = df["Volume"].astype(float)
    schnitt = v.rolling(p["n"]).mean().shift(1).values
    vv, o, c = v.values, df["Open"].values, df["Close"].values
    out, drin, ein, t0 = np.zeros(len(c)), False, 0.0, 0
    for i in range(p["n"] + 1, len(c)):
        if not drin:
            if schnitt[i] > 0 and vv[i] > p["faktor"] * schnitt[i] and c[i] > o[i] and c[i] > c[i - 1]:
                drin, ein, t0 = True, c[i], i
        elif i - t0 >= p["haltetage"] or c[i] < ein * (1 - p["stop"] / 100):
            drin = False
        out[i] = 1.0 if drin else 0.0
    return out


STRATEGIEN = [
    {"id": "rsi", "name": "RSI Mean Reversion", "fn": sig_rsi,
     "text": "Kauft, wenn der RSI unter 30 fällt (überverkauft), verkauft über 50, nach 15 Tagen oder bei -10 %."},
    {"id": "boll", "name": "Bollinger Breakout", "fn": sig_bollinger,
     "text": "Kauft beim Ausbruch über das obere Bollinger-Band (20 Tage, 2 Abweichungen), verkauft unter dem Mittelband."},
    {"id": "ema", "name": "Trend Follower EMA 20/50", "fn": sig_ema,
     "text": "Investiert, solange der schnelle Durchschnitt (20) über dem langsamen (50) liegt."},
    {"id": "macd", "name": "MACD Momentum", "fn": sig_macd,
     "text": "Kauft bei MACD-Kreuzung nach oben über Null, verkauft bei Gegenkreuzung oder bei Stop (2 × ATR)."},
    {"id": "vol", "name": "Volume Spike Scanner", "fn": sig_volumen,
     "text": "Kauft Tage mit mehr als 2,5-fachem Durchschnittsvolumen und steigendem Kurs, hält 5 Tage, Stop -5 %."},
]


# ------------------------------------------------------------------ Backtest-Kern
def lauf_asset(df, signal, kosten_pct, extra_verzoegerung):
    """Tagesrenditen. Signal vom Schlusskurs des Tages t wird ab t+1 gehalten (+ optional 1 Tag Verzoegerung)."""
    pos = pd.Series(signal, index=df.index).shift(1 + extra_verzoegerung).fillna(0.0)
    ret = df["Close"].pct_change().fillna(0.0)
    handel = pos.diff().abs().fillna(pos.abs())
    return pos * ret - handel * kosten_pct / 100, pos, handel


def trades_liste(pos, r):
    """Rendite je abgeschlossenem Trade (inkl. Ein- und Ausstiegskosten)."""
    p, rr, n, i, res = pos.values, r.values, len(pos), 0, []
    while i < n:
        if p[i] > 0 and (i == 0 or p[i - 1] == 0):
            j = i
            while j < n and p[j] > 0:
                j += 1
            res.append(float(np.prod(1 + rr[i:min(j + 1, n)]) - 1))
            i = j
        else:
            i += 1
    return res


def metriken(r):
    r = r.dropna()
    if len(r) < 30:
        return {"cagr": 0.0, "vola": 0.0, "sharpe": 0.0, "dd": 0.0, "faktor": 1.0}
    kurve = (1 + r).cumprod()
    jahre = max((r.index[-1] - r.index[0]).days / 365.25, 1 / 365)
    end = float(kurve.iloc[-1])
    sd = float(r.std())
    return {"cagr": end ** (1 / jahre) - 1 if end > 0 else -1.0,
            "vola": sd * TAGE ** 0.5,
            "sharpe": float(r.mean()) / sd * TAGE ** 0.5 if sd > 0 else 0.0,
            "dd": float((kurve / kurve.cummax() - 1).min()), "faktor": end}


def haelften(r):
    r = r.dropna()
    k = int(len(r) * 0.6)
    return metriken(r.iloc[:k])["sharpe"], metriken(r.iloc[k:])["sharpe"]


def kosten_prozent(modell):
    m = KOSTENMODELLE[modell]
    return m["fee"] + m["slip"]


def richtungs_strategie(ohlcv, strat, signale, modell, verz):
    """Gleichgewichtetes Portfolio ueber alle Werte. Rueckgabe: Rendite-Reihe, Trades, Auslastung, Kosten p.a."""
    kp = kosten_prozent(modell)
    rs, trades, expo, kost = {}, [], [], {}
    for sym, df in ohlcv.items():
        r, pos, handel = lauf_asset(df, signale[(strat["id"], sym)], kp, verz)
        rs[sym], kost[sym] = r, handel * kp / 100
        trades += trades_liste(pos, r)
        expo.append(float(pos.mean()))
    port = pd.concat(rs, axis=1).mean(axis=1)
    kosten_pa = float(pd.concat(kost, axis=1).mean(axis=1).mean() * TAGE)
    return port, trades, float(np.mean(expo)), kosten_pa


def funding_signal(s):
    """0/1 je Tag: Hedge halten, wenn das 7-Tage-Funding (hochgerechnet auf ein Jahr) hoch genug ist (mit Ein-/Ausstiegsschwelle)."""
    pa = (s.rolling(FUNDING["fenster"]).mean() * TAGE).values
    sig, drin = np.zeros(len(s)), False
    for i in range(len(s)):
        if np.isnan(pa[i]):
            continue
        if not drin and pa[i] > FUNDING["ein"]:
            drin = True
        elif drin and pa[i] < FUNDING["aus"]:
            drin = False
        sig[i] = 1.0 if drin else 0.0
    return sig


def funding_strategie(tagesfunding, verz):
    """
    Marktneutral: Spot kaufen + gleich grossen Perp-Short. Einnahme = Funding (Bruchteil des Betrags pro Tag).
    Eingesetztes Kapital = Betrag * (1 + 1/Hebel) (Spot + Sicherheit fuer den Short).
    NICHT modelliert: Preisabweichung Spot/Perp (Basis), Liquidation des Shorts, Ausfall der Plattform.
    """
    f = 1 / (1 + 1 / FUNDING["hebel"])
    kosten_seite = (KOSTENMODELLE["hl_spot_taker"]["fee"] + KOSTENMODELLE["hl_spot_taker"]["slip"]
                    + PERP_TAKER + PERP_SLIP) / 100 * f
    rs, trades, expo, kost = {}, [], [], {}
    for coin in tagesfunding.columns:
        s = tagesfunding[coin].dropna()
        pos = pd.Series(funding_signal(s), index=s.index).shift(1 + verz).fillna(0.0)
        handel = pos.diff().abs().fillna(pos.abs())
        r = pos * s * f - handel * kosten_seite
        rs[coin], kost[coin] = r, handel * kosten_seite
        trades += trades_liste(pos, r)
        expo.append(float(pos.mean()))
    port = pd.concat(rs, axis=1).mean(axis=1)
    return port, trades, float(np.mean(expo)), float(pd.concat(kost, axis=1).mean(axis=1).mean() * TAGE)


# ------------------------------------------------------------------ Hebel
def lade_max_hebel():
    """Holt den maximalen Hebel je Coin von Hyperliquid (oeffentlich). Bei Fehler bleiben die Standardwerte."""
    try:
        for u in hl_post({"type": "meta"})["universe"]:
            _MAXH[u["name"]] = float(u["maxLeverage"])
        return True
    except Exception:
        return False


def max_hebel(coin):
    return float(_MAXH.get(coin) or HEBEL_MAX_STANDARD.get(coin, 10.0))


def wirk_hebel(coin, hebel):
    return max(1.0, min(float(hebel), max_hebel(coin)))


def liq_preis(p0, hebel, coin):
    """Liquidationspreis einer Long-Position (isoliertes Margin). Wartungsmargin = 1 / (2 x Maximalhebel). Naeherung."""
    mm = 1.0 / (2.0 * max_hebel(coin))
    return p0 * (1.0 - 1.0 / hebel) / (1.0 - mm)


def lauf_asset_hebel(df, signal, coin, hebel, extra_verzoegerung, funding_tag=None):
    """
    Long mit Hebel, Tag fuer Tag. Eintritt zum Schlusskurs des Vortags (wie im 1x-Modell), Margin = 1 Einheit Eigenkapital.
    Kosten: Perp-Taker-Gebuehr + Slippage auf die Positionsgroesse (Ein- und Ausstieg), Funding taeglich auf die Positionsgroesse.
    Liquidation: Tagestief <= Liquidationspreis -> die gesamte Margin dieser Position ist weg; neuer Einstieg erst bei neuem Signal.
    Rueckgabe: (Tagesrenditen, Position (1 = im Markt), Anzahl Liquidationen).
    """
    L = wirk_hebel(coin, hebel)
    kp = (PERP_TAKER + PERP_SLIP) / 100
    sig = pd.Series(signal, index=df.index).shift(1 + extra_verzoegerung).fillna(0.0).values
    c, lo = df["Close"].values, df["Low"].values
    n = len(c)
    f = np.full(n, FUNDING_STANDARD_TAG)
    if funding_tag is not None and len(funding_tag):
        fs = funding_tag.reindex(df.index).values
        f = np.where(np.isnan(fs), FUNDING_STANDARD_TAG, fs)
    r, pe = np.zeros(n), np.zeros(n)
    drin = gesperrt = False
    eq_prev = 1.0
    p0 = liq = kosten = 0.0
    liqs = 0
    for i in range(n):
        will = sig[i] > 0
        if not will:
            gesperrt = False
        if drin and not will:                       # Ausstieg zum Schlusskurs des Vortags
            fee = L * (c[i - 1] / p0) * kp
            r[i] = (eq_prev - fee) / eq_prev - 1.0
            drin = False
            continue
        if will and not drin and not gesperrt and i > 0:
            drin, p0, eq_prev, kosten = True, c[i - 1], 1.0, L * kp
            liq = liq_preis(p0, L, coin) if L > 1 else 0.0
        if not drin:
            continue
        pe[i] = 1.0
        kosten += L * (c[i] / p0) * f[i]
        eq = 1.0 + L * (c[i] / p0 - 1.0) - kosten
        if (L > 1 and lo[i] <= liq) or eq <= 0:     # Liquidation
            r[i], drin, gesperrt = -1.0, False, True
            liqs += 1
            continue
        r[i] = eq / eq_prev - 1.0
        eq_prev = eq
    return pd.Series(r, index=df.index), pd.Series(pe, index=df.index), liqs


def richtungs_strategie_hebel(ohlcv, strat, signale, verz, hebel, funding=None):
    rs, trades, liqs = {}, [], 0
    for sym, df in ohlcv.items():
        coin = coin_aus_symbol(sym)
        ft = funding[coin] if (funding is not None and not funding.empty and coin in funding.columns) else None
        r, pos, n_liq = lauf_asset_hebel(df, signale[(strat["id"], sym)], coin, hebel, verz, ft)
        rs[sym] = r
        trades += trades_liste(pos, r)
        liqs += n_liq
    return pd.concat(rs, axis=1).mean(axis=1), trades, liqs


def hebel_zeile(r, trades, liqs, hebel):
    m = metriken(r)
    h1, h2 = haelften(r)
    return {"hebel": hebel, "cagr": m["cagr"] * 100, "dd": m["dd"] * 100, "faktor": m["faktor"],
            "sharpe_h1": h1, "sharpe_h2": h2, "trades": len(trades), "liq": liqs,
            "frei": bool(h1 > 0 and h2 > 0 and m["cagr"] > 0 and liqs == 0 and len(trades) >= MIN_TRADES)}


# ------------------------------------------------------------------ Vergleich
def zeile(sid, name, text, typ, r, trades, expo, kosten_pa, r_ohne_verz=None, plattform=None):
    m = metriken(r)
    h1, h2 = haelften(r)
    gewinne = [t for t in trades if t > 0]
    verluste = [-t for t in trades if t <= 0]
    payoff = (np.mean(gewinne) / np.mean(verluste)) if gewinne and verluste else None
    return {"id": sid, "name": name, "text": text, "typ": typ, "cagr": m["cagr"] * 100, "vola": m["vola"] * 100,
            "sharpe": m["sharpe"], "dd": m["dd"] * 100, "faktor": m["faktor"], "trades": len(trades),
            "trefferquote": (len(gewinne) / len(trades) * 100) if trades else None,
            "payoff": payoff, "auslastung": expo * 100, "kosten_pa": kosten_pa * 100,
            "sharpe_h1": h1, "sharpe_h2": h2, "stabil": bool(h1 > 0 and h2 > 0),
            "cagr_ohne_verz": (metriken(r_ohne_verz)["cagr"] * 100) if r_ohne_verz is not None else None,
            "cagr_plattform": plattform or {}}


def rechne_vergleich(ohlcv, funding, kapital, modell="hl_spot_taker", hinweise=None):
    """
    ohlcv: {Symbol: DataFrame(Open, High, Low, Close, Volume)}, funding: DataFrame (Tage x Coins) oder None.
    Alle Zeilen werden auf denselben Zeitraum gekuerzt (fairer Vergleich).
    """
    hinweise = list(hinweise or [])
    if not ohlcv:
        raise ValueError("Keine Kursdaten vorhanden.")
    signale = {(s["id"], sym): s["fn"](df) for s in STRATEGIEN for sym, df in ohlcv.items()}
    start = min(df.index[0] for df in ohlcv.values())
    ende = min(df.index[-1] for df in ohlcv.values())
    if funding is not None and not funding.empty:
        start, ende = max(start, funding.index[0]), min(ende, funding.index[-1])
    if (ende - start).days < 365:
        raise ValueError("Der gemeinsame Zeitraum ist kuerzer als 1 Jahr - zu wenig Daten fuer einen Vergleich.")

    def kuerzen(r):
        return r.loc[start:ende]

    zeilen, kurven = [], {}
    # Buy & Hold als Massstab
    bh = kuerzen(pd.concat({s: d["Close"].pct_change().fillna(0.0) for s, d in ohlcv.items()}, axis=1).mean(axis=1))
    zeilen.append(zeile("bh", "Buy & Hold (Vergleich)", "Einfach halten, gleich gewichtet.", "richtung", bh, [], 1.0, 0.0))
    kurven["bh"] = bh
    for s in STRATEGIEN:
        r, tr, ex, kp = richtungs_strategie(ohlcv, s, signale, modell, 1)
        r0 = richtungs_strategie(ohlcv, s, signale, modell, 0)[0]
        plat = {m: metriken(kuerzen(richtungs_strategie(ohlcv, s, signale, m, 1)[0]))["cagr"] * 100
                for m in KOSTENMODELLE}
        z1 = zeile(s["id"], s["name"], s["text"], "richtung", kuerzen(r), tr, ex, kp, kuerzen(r0), plat)
        z1["hebel_tabelle"] = []
        for lv in HEBEL_STUFEN:
            if lv == 1:
                rl, trl, ql = r, tr, 0
            else:
                rl, trl, ql = richtungs_strategie_hebel(ohlcv, s, signale, 1, lv, funding)
            hz = hebel_zeile(kuerzen(rl), trl, ql, lv)
            if lv == 1:
                hz["liq"] = 0
            z1["hebel_tabelle"].append(hz)
        zeilen.append(z1)
        kurven[s["id"]] = kuerzen(r)
    if funding is not None and not funding.empty:
        r, tr, ex, kp = funding_strategie(funding, 1)
        r0 = funding_strategie(funding, 0)[0]
        z = zeile("fund", "Funding Arbitrage", "Spot kaufen + gleich großen Short auf Perps: Einnahme sind die Funding-Zahlungen.",
                  "neutral", kuerzen(r), tr, ex, kp, kuerzen(r0))
        zeilen.append(z)
        kurven["fund"] = kuerzen(r)
    else:
        hinweise.append("Funding Arbitrage fehlt: Die Funding-Daten von Hyperliquid konnten nicht geladen werden.")

    for z in zeilen:
        z["score"] = min(z["sharpe_h1"], z["sharpe_h2"]) if (z["trades"] >= MIN_TRADES or z["id"] == "bh") else None
        z["wenig_trades"] = z["id"] != "bh" and z["trades"] < MIN_TRADES
    basis = kapital if kapital and kapital > 0 else 10_000.0
    for z in zeilen:
        z["endwert"] = basis * z["faktor"]
    x = [str(d.date()) for d in kurven["bh"].index[::5]]
    kv = {z["name"]: [round(float(basis * v), 2) for v in (1 + kurven[z["id"]]).cumprod().iloc[::5]] for z in zeilen}
    return {"zeitraum": [str(start.date()), str(ende.date())], "basis": basis, "kapital_gesetzt": bool(kapital and kapital > 0),
            "kostenmodell": KOSTENMODELLE[modell]["name"], "max_hebel": {coin_aus_symbol(s_): max_hebel(coin_aus_symbol(s_)) for s_ in ohlcv},
            "zeilen": zeilen, "kurven": kv, "x": x,
            "urteil": urteil(zeilen, hinweise), "hinweise": hinweise,
            "erstellt": time.strftime("%Y-%m-%d %H:%M")}


def urteil(zeilen, hinweise):
    """Fasst das Ergebnis in Klartext zusammen. Wertet nur aus, was die Zahlen hergeben."""
    t = []
    bh = next(z for z in zeilen if z["id"] == "bh")
    rich = [z for z in zeilen if z["typ"] == "richtung" and z["id"] != "bh"]
    gueltig = sorted([z for z in rich if z["score"] is not None and z["score"] > 0], key=lambda z: -z["score"])
    if gueltig:
        b = gueltig[0]
        schlaegt = b["sharpe"] > bh["sharpe"]
        t.append(f"Beste Richtungsstrategie: {b['name']} mit {b['cagr']:.1f} % p. a., größtem Rückgang {b['dd']:.1f} % und "
                 f"{b['trades']} Trades, nach Gebühren. In beiden Zeithälften im Plus.")
        t.append("Gegenüber Buy & Hold: " + (
            f"besseres Verhältnis von Ertrag zu Risiko (Sharpe {b['sharpe']:.2f} gegen {bh['sharpe']:.2f})"
            if schlaegt else f"kein besseres Verhältnis von Ertrag zu Risiko (Sharpe {b['sharpe']:.2f} gegen {bh['sharpe']:.2f})")
            + f", Buy & Hold erzielte {bh['cagr']:.1f} % p. a. bei {bh['dd']:.1f} % größtem Rückgang.")
    else:
        t.append("Keine der fünf Richtungsstrategien war nach Gebühren in beiden Zeithälften profitabel (mit genug Trades). "
                 "Keine davon ist ein Kandidat für echtes Geld.")
    schwach = [z["name"] for z in rich if z["wenig_trades"]]
    if schwach:
        t.append(f"Zu wenige Trades für eine Aussage (unter {MIN_TRADES}): {', '.join(schwach)}.")
    f = next((z for z in zeilen if z["id"] == "fund"), None)
    if f:
        t.append(f"Funding Arbitrage (marktneutral): {f['cagr']:.1f} % p. a. auf das eingesetzte Kapital, ca. {f['auslastung']:.0f} % der Zeit aktiv. "
                 + ("In beiden Zeithälften positiv. " if f["stabil"] else "Nicht in beiden Zeithälften positiv. ")
                 + "Die Sharpe-Zahl ist hier zu schön: Preisabweichungen zwischen Spot und Perp, Liquidationsrisiko des Shorts und "
                   "Plattformrisiko sind nicht eingerechnet. Der Vergleich mit den anderen Strategien ist nur grob.")
    if rich and rich[0].get("cagr_plattform"):
        schnitt = {m: np.mean([z["cagr_plattform"][m] for z in rich]) for m in KOSTENMODELLE}
        t.append(f"Gebühren entscheiden: Im Schnitt der aktiven Strategien {schnitt['hl_spot_taker']:.1f} % p. a. bei Hyperliquid-Spot, "
                 f"aber {schnitt['phantom_swap']:.1f} % p. a. mit dem Phantom-In-App-Swap (0,85 % je Kauf/Verkauf).")
    t.append("Vorsicht: Aus mehreren Strategien den Gewinner zu wählen ist selbst eine Auswahl, die zufällig gut aussehen kann. "
             "Prüfe ihn zuerst Wochen lang ohne echtes Geld oder mit sehr kleinem Einsatz.")
    return t


# ------------------------------------------------------------------ Daten laden (nur auf deinem PC moeglich)
def lade_ohlcv(symbole, start):
    import yfinance as yf
    roh = yf.download(list(symbole), start=start, auto_adjust=True, progress=False, group_by="ticker")
    res = {}
    for s in symbole:
        try:
            if isinstance(roh.columns, pd.MultiIndex):
                d = roh[s] if s in set(roh.columns.get_level_values(0)) else roh.xs(s, axis=1, level=1)
            else:
                d = roh
            d = d[["Open", "High", "Low", "Close", "Volume"]].dropna()
        except KeyError:
            continue
        if getattr(d.index, "tz", None) is not None:
            d.index = d.index.tz_localize(None)
        d.index = pd.to_datetime(d.index).normalize()
        if len(d) > 250:
            res[s] = d
    return res


def hl_post(body, versuche=4):
    daten = json.dumps(body).encode()
    letzter = None
    for v in range(versuche):
        req = urllib.request.Request(HL_INFO, daten, {"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=25) as a:
                return json.loads(a.read())
        except urllib.error.HTTPError as e:
            letzter = e
            if e.code == 429:
                time.sleep(3 * (v + 1))
                continue
            raise
        except (urllib.error.URLError, TimeoutError) as e:
            letzter = e
            time.sleep(2)
    raise RuntimeError(f"Hyperliquid nicht erreichbar: {letzter}")


def lade_funding(coins, tage, cache_datei, fortschritt=lambda t: None):
    """Stuendliche Funding-Raten, lokal zwischengespeichert. Rueckgabe: DataFrame (Tage x Coins), Bruchteil pro Tag."""
    try:
        cache = json.loads(cache_datei.read_text(encoding="utf-8"))
    except Exception:
        cache = {}
    jetzt = int(time.time() * 1000)
    for coin in coins:
        eintraege = cache.get(coin, [])
        start = eintraege[-1][0] + 1 if eintraege else jetzt - tage * 86_400_000
        while True:
            fortschritt(f"Funding {coin}: {len(eintraege)} Stunden geladen …")
            daten = hl_post({"type": "fundingHistory", "coin": coin, "startTime": start})
            neu = [[int(d["time"]), float(d["fundingRate"])] for d in daten if int(d["time"]) >= start]
            if not neu:
                break
            eintraege += neu
            start = neu[-1][0] + 1
            if neu[-1][0] > jetzt - 5_400_000:
                break
            time.sleep(1.0)               # Rate-Limit der Schnittstelle schonen
        cache[coin] = eintraege
        cache_datei.write_text(json.dumps(cache), encoding="utf-8")
    spalten = {}
    for coin in coins:
        d = pd.DataFrame(cache.get(coin, []), columns=["t", "rate"])
        if d.empty:
            continue
        d.index = pd.to_datetime(d["t"], unit="ms").dt.normalize()
        tag = d["rate"].groupby(level=0).sum()
        spalten[coin] = tag.iloc[:-1] if len(tag) > 1 else tag      # heutigen, unvollstaendigen Tag weglassen
    return pd.DataFrame(spalten).dropna() if spalten else pd.DataFrame()


def hl_kontowert(adresse):
    """Nur lesen (oeffentliche Adresse). Zaehlt Perps-Konto + USDC im Spot-Konto."""
    if not re.fullmatch(r"0x[0-9a-fA-F]{40}", adresse or ""):
        raise ValueError("Die Adresse muss mit 0x beginnen und 42 Zeichen lang sein.")
    perp = float(hl_post({"type": "clearinghouseState", "user": adresse})["marginSummary"]["accountValue"])
    spot = 0.0
    try:
        for b in hl_post({"type": "spotClearinghouseState", "user": adresse}).get("balances", []):
            if b.get("coin") == "USDC":
                spot += float(b.get("total", 0))
    except Exception:
        pass
    return {"gesamt": perp + spot, "perps": perp, "spot_usdc": spot}


def hl_mids():
    """Aktuelle Mittelkurse aller Perps (oeffentlich, ohne Anmeldung)."""
    res = {}
    for k, v in hl_post({"type": "allMids"}).items():
        if not k.startswith("@"):
            try:
                res[k] = float(v)
            except (TypeError, ValueError):
                pass
    return res


def lade_hl_kerzen(coin, tage=400):
    """Abgeschlossene Tageskerzen (UTC) von Hyperliquid. Der heutige, noch laufende Tag fehlt bewusst."""
    jetzt = int(time.time() * 1000)
    daten = hl_post({"type": "candleSnapshot",
                     "req": {"coin": coin, "interval": "1d", "startTime": jetzt - tage * 86_400_000, "endTime": jetzt}})
    zeilen = [(pd.Timestamp(int(k["t"]), unit="ms").normalize(), float(k["o"]), float(k["h"]), float(k["l"]),
               float(k["c"]), float(k["v"])) for k in daten if int(k["T"]) <= jetzt]
    df = pd.DataFrame(zeilen, columns=["t", "Open", "High", "Low", "Close", "Volume"])
    return df.set_index("t") if len(df) else df


INTERVALLE = {"1m": 60_000, "5m": 300_000, "15m": 900_000, "1h": 3_600_000, "4h": 14_400_000, "1d": 86_400_000}
_COINS = {"zeit": 0.0, "liste": []}


def lade_kerzen_iv(coin, iv, n=300):
    """Kerzen fuer den Chart (inkl. der laufenden Kerze). Zeile: [Zeit ms, Open, High, Low, Close, Volumen]."""
    ms = INTERVALLE[iv]
    jetzt = int(time.time() * 1000)
    daten = hl_post({"type": "candleSnapshot", "req": {"coin": coin, "interval": iv, "startTime": jetzt - n * ms, "endTime": jetzt}})
    return [[int(k["t"]), float(k["o"]), float(k["h"]), float(k["l"]), float(k["c"]), float(k["v"])] for k in daten]


def hl_coins():
    """Alle handelbaren Perp-Maerkte von Hyperliquid (1 Stunde zwischengespeichert)."""
    if time.time() - _COINS["zeit"] < 3600 and _COINS["liste"]:
        return _COINS["liste"]
    try:
        liste = [u["name"] for u in hl_post({"type": "meta"})["universe"] if not u.get("isDelisted")]
        _COINS.update(zeit=time.time(), liste=liste)
    except Exception:
        if not _COINS["liste"]:
            return ["BTC", "ETH", "SOL"]
    return _COINS["liste"]


def coin_aus_symbol(sym):
    return sym.upper().replace("-USD", "").replace("-USDT", "")
