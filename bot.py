"""
Trend-Bot (nur PAPER-Trading, kein echtes Geld)

Idee: Jeder ETF im Universum bekommt einen festen Anteil am Depot. Liegt sein Kurs
über dem gleitenden Durchschnitt (Standard: 200 Tage), wird er gehalten, sonst bleibt
sein Anteil in Cash. Entschieden wird einmal pro Monat.

Befehle:
  python bot.py backtest          Strategie an historischen Daten pruefen
  python bot.py signale           Heutige Zielaufteilung anzeigen (keine Orders)
  python bot.py status            Paper-Konto und Positionen anzeigen
  python bot.py run               Testlauf: zeigt geplante Orders, sendet NICHTS
  python bot.py run --senden      Sendet die Orders an das PAPER-Konto
  python bot.py fortsetzen        Hebt eine Schutz-Pause wieder auf
"""

import json
import os
import sys
from datetime import datetime, timedelta
from pathlib import Path

# Als EXE (PyInstaller) liegen Einstellungen, Schluessel und Protokoll neben der EXE-Datei
ORDNER = Path(sys.executable).parent if getattr(sys, "frozen", False) else Path(__file__).parent
CFG_DATEI = ORDNER / "einstellungen.json"
STATE_DATEI = ORDNER / "zustand.json"
LOG_DATEI = ORDNER / "bot.log"


# ---------------------------------------------------------------- Hilfsfunktionen
def log(text):
    print(text)
    with open(LOG_DATEI, "a", encoding="utf-8") as f:
        f.write(f"{datetime.now():%Y-%m-%d %H:%M:%S}  {text}\n")


STANDARD = {
    "handelsplatz": "alpaca",        # "alpaca" (Paper-Konto) oder "phantom" (manuell in der Phantom App)
    "universum": ["SPY", "EFA", "EEM", "IEF", "GLD", "VNQ"],
    "trend_tage": 200, "max_investiert_prozent": 95, "max_position_prozent": 100,
    "einsatz_limit_usd": 0, "gebuehr_prozent": 0.1, "backtest_start": "2005-01-01",
    "tagesverlust_stopp_prozent": 3, "max_drawdown_stopp_prozent": 15,
    "min_order_usd": 10, "toleranz_prozent": 2,
    "kapital_usd": 0, "hl_adresse": "",
    "labor_universum": ["BTC-USD", "ETH-USD", "SOL-USD"], "labor_start": "2020-06-01",
    "labor_kosten": "hl_spot_taker", "labor_funding_tage": 730,
    "invest_monatlich_usd": 0, "invest_max_pro_strategie_prozent": 40,
    "invest_funding_max_prozent": 30, "invest_min_live_tage": 30,
    "hebel": 1, "invest_hebel": 1, "tagesziel_usd": 0, "invest_hebel_ohne_freigabe": False,
    "hintergrund": False}


def lade_einstellungen():
    """Fehlende Werte (z. B. nach einem Update) werden mit Standardwerten ergaenzt."""
    if not CFG_DATEI.exists():
        CFG_DATEI.write_text(json.dumps(STANDARD, indent=2), encoding="utf-8")
    with open(CFG_DATEI, encoding="utf-8") as f:
        return {**STANDARD, **json.load(f)}


def lade_zustand():
    if STATE_DATEI.exists():
        return json.loads(STATE_DATEI.read_text(encoding="utf-8"))
    return {"letzter_rebalance_monat": None, "hoechststand": 0.0, "pausiert": False}


def speichere_zustand(z):
    STATE_DATEI.write_text(json.dumps(z, indent=2), encoding="utf-8")


def lade_preise(symbole, start):
    import yfinance as yf
    df = yf.download(list(symbole), start=start, auto_adjust=True, progress=False)["Close"]
    return df[list(symbole)].dropna()


# ---------------------------------------------------------------- Strategie
def zielgewichte(preise, tage, max_investiert_prozent, max_position_prozent=100):
    """Pro Wert: fester Anteil, wenn Kurs ueber dem Durchschnitt liegt, sonst 0 (Cash)."""
    sma = preise.rolling(tage).mean()
    slot = min(max_investiert_prozent / 100 / preise.shape[1], max_position_prozent / 100)
    return (preise > sma).astype(float) * slot


