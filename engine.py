"""
Live-Engine: laeuft im Hintergrund und fuehrt ALLE Strategien gleichzeitig aus.

Zwei Module, getrennt gespeichert:
  TESTING   virtuelles Geld. Jede Strategie hat ein eigenes Konto mit dem GLEICHEN Startkapital.
  INVESTING echtes Geld. Monatliche Einzahlungen werden auf freigegebene Strategien verteilt.
            Die Engine fuehrt nichts selbst aus: Sie zeigt dir die Auftraege, du fuehrst sie in
            Phantom aus und bestaetigst sie.

Kurse: Hyperliquid (oeffentlich). Entscheidungen fallen einmal pro Tag nach Tagesschluss (UTC).
"""

import json
import os
import threading
import time
import traceback
from datetime import datetime, timezone

import strategien as S

TICK = 15                    # Sekunden zwischen Live-Kursabfragen
SAMPLE_SEK = 300             # Abstand der Punkte im Kapitalverlauf
MAX_VERLAUF, MAX_TRADES = 4000, 300
MIN_AUFTRAG_USD = 10.0

NAMEN = {"bh": "Buy & Hold (Vergleich)", **{s["id"]: s["name"] for s in S.STRATEGIEN}, "fund": "Funding Arbitrage"}
SIDS_TESTING = ["bh"] + [s["id"] for s in S.STRATEGIEN] + ["fund"]
SIDS_INVESTING = [x for x in SIDS_TESTING if x != "bh"]


def heute_utc():
    return datetime.now(timezone.utc).strftime("%Y-%m-%d")


def neues_konto(cash):
    return {"cash": float(cash), "pos": {}, "fund": {}, "gebuehren": 0.0, "trades": 0, "eingezahlt": float(cash)}


def konto_wert(k, preise):
    return k["cash"] + sum(u * preise.get(c, 0.0) for c, u in k["pos"].items())


# ------------------------------------------------------------------ Handel im Konto (virtuell)
def kauf(k, coin, wert, preis, kost_pct, ts, sid, log):
    wert = min(wert, k["cash"])
    if wert < 1 or preis <= 0:
        return
    fee = wert * kost_pct / 100
    k["cash"] -= wert
    k["pos"][coin] = k["pos"].get(coin, 0.0) + (wert - fee) / preis
    k["gebuehren"] += fee
    k["trades"] += 1
    log.append({"t": ts, "konto": sid, "aktion": "KAUF", "coin": coin, "usd": round(wert, 2), "preis": preis})


def verkauf(k, coin, preis, kost_pct, ts, sid, log):
    u = k["pos"].pop(coin, 0.0)
    if u <= 0:
        return
    brutto = u * preis
    fee = brutto * kost_pct / 100
    k["cash"] += brutto - fee
    k["gebuehren"] += fee
    k["trades"] += 1
    log.append({"t": ts, "konto": sid, "aktion": "VERKAUF", "coin": coin, "usd": round(brutto, 2), "preis": preis})


def funding_kosten_seite():
    m = S.KOSTENMODELLE["hl_spot_taker"]
    return (m["fee"] + m["slip"] + S.PERP_TAKER + S.PERP_SLIP) / 100


def funding_gutschrift(k, summen):
    for coin, notional in k["fund"].items():
        k["cash"] += notional * summen.get(coin, 0.0)


def tagesschritt_konto(sid, k, welt, preise, kost_pct, coins, ts, log):
    """Bringt ein Konto auf den Stand der heutigen Signale."""
    if sid == "fund":
        f = 1 / (1 + 1 / S.FUNDING["hebel"])
        slot = k["cash"] / max(len(coins), 1)
        for coin in coins:
            sig = welt["fund_signal"].get(coin)
            if sig is None:
                continue
            drin = coin in k["fund"]
            if sig > 0 and not drin:
                notional = slot * f
                k["cash"] -= notional * funding_kosten_seite()
                k["gebuehren"] += notional * funding_kosten_seite()
                k["fund"][coin] = notional
                k["trades"] += 1
                log.append({"t": ts, "konto": sid, "aktion": "HEDGE AUF", "coin": coin, "usd": round(notional, 2), "preis": preise.get(coin, 0)})
            elif sig <= 0 and drin:
                notional = k["fund"].pop(coin)
                k["cash"] -= notional * funding_kosten_seite()
                k["gebuehren"] += notional * funding_kosten_seite()
                k["trades"] += 1
                log.append({"t": ts, "konto": sid, "aktion": "HEDGE ZU", "coin": coin, "usd": round(notional, 2), "preis": preise.get(coin, 0)})
        return
    slot = konto_wert(k, preise) / max(len(coins), 1)
    for coin in coins:
        preis = preise.get(coin)
        sig = 1.0 if sid == "bh" else welt["signale"].get((sid, coin))
        if not preis or sig is None:
            continue
        drin = k["pos"].get(coin, 0.0) > 0
        if sig > 0 and not drin:
            kauf(k, coin, slot, preis, kost_pct, ts, sid, log)
        elif sig <= 0 and drin:
            verkauf(k, coin, preis, kost_pct, ts, sid, log)


# ------------------------------------------------------------------ Aufteilung des Geldes
def verteile(scores, summe, cap):
    """Verteilt `summe` im Verhaeltnis der Scores, jede Strategie hoechstens `cap`. Rueckgabe: (Gewichte, Rest)."""
    w = {k: 0.0 for k in scores}
    offen = {k for k, v in scores.items() if v > 0}
    rest = summe
    while offen and rest > 1e-9:
        tot = sum(scores[k] for k in offen)
        zug = {k: rest * scores[k] / tot for k in offen}
        ueber = [k for k in offen if zug[k] > cap + 1e-12]
        if not ueber:
            for k in offen:
                w[k] = zug[k]
            rest = 0.0
            break
        for k in ueber:
            w[k] = cap
            rest -= cap
            offen.discard(k)
    return w, max(rest, 0.0)


def berechne_gewichte(labor, live, cfg):
    """
    Freigabe-Regeln (alle muessen stimmen):
      1. Backtest (Strategie-Labor): in beiden Zeithaelften im Plus, Rendite p. a. > 0, bei Richtungsstrategien >= 15 Trades.
      2. Live-Test: Hat er mindestens `invest_min_live_tage` Tage gelaufen, darf er nicht im Minus stehen.
    Gewicht ~ Stabilitaets-Score (schwaecherer Sharpe der beiden Haelften), jede Strategie hoechstens `max pro Strategie`.
    Funding Arbitrage bekommt wegen nicht modellierter Risiken einen eigenen, kleineren Deckel.
    Rueckgabe: (Details je Strategie, Cash-Anteil).
    """
    cap = cfg["invest_max_pro_strategie_prozent"] / 100
    fcap = cfg["invest_funding_max_prozent"] / 100
    min_tage = cfg["invest_min_live_tage"]
    zeilen = {z["id"]: z for z in (labor or {}).get("zeilen", [])}
    details = []
    for sid in SIDS_INVESTING:
        d = {"id": sid, "name": NAMEN[sid], "ok": False, "gruende": [], "score": 0.0, "gewicht": 0.0}
        z = zeilen.get(sid)
        if not z:
            d["gruende"].append("Kein Labor-Ergebnis (zuerst im Testing-Modul den Vergleich berechnen).")
            details.append(d)
            continue
        d.update(cagr=z["cagr"], stabil=z["stabil"], trades=z["trades"])
        if z["cagr"] <= 0:
            d["gruende"].append(f"Backtest: {z['cagr']:.1f} % p. a. (nicht im Plus)")
        if not z["stabil"]:
            d["gruende"].append("Backtest: nicht in beiden Zeithälften im Plus")
        if sid != "fund" and z["trades"] < S.MIN_TRADES:
            d["gruende"].append(f"Backtest: nur {z['trades']} Trades (unter {S.MIN_TRADES})")
        lv = (live or {}).get(sid)
        if lv:
            d.update(live_tage=lv["tage"], live_pnl=lv["pnl"])
            if lv["tage"] >= min_tage and lv["pnl"] < 0:
                d["gruende"].append(f"Live-Test: {lv['pnl']:.1f} % nach {lv['tage']:.0f} Tagen (im Minus)")
        d["ok"] = not d["gruende"]
        d["score"] = max(z.get("score") or 0.0, 0.0) if sid != "fund" else 0.0
        details.append(d)
    fund_ok = any(d["id"] == "fund" and d["ok"] for d in details)
    fshare = fcap if fund_ok else 0.0
    scores = {d["id"]: d["score"] for d in details if d["ok"] and d["id"] != "fund"}
    w, rest = verteile(scores, 1.0 - fshare, cap)
    if fund_ok:
        w["fund"] = fshare
    for d in details:
        d["gewicht"] = w.get(d["id"], 0.0) if d["ok"] else 0.0
    return details, max(1.0 - sum(w.values()), 0.0)