def backtest(preise, tage, gebuehr_prozent, max_investiert_prozent, max_position_prozent=100):
    """Tagesrenditen der Strategie. Entscheidung am Monatsende, Umsetzung am Folgetag."""
    w = zielgewichte(preise, tage, max_investiert_prozent, max_position_prozent)
    monatsende = preise.groupby(preise.index.to_period("M")).tail(1).index
    w = w.loc[monatsende].reindex(preise.index).ffill().shift(1).fillna(0.0)
    rend = preise.pct_change().fillna(0.0)
    brutto = (w * rend).sum(axis=1)
    kosten = w.diff().abs().sum(axis=1).fillna(0.0) * gebuehr_prozent / 100
    return (brutto - kosten).iloc[tage:]


def kennzahlen(rend):
    kurve = (1 + rend).cumprod()
    jahre = max((rend.index[-1] - rend.index[0]).days / 365.25, 0.01)
    pro_jahr = len(rend) / jahre                         # ca. 252 bei Boerse, 365 bei Krypto
    return (kurve.iloc[-1] ** (1 / jahre) - 1,           # Rendite pro Jahr
            rend.std() * pro_jahr ** 0.5,                # Schwankung pro Jahr
            (kurve / kurve.cummax() - 1).min())          # groesster Rueckgang


# ---------------------------------------------------------------- Schutz & Orders
def schutzpruefung(equity, last_equity, hoechststand, cfg):
    """Gibt (ok, grund, dauerhaft_pausieren) zurueck."""
    if hoechststand > 0:
        dd = (equity / hoechststand - 1) * 100
        if dd <= -cfg["max_drawdown_stopp_prozent"]:
            return False, f"Rueckgang vom Hoechststand {dd:.1f} % - Bot pausiert.", True
    if last_equity > 0:
        tag = (equity / last_equity - 1) * 100
        if tag <= -cfg["tagesverlust_stopp_prozent"]:
            return False, f"Tagesverlust {tag:.1f} % - heute keine Orders.", False
    return True, "", False


def plane_orders(equity, positionen, ziele, cfg):
    """positionen: {symbol: Wert in USD}, ziele: {symbol: Gewicht}. Verkaeufe zuerst."""
    orders = []
    for s, gewicht in ziele.items():
        ist = positionen.get(s, 0.0)
        diff = equity * gewicht - ist
        if gewicht == 0 and ist > cfg["min_order_usd"]:
            orders.append({"symbol": s, "aktion": "SCHLIESSEN", "betrag": ist})
        elif abs(diff) >= max(cfg["min_order_usd"], equity * cfg["toleranz_prozent"] / 100):
            orders.append({"symbol": s, "aktion": "KAUFEN" if diff > 0 else "VERKAUFEN",
                           "betrag": abs(diff)})
    orders.sort(key=lambda o: o["aktion"] == "KAUFEN")
    return orders


# ---------------------------------------------------------------- Broker (nur Paper)
def lade_env():
    datei = ORDNER / ".env"
    if datei.exists():
        for zeile in datei.read_text(encoding="utf-8").splitlines():
            if "=" in zeile and not zeile.strip().startswith("#"):
                k, v = zeile.split("=", 1)
                os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))


def verbinde():
    lade_env()
    key, secret = os.environ.get("ALPACA_KEY"), os.environ.get("ALPACA_SECRET")
    if not key or not secret:
        sys.exit("Keine API-Schluessel gefunden. Siehe LIESMICH.md, Schritt 3.")
    from alpaca.trading.client import TradingClient
    return TradingClient(key, secret, paper=True)   # bewusst fest: nur Paper-Trading


def sende(client, o):
    from alpaca.trading.enums import OrderSide, TimeInForce
    from alpaca.trading.requests import MarketOrderRequest
    if o["aktion"] == "SCHLIESSEN":
        client.close_position(o["symbol"])
    else:
        seite = OrderSide.BUY if o["aktion"] == "KAUFEN" else OrderSide.SELL
        client.submit_order(MarketOrderRequest(
            symbol=o["symbol"], notional=round(o["betrag"], 2),
            side=seite, time_in_force=TimeInForce.DAY))


# ---------------------------------------------------------------- Befehle
def hole_aktuelle_preise(cfg):
    tage = cfg["trend_tage"]
    start = (datetime.now() - timedelta(days=int(tage * 1.6) + 30)).strftime("%Y-%m-%d")
    preise = lade_preise(cfg["universum"], start)
    alter = (datetime.now().date() - preise.index[-1].date()).days
    if alter > 5:
        sys.exit(f"Kursdaten sind {alter} Tage alt - Abbruch.")
    if len(preise) <= tage:
        sys.exit("Zu wenig Kursdaten fuer den Durchschnitt - Abbruch.")
    return preise


def cmd_backtest(cfg):
    preise = lade_preise(cfg["universum"], cfg["backtest_start"])
    print(f"\nDaten: {preise.index[0].date()} bis {preise.index[-1].date()}  "
          f"(Start = juengster ETF im Universum)\n")
    print(f"{'Variante':<28}{'p.a.':>8}{'Schwankung':>12}{'Max. Rueckgang':>16}")
    zeilen = {}
    for t in sorted({150, cfg["trend_tage"], 250}):
        zeilen[f"Trend-Strategie ({t} Tage)"] = backtest(
            preise, t, cfg["gebuehr_prozent"], cfg["max_investiert_prozent"], cfg["max_position_prozent"])
    t0 = cfg["trend_tage"]
    zeilen["Alle ETFs halten (gleich)"] = preise.pct_change().fillna(0.0).mean(axis=1).iloc[t0:]
    erster = cfg["universum"][0]
    zeilen[f"Nur {erster} halten"] = preise[erster].pct_change().fillna(0.0).iloc[t0:]
    for name, r in zeilen.items():
        c, v, d = kennzahlen(r)
        print(f"{name:<28}{c:>8.1%}{v:>12.1%}{d:>16.1%}")
    print("\nTipp: Die drei Trend-Zeilen sollten aehnlich aussehen. Falls nur ein Wert gut ist,")
    print("ist das Zufall (Ueberanpassung) und kein Grund zum Vertrauen.")
    try:
        import matplotlib.pyplot as plt
        for name, r in zeilen.items():
            if name.startswith("Trend-Strategie (%d" % t0) or not name.startswith("Trend"):
                ((1 + r).cumprod() * 10000).plot(label=name, figsize=(10, 5))
        plt.legend(); plt.grid(True); plt.ylabel("Kapital"); plt.title("Backtest")
        plt.savefig(ORDNER / "backtest.png", dpi=120)
        print(f"Diagramm gespeichert: {ORDNER / 'backtest.png'}")
    except Exception as e:
        print(f"(Diagramm uebersprungen: {e})")


def cmd_signale(cfg):
    preise = hole_aktuelle_preise(cfg)
    tage = cfg["trend_tage"]
    sma = preise.rolling(tage).mean().iloc[-1]
    w = zielgewichte(preise, tage, cfg["max_investiert_prozent"], cfg["max_position_prozent"]).iloc[-1]
    print(f"\nStand: {preise.index[-1].date()}  (Trend = {tage}-Tage-Durchschnitt)\n")
    for s in preise.columns:
        status = "HALTEN" if w[s] > 0 else "CASH"
        print(f"{s:<6} Kurs {preise[s].iloc[-1]:>9.2f}  Durchschnitt {sma[s]:>9.2f}  "
              f"-> {status:<7} Ziel {w[s]:.1%}")
    print(f"\nCash-Anteil gesamt: {1 - w.sum():.1%}")


def cmd_status():
    z = lade_zustand()
    client = verbinde()
    k = client.get_account()
    print(f"\nPAPER-Konto  Wert: {float(k.equity):,.2f} USD  Cash: {float(k.cash):,.2f} USD")
    print(f"Hoechststand (Bot): {z['hoechststand']:,.2f}  Pausiert: {'JA' if z['pausiert'] else 'nein'}")
    print(f"Letztes Rebalancing: {z['letzter_rebalance_monat'] or 'noch nie'}\n")
    for p in client.get_all_positions():
        print(f"{p.symbol:<6} {float(p.market_value):>10,.2f} USD  ({float(p.unrealized_plpc):+.1%})")