# ------------------------------------------------------------------ Engine
class Engine:
    def __init__(self, ordner, lade_cfg, log=print):
        self.ordner, self.lade_cfg, self.log = ordner, lade_cfg, log
        self.f_test, self.f_inv = ordner / "testing_zustand.json", ordner / "investing_zustand.json"
        self.f_fund = ordner / "funding_cache.json"
        self.lock = threading.RLock()
        self.testing, self.investing = self._lade(self.f_test), self._lade(self.f_inv)
        self.preise, self.preise_ts, self.preis_fehler = {}, 0.0, None
        self.welt, self.welt_coins, self.status_text, self.fehler = None, [], "", None
        self.sperre_bis, self.stop = 0.0, threading.Event()
        self.letzte_probe = {"testing": 0.0, "investing": 0.0}

    # ---- Speicher
    @staticmethod
    def _lade(pfad):
        try:
            return json.loads(pfad.read_text(encoding="utf-8"))
        except Exception:
            return None

    def _speichern(self, name):
        pfad, z = (self.f_test, self.testing) if name == "testing" else (self.f_inv, self.investing)
        if z is None:
            return
        tmp = pfad.with_suffix(".tmp")
        tmp.write_text(json.dumps(z), encoding="utf-8")
        os.replace(tmp, pfad)

    # ---- Thread
    def start(self):
        threading.Thread(target=self._schleife, daemon=True).start()

    def _schleife(self):
        while not self.stop.is_set():
            try:
                self.tick()
            except Exception:
                self.fehler = traceback.format_exc().splitlines()[-1]
                self.log(f"ENGINE-FEHLER: {self.fehler}")
            self.stop.wait(TICK)

    def _module(self):
        res = []
        if self.testing and self.testing.get("laeuft"):
            res.append("testing")
        if self.investing and self.investing.get("konten"):
            res.append("investing")
        return res

    def tick(self):
        try:
            neu = S.hl_mids()
            with self.lock:
                self.preise.update(neu)
                self.preise_ts, self.preis_fehler = time.time(), None
        except Exception as e:
            self.preis_fehler = f"Live-Kurse nicht abrufbar: {e}"
        module = self._module()
        if not module or not self.preise:
            return
        jetzt = datetime.now(timezone.utc)
        faellig = [n for n in module if (self.testing if n == "testing" else self.investing).get("letzter_tag") != heute_utc()]
        if faellig and (jetzt.hour > 0 or jetzt.minute >= 1) and time.time() >= self.sperre_bis:
            self._tagesschritt(faellig)
        with self.lock:
            for n in module:
                self._probe(n)

    def _probe(self, name):
        z = self.testing if name == "testing" else self.investing
        if time.time() - self.letzte_probe[name] < SAMPLE_SEK or not z.get("letzter_tag"):
            return
        self.letzte_probe[name] = time.time()
        z.setdefault("verlauf", []).append([int(time.time()), {sid: round(konto_wert(k, self.preise), 2) for sid, k in z["konten"].items()}])
        if len(z["verlauf"]) > MAX_VERLAUF:
            z["verlauf"] = z["verlauf"][::2]
        z["preise"] = dict(self.preise)
        self._speichern(name)

    # ---- Tagesschritt
    def baue_welt(self, coins):
        welt = {"tag": heute_utc(), "signale": {}, "fund_signal": {}, "fund_stunden": {}, "fehler": []}
        for coin in coins:
            self.status_text = f"Lade Tageskerzen {coin} …"
            try:
                df = S.lade_hl_kerzen(coin, 400)
                if len(df) < 120:
                    welt["fehler"].append(f"{coin}: zu wenig Kerzen ({len(df)})")
                    continue
                for s in S.STRATEGIEN:
                    welt["signale"][(s["id"], coin)] = float(s["fn"](df)[-1])
            except Exception as e:
                welt["fehler"].append(f"{coin}: {e}")
        try:
            fd = S.lade_funding(coins, 120, self.f_fund, lambda t: setattr(self, "status_text", t))
            for coin in fd.columns:
                welt["fund_signal"][coin] = float(S.funding_signal(fd[coin])[-1])
            cache = json.loads(self.f_fund.read_text(encoding="utf-8"))
            welt["fund_stunden"] = {c: cache.get(c, []) for c in coins}
        except Exception as e:
            welt["fehler"].append(f"Funding: {e}")
        self.status_text = ""
        if not welt["signale"]:
            raise RuntimeError("Keine Signale berechenbar: " + "; ".join(welt["fehler"]))
        return welt

    def _tagesschritt(self, faellig):
        coins = sorted({c for n in faellig for c in (self.testing if n == "testing" else self.investing)["coins"]})
        welt = self.welt
        if not (welt and welt["tag"] == heute_utc() and set(coins) <= set(self.welt_coins)):
            try:
                welt = self.baue_welt(coins)
            except Exception as e:
                self.fehler, self.sperre_bis = str(e), time.time() + 300
                self.log(f"TAGESSCHRITT verschoben (5 Min): {e}")
                return
            self.welt, self.welt_coins, self.fehler = welt, coins, None
            for f in welt["fehler"]:
                self.log("HINWEIS: " + f)
        with self.lock:
            for n in faellig:
                z = self.testing if n == "testing" else self.investing
                self._schritt(n, z, welt)
                self._speichern(n)

    def _schritt(self, name, z, welt):
        cfg = self.lade_cfg()
        kost = S.kosten_prozent(z.get("kostenmodell") or cfg["labor_kosten"])
        ts = int(time.time())
        log = []
        # 1. Funding der bisher gehaltenen Hedges gutschreiben
        fts = z.setdefault("funding_ts", {})
        summen = {}
        for coin, eintraege in welt["fund_stunden"].items():
            if coin in fts:
                summen[coin] = sum(r for t, r in eintraege if t > fts[coin])
            if eintraege:
                fts[coin] = max(fts.get(coin, 0), eintraege[-1][0])
        for k in z["konten"].values():
            funding_gutschrift(k, summen)
        # 2. Handeln
        for sid, k in z["konten"].items():
            tagesschritt_konto(sid, k, welt, self.preise, kost, z["coins"], ts, log)
        z["letzter_tag"] = heute_utc()
        z["preise"] = dict(self.preise)
        z.setdefault("trades", []).extend(log)
        z["trades"] = z["trades"][-MAX_TRADES:]
        if log:
            self.log(f"{name.upper()}: {len(log)} Handel(e) im Tagesschritt")

    # ---- Testing
    def testing_start(self, kapital, cfg):
        with self.lock:
            if self.testing and self.testing.get("konten"):
                self.testing["laeuft"] = True
            else:
                self._neu_testing(kapital, cfg)
            self._speichern("testing")

    def testing_stop(self):
        with self.lock:
            if self.testing:
                self.testing["laeuft"] = False
                self._speichern("testing")

    def testing_reset(self, kapital, cfg):
        with self.lock:
            self._neu_testing(kapital, cfg)
            self._speichern("testing")

    def _neu_testing(self, kapital, cfg):
        if kapital <= 0:
            raise ValueError("Startkapital muss größer als 0 sein.")
        self.testing = {"laeuft": True, "gestartet": int(time.time()), "start_kapital": float(kapital),
                        "coins": [S.coin_aus_symbol(s) for s in cfg["labor_universum"]], "kostenmodell": cfg["labor_kosten"],
                        "konten": {sid: neues_konto(kapital) for sid in SIDS_TESTING}, "verlauf": [], "trades": [],
                        "letzter_tag": "", "funding_ts": {}}
        self.letzte_probe["testing"] = 0.0

    def status_testing(self):
        with self.lock:
            z = self.testing
            out = {"vorhanden": bool(z and z.get("konten")), "laeuft": bool(z and z.get("laeuft")), "text": self.status_text,
                   "fehler": self.preis_fehler or self.fehler,
                   "preise": {c: self.preise.get(c) for c in (z["coins"] if z else ["BTC", "ETH", "SOL"])},
                   "preise_alter": int(time.time() - self.preise_ts) if self.preise_ts else None}
            if not out["vorhanden"]:
                return out
            preise = {**z.get("preise", {}), **self.preise}
            signal_heute = {}
            if self.welt:
                for (sid, coin), v in self.welt["signale"].items():
                    if v > 0:
                        signal_heute.setdefault(sid, []).append(coin)
                for coin, v in self.welt["fund_signal"].items():
                    if v > 0:
                        signal_heute.setdefault("fund", []).append(coin)
                signal_heute["bh"] = list(z["coins"])
            zeilen = []
            for sid in SIDS_TESTING:
                k = z["konten"][sid]
                w = konto_wert(k, preise)
                pos = [f"{c} {u:.4g}" for c, u in k["pos"].items()] + [f"{c} Hedge {n:,.0f} $" for c, n in k["fund"].items()]
                zeilen.append({"id": sid, "name": NAMEN[sid], "wert": w, "pnl": (w / z["start_kapital"] - 1) * 100,
                               "pos": ", ".join(pos) or "Cash", "trades": k["trades"], "gebuehren": k["gebuehren"],
                               "signal": ", ".join(signal_heute.get(sid, [])) or "–"})
            v = z.get("verlauf", [])
            schritt = max(1, len(v) // 300)
            v = v[::schritt]
            out.update(gestartet=z["gestartet"], start_kapital=z["start_kapital"], letzter_tag=z["letzter_tag"],
                       zeilen=zeilen, tage=(time.time() - z["gestartet"]) / 86400, coins=z["coins"],
                       kostenmodell=S.KOSTENMODELLE[z["kostenmodell"]]["name"],
                       x=[p[0] for p in v], kurven={NAMEN[sid]: [p[1].get(sid) for p in v] for sid in SIDS_TESTING},
                       trades=[{**t, "konto": NAMEN.get(t["konto"], t["konto"])} for t in z.get("trades", [])[-25:][::-1]])
            return out

    def live_urteil(self):
        """Live-Ergebnis je Strategie fuer die Freigabe-Regeln."""
        z = self.testing
        if not (z and z.get("konten") and z.get("letzter_tag")):
            return {}
        preise = {**z.get("preise", {}), **self.preise}
        tage = (time.time() - z["gestartet"]) / 86400
        return {sid: {"tage": tage, "pnl": (konto_wert(k, preise) / z["start_kapital"] - 1) * 100} for sid, k in z["konten"].items()}

    # ---- Investing
    def _inv_init(self, cfg):
        if not self.investing:
            self.investing = {"konten": {}, "reserve": 0.0, "einzahlungen": [], "ist": {}, "ist_fund": {}, "verlauf": [],
                              "trades": [], "letzter_tag": "", "funding_ts": {}, "gestartet": int(time.time()),
                              "coins": [S.coin_aus_symbol(s) for s in cfg["labor_universum"]], "kostenmodell": cfg["labor_kosten"]}

    def einzahlen(self, betrag, cfg, labor):
        if betrag <= 0:
            raise ValueError("Betrag muss größer als 0 sein.")
        with self.lock:
            self._inv_init(cfg)
            z = self.investing
            details, cash_anteil = berechne_gewichte(labor, self.live_urteil(), cfg)
            gesamt = betrag + z["reserve"]
            z["reserve"] = gesamt * cash_anteil
            verteilt = {}
            for d in details:
                if d["gewicht"] > 0:
                    k = z["konten"].setdefault(d["id"], neues_konto(0.0))
                    teil = gesamt * d["gewicht"]
                    k["cash"] += teil
                    k["eingezahlt"] += teil
                    verteilt[d["id"]] = round(teil, 2)
            z["einzahlungen"].append({"t": int(time.time()), "betrag": betrag, "verteilt": verteilt,
                                      "cash": round(z["reserve"], 2)})
            z["letzter_tag"] = ""            # naechster Tick legt das Geld gemaess den heutigen Signalen an
            self._speichern("investing")
            return verteilt, z["reserve"]

    def ist_bestaetigen(self, coin=None):
        with self.lock:
            z = self.investing
            if not z:
                return
            ziel, zielf = self._ziele()
            for c, u in ziel.items():
                if coin in (None, c):
                    z["ist"][c] = u
            for c, n in zielf.items():
                if coin in (None, "fund:" + c):
                    z["ist_fund"][c] = n
            for c in list(z["ist"]):
                if c not in ziel and coin in (None, c):
                    z["ist"].pop(c)
            for c in list(z["ist_fund"]):
                if c not in zielf and coin in (None, "fund:" + c):
                    z["ist_fund"].pop(c)
            self._speichern("investing")

    def _ziele(self):
        ziel, zielf = {}, {}
        for k in self.investing["konten"].values():
            for c, u in k["pos"].items():
                ziel[c] = ziel.get(c, 0.0) + u
            for c, n in k["fund"].items():
                zielf[c] = zielf.get(c, 0.0) + n
        return ziel, zielf

    def status_investing(self, cfg, labor):
        with self.lock:
            live = self.live_urteil()
            details, cash_anteil = berechne_gewichte(labor, live, cfg)
            z = self.investing
            out = {"plan": details, "cash_anteil": cash_anteil * 100, "text": self.status_text, "fehler": self.preis_fehler or self.fehler,
                   "labor_vorhanden": bool(labor), "vorhanden": bool(z and z.get("konten")),
                   "einzahlungen": (z or {}).get("einzahlungen", [])[::-1], "reserve": (z or {}).get("reserve", 0.0)}
            if not out["vorhanden"]:
                return out
            preise = {**z.get("preise", {}), **self.preise}
            kost = S.kosten_prozent(z["kostenmodell"])
            konten = []
            for sid in SIDS_INVESTING:
                k = z["konten"].get(sid)
                if k:
                    w = konto_wert(k, preise)
                    konten.append({"name": NAMEN[sid], "eingezahlt": k["eingezahlt"], "wert": w,
                                   "pnl": (w / k["eingezahlt"] - 1) * 100 if k["eingezahlt"] else 0.0, "gebuehren": k["gebuehren"],
                                   "pos": ", ".join([f"{c} {u:.4g}" for c, u in k["pos"].items()]
                                                    + [f"{c} Hedge {n:,.0f} $" for c, n in k["fund"].items()]) or "Cash"})
            gesamt_ein = sum(k["eingezahlt"] for k in z["konten"].values()) + z["reserve"]
            gesamt_w = sum(konto_wert(k, preise) for k in z["konten"].values()) + z["reserve"]
            ziel, zielf = self._ziele()
            auftraege = []
            for c in sorted(set(ziel) | set(z["ist"])):
                diff, p = ziel.get(c, 0.0) - z["ist"].get(c, 0.0), preise.get(c, 0.0)
                if abs(diff * p) >= MIN_AUFTRAG_USD:
                    auftraege.append({"id": c, "text": f"{'KAUFEN' if diff > 0 else 'VERKAUFEN'} {abs(diff):.5g} {c} (ca. {abs(diff * p):,.0f} $)",
                                      "usd": abs(diff * p), "gebuehr": abs(diff * p) * kost / 100,
                                      "gebuehr_phantom": abs(diff * p) * S.KOSTENMODELLE["phantom_swap"]["fee"] / 100})
            for c in sorted(set(zielf) | set(z["ist_fund"])):
                diff = zielf.get(c, 0.0) - z["ist_fund"].get(c, 0.0)
                if abs(diff) >= MIN_AUFTRAG_USD:
                    auftraege.append({"id": "fund:" + c, "text": f"FUNDING-HEDGE {c}: {'AUFBAUEN' if diff > 0 else 'ABBAUEN'} um {abs(diff):,.0f} $ (Spot {'kaufen' if diff > 0 else 'verkaufen'} und gleich großen Perp-Short {'eröffnen' if diff > 0 else 'schließen'})",
                                      "usd": abs(diff), "gebuehr": abs(diff) * funding_kosten_seite(), "gebuehr_phantom": None})
            letzte = z["einzahlungen"][-1]["t"] if z["einzahlungen"] else None
            out.update(konten=konten, eingezahlt=gesamt_ein, wert=gesamt_w, auftraege=auftraege, letzte_einzahlung=letzte,
                       kostenmodell=S.KOSTENMODELLE[z["kostenmodell"]]["name"],
                       ziel={c: {"einheiten": u, "usd": u * preise.get(c, 0.0)} for c, u in ziel.items()},
                       ist={c: {"einheiten": u} for c, u in z["ist"].items()}, letzter_tag=z["letzter_tag"])
            return out