def cmd_phantom(cfg):
    """Phantom-Modus: Zielbetraege anzeigen. Swaps machst du selbst in der Phantom App."""
    basis = cfg["einsatz_limit_usd"]
    if basis <= 0:
        sys.exit("Phantom-Modus: Bitte im Dashboard unter 'Einsatz & Risiko' ein Einsatz-Limit in USD festlegen.")
    preise = hole_aktuelle_preise(cfg)
    w = zielgewichte(preise, cfg["trend_tage"], cfg["max_investiert_prozent"],
                     cfg["max_position_prozent"]).iloc[-1]
    print(f"\nPHANTOM-MODUS - Zielaufteilung fuer {basis:,.0f} USD Einsatz (Stand {preise.index[-1].date()}):")
    for s in preise.columns:
        print(f"  {s:<10} {'HALTEN' if w[s] > 0 else 'CASH  '}  Ziel {basis * w[s]:>10,.2f} USD")
    print(f"  Rest als USDC/Cash: {basis * (1 - w.sum()):,.2f} USD")
    print("\nDiese Betraege gleichst du selbst in der Phantom App ab. Es wird nichts automatisch gesendet.")


def cmd_run(cfg, senden, erzwingen):
    if cfg["handelsplatz"] == "phantom":
        return cmd_phantom(cfg)
    z = lade_zustand()
    client = verbinde()
    k = client.get_account()
    equity, last_equity = float(k.equity), float(k.last_equity)
    z["hoechststand"] = max(z["hoechststand"], equity)
    if z["pausiert"]:
        speichere_zustand(z)
        sys.exit("Bot ist pausiert (Schutz). Konto pruefen, dann: python bot.py fortsetzen")
    if k.trading_blocked or k.account_blocked:
        sys.exit("Konto ist beim Broker gesperrt - Abbruch.")
    ok, grund, pause = schutzpruefung(equity, last_equity, z["hoechststand"], cfg)
    if not ok:
        z["pausiert"] = z["pausiert"] or pause
        speichere_zustand(z)
        log("SCHUTZ: " + grund)
        return
    monat = f"{datetime.now():%Y-%m}"
    if z["letzter_rebalance_monat"] == monat and not erzwingen:
        speichere_zustand(z)
        print(f"Fuer {monat} wurde schon entschieden. (Mit --erzwingen trotzdem ausfuehren.)")
        return

    preise = hole_aktuelle_preise(cfg)
    ziele = dict(zielgewichte(preise, cfg["trend_tage"], cfg["max_investiert_prozent"],
                              cfg["max_position_prozent"]).iloc[-1])
    positionen = {p.symbol: float(p.market_value) for p in client.get_all_positions()}
    basis = min(equity, cfg["einsatz_limit_usd"]) if cfg["einsatz_limit_usd"] > 0 else equity
    orders = plane_orders(basis, positionen, ziele, cfg)

    print(f"\nKontowert {equity:,.2f} USD, Einsatz-Basis {basis:,.2f} USD - geplante Orders:")
    for o in orders:
        print(f"  {o['aktion']:<10} {o['symbol']:<6} {o['betrag']:>10,.2f} USD")
    if not orders:
        print("  (keine - Depot entspricht schon dem Ziel)")
    if not senden:
        speichere_zustand(z)
        print("\nTESTLAUF - nichts gesendet. Zum Senden an das Paper-Konto: run --senden")
        return
    if not client.get_clock().is_open:
        sys.exit("Boerse ist geschlossen - bitte waehrend der US-Handelszeiten starten.")

    fehler = False
    for o in orders:
        try:
            sende(client, o)
            log(f"GESENDET {o['aktion']} {o['symbol']} {o['betrag']:.2f} USD (Paper)")
        except Exception as e:
            fehler = True
            log(f"FEHLER bei {o['symbol']}: {e}")
    if not fehler:
        z["letzter_rebalance_monat"] = monat
    speichere_zustand(z)


def cmd_fortsetzen():
    z = lade_zustand()
    k = verbinde().get_account()
    z["pausiert"] = False
    z["hoechststand"] = float(k.equity)
    speichere_zustand(z)
    log("Pause aufgehoben, Hoechststand auf aktuellen Kontowert gesetzt.")


if __name__ == "__main__":
    args = sys.argv[1:]
    befehl = args[0] if args else ""
    einst = lade_einstellungen()
    if befehl == "backtest":
        cmd_backtest(einst)
    elif befehl == "signale":
        cmd_signale(einst)
    elif befehl == "status":
        cmd_status()
    elif befehl == "run":
        cmd_run(einst, "--senden" in args, "--erzwingen" in args)
    elif befehl == "fortsetzen":
        cmd_fortsetzen()
    else:
        print(__doc__)
