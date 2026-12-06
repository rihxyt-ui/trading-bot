"""
Lokales Dashboard fuer den Trend-Bot.
Start:  python dashboard.py   (oeffnet automatisch den Browser)
Laeuft nur auf deinem Computer (127.0.0.1), nichts davon ist aus dem Internet erreichbar.
"""

import contextlib
import hashlib
import hmac
import io
import json
import os
import re
import secrets
import subprocess
import sys
import threading
import time
import urllib.parse
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import bot
import engine
import strategien

PORT = 8765
TOKEN = secrets.token_urlsafe(16)          # schuetzt Aenderungen vor fremden Webseiten
SERVER = os.environ.get("BOT_SERVER") == "1"   # Server-Modus: kein Fenster, Passwort-Login, Dauerbetrieb
ZUGANG_DATEI = bot.ORDNER / "zugang.json"
SITZUNG_TAGE = 30
LOGIN_FEHLER = {}                           # IP -> (Anzahl, gesperrt_bis)
SPERRE = threading.Lock()
ZAHLEN = {  # Einstellung: (Typ, Minimum, Maximum)
    "trend_tage": (int, 20, 400), "max_investiert_prozent": (float, 10, 100),
    "gebuehr_prozent": (float, 0, 2), "tagesverlust_stopp_prozent": (float, 0.5, 20),
    "max_drawdown_stopp_prozent": (float, 2, 50), "min_order_usd": (float, 1, 1000),
    "toleranz_prozent": (float, 0, 10), "max_position_prozent": (float, 5, 100),
    "einsatz_limit_usd": (float, 0, 10_000_000), "kapital_usd": (float, 0, 1_000_000_000),
    "labor_funding_tage": (int, 60, 1500), "invest_monatlich_usd": (float, 0, 100_000_000),
    "invest_max_pro_strategie_prozent": (float, 10, 100), "invest_funding_max_prozent": (float, 0, 100),
    "invest_min_live_tage": (int, 0, 365), "hebel": (float, 1, 50), "invest_hebel": (float, 1, 50),
    "tagesziel_usd": (float, 0, 10_000_000)}


# ------------------------------------------------------------------ Daten
def daten_einstellungen():
    c = bot.lade_einstellungen()
    c["universum"] = ", ".join(c["universum"])
    c["labor_universum"] = ", ".join(c["labor_universum"])
    return c


def speichere_einstellungen(neu):
    """Aendert nur die uebergebenen Werte, alles andere bleibt."""
    cfg = bot.lade_einstellungen()
    if "universum" in neu:
        syms = [s.strip().upper() for s in str(neu["universum"]).replace(";", ",").split(",") if s.strip()]
        if not 2 <= len(syms) <= 12 or not all(re.fullmatch(r"[A-Z0-9.\-]{1,10}", s) for s in syms):
            raise ValueError("Werte: 2 bis 12 Symbole, durch Komma getrennt (z. B. SPY, GLD oder BTC-USD, ETH-USD).")
        cfg["universum"] = syms
    for k, (typ, lo, hi) in ZAHLEN.items():
        if k not in neu:
            continue
        try:
            v = typ(str(neu[k]).replace(",", "."))
        except ValueError:
            raise ValueError(f"{k}: bitte eine Zahl eingeben.")
        if not lo <= v <= hi:
            raise ValueError(f"{k}: erlaubt sind {lo} bis {hi}.")
        cfg[k] = v
    if "backtest_start" in neu:
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", str(neu["backtest_start"])):
            raise ValueError("Backtest-Start: Format JJJJ-MM-TT, z. B. 2005-01-01.")
        cfg["backtest_start"] = str(neu["backtest_start"])
    if "invest_hebel_ohne_freigabe" in neu:
        cfg["invest_hebel_ohne_freigabe"] = neu["invest_hebel_ohne_freigabe"] is True or str(neu["invest_hebel_ohne_freigabe"]).lower() == "true"
    if "hintergrund" in neu:
        cfg["hintergrund"] = neu["hintergrund"] is True or str(neu["hintergrund"]).lower() == "true"
    if "handelsplatz" in neu:
        if neu["handelsplatz"] not in ("alpaca", "phantom"):
            raise ValueError("Handelsplatz: alpaca oder phantom.")
        cfg["handelsplatz"] = neu["handelsplatz"]
    if "labor_universum" in neu:
        syms = [s.strip().upper() for s in str(neu["labor_universum"]).replace(";", ",").split(",") if s.strip()]
        if not 1 <= len(syms) <= 8 or not all(re.fullmatch(r"[A-Z0-9.\-]{1,12}", s) for s in syms):
            raise ValueError("Labor-Werte: 1 bis 8 Symbole, durch Komma getrennt (z. B. BTC-USD, ETH-USD).")
        cfg["labor_universum"] = syms
    if "labor_start" in neu:
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", str(neu["labor_start"])):
            raise ValueError("Labor-Start: Format JJJJ-MM-TT.")
        cfg["labor_start"] = str(neu["labor_start"])
    if "labor_kosten" in neu:
        if neu["labor_kosten"] not in strategien.KOSTENMODELLE:
            raise ValueError("Unbekanntes Gebührenmodell.")
        cfg["labor_kosten"] = neu["labor_kosten"]
    if "hl_adresse" in neu:
        a = str(neu["hl_adresse"]).strip()
        if a and not re.fullmatch(r"0x[0-9a-fA-F]{40}", a):
            raise ValueError("Die Adresse muss mit 0x beginnen und 42 Zeichen lang sein.")
        cfg["hl_adresse"] = a
    bot.CFG_DATEI.write_text(json.dumps(cfg, indent=2, ensure_ascii=False), encoding="utf-8")


def speichere_schluessel(key, secret):
    if not (re.fullmatch(r"[A-Za-z0-9_\-]{10,}", key) and re.fullmatch(r"[A-Za-z0-9_\-]{10,}", secret)):
        raise ValueError("Die Schluessel sehen ungueltig aus (nur Buchstaben/Ziffern, mind. 10 Zeichen).")
    datei = bot.ORDNER / ".env"
    datei.write_text(f"ALPACA_KEY={key}\nALPACA_SECRET={secret}\n", encoding="utf-8")
    try:
        os.chmod(datei, 0o600)
    except OSError:
        pass
    os.environ["ALPACA_KEY"], os.environ["ALPACA_SECRET"] = key, secret


def daten_status():
    if bot.lade_einstellungen()["handelsplatz"] == "phantom":
        return {"verbunden": False, "hinweis": "Phantom-Modus: Dein Guthaben liegt in der Phantom App. "
                "Hier siehst du Signale und Zielbeträge, Swaps führst du dort selbst aus."}
    try:
        client = bot.verbinde()
        k = client.get_account()
        positionen = client.get_all_positions()
        offen = bool(client.get_clock().is_open)
    except SystemExit as e:
        return {"verbunden": False, "hinweis": str(e)}
    except Exception as e:
        return {"verbunden": False, "hinweis": f"Verbindung fehlgeschlagen: {e}"}
    z = bot.lade_zustand()
    eq, le = float(k.equity), float(k.last_equity)
    hoch = max(z["hoechststand"], eq)
    return {"verbunden": True, "equity": eq, "cash": float(k.cash), "offen": offen,
            "tag": (eq / le - 1) * 100 if le else 0.0, "rueckgang": (eq / hoch - 1) * 100,
            "hoechststand": hoch, "pausiert": z["pausiert"], "rebalance": z["letzter_rebalance_monat"],
            "positionen": [{"symbol": p.symbol, "wert": float(p.market_value),
                            "gv": float(p.unrealized_plpc) * 100} for p in positionen]}


def daten_signale():
    cfg = bot.lade_einstellungen()
    try:
        preise = bot.hole_aktuelle_preise(cfg)
    except SystemExit as e:
        return {"fehler": str(e)}
    except Exception as e:
        return {"fehler": f"Kursdaten nicht ladbar: {e}"}
    t = cfg["trend_tage"]
    sma = preise.rolling(t).mean().iloc[-1]
    w = bot.zielgewichte(preise, t, cfg["max_investiert_prozent"], cfg["max_position_prozent"]).iloc[-1]
    return {"stand": str(preise.index[-1].date()), "tage": t, "basis": cfg["einsatz_limit_usd"], "cash": float((1 - w.sum()) * 100),
            "zeilen": [{"symbol": s, "kurs": float(preise[s].iloc[-1]), "sma": float(sma[s]),
                        "halten": bool(w[s] > 0), "ziel": float(w[s] * 100),
                        "usd": float(w[s] * cfg["einsatz_limit_usd"])} for s in preise.columns]}


def daten_backtest():
    cfg = bot.lade_einstellungen()
    try:
        preise = bot.lade_preise(cfg["universum"], cfg["backtest_start"])
    except Exception as e:
        return {"fehler": f"Kursdaten nicht ladbar: {e}"}
    t0 = cfg["trend_tage"]
    tmax = max(150, t0, 250)
    if len(preise) <= tmax + 250:
        return {"fehler": "Zu wenig Kursdaten. Backtest-Start frueher waehlen."}
    start = preise.index[tmax]
    serien = {f"Trend {t} Tage": bot.backtest(preise, t, cfg["gebuehr_prozent"], cfg["max_investiert_prozent"],
                                           cfg["max_position_prozent"])
              for t in sorted({150, t0, 250})}
    serien["Alle ETFs halten"] = preise.pct_change().fillna(0.0).mean(axis=1)
    serien = {n: r.loc[start:] for n, r in serien.items()}
    zeilen, kurven = [], {}
    for n, r in serien.items():
        c, v, d = bot.kennzahlen(r)
        zeilen.append({"name": n, "cagr": c * 100, "vola": v * 100, "dd": d * 100})
        kurven[n] = [round(float(x), 1) for x in ((1 + r).cumprod() * 10000).iloc[::5]]
    x = [str(d.date()) for d in next(iter(serien.values())).index[::5]]
    return {"zeilen": zeilen, "kurven": kurven, "x": x}


def daten_kapital():
    """Dein Kapital: Alpaca-Paper-Konto, sonst Hyperliquid-Konto (nur lesen), sonst dein eingetragener Betrag."""
    cfg = bot.lade_einstellungen()
    hinweis = ""
    if cfg["handelsplatz"] == "alpaca":
        s = daten_status()
        if s.get("verbunden"):
            return {"wert": s["equity"], "quelle": "Alpaca Paper-Konto (Testgeld)"}
    if cfg["hl_adresse"]:
        try:
            w = strategien.hl_kontowert(cfg["hl_adresse"])
            return {"wert": w["gesamt"], "quelle": f"Hyperliquid-Konto (nur lesen): Perps {w['perps']:,.2f} + Spot-USDC {w['spot_usdc']:,.2f}"}
        except Exception as e:
            hinweis = f"Hyperliquid-Konto nicht lesbar ({e})."
    if cfg["kapital_usd"] > 0:
        return {"wert": cfg["kapital_usd"], "quelle": "von dir eingetragen", "hinweis": hinweis}
    return {"wert": None, "quelle": "nicht gesetzt",
            "hinweis": hinweis or "Trage unter Einstellungen dein Kapital ein oder deine Hyperliquid-Adresse."}


LABOR = {"laeuft": False, "text": "", "fehler": None}
LABOR_DATEI = bot.ORDNER / "labor.json"
LABOR_SPERRE = threading.Lock()


def labor_arbeit():
    try:
        cfg = bot.lade_einstellungen()
        syms = cfg["labor_universum"]
        LABOR["text"] = "Lade Kurse …"
        strategien.lade_max_hebel()
        ohlcv = strategien.lade_ohlcv(syms, cfg["labor_start"])
        if not ohlcv:
            raise ValueError("Keine Kursdaten erhalten. Symbole und Internetverbindung prüfen.")
        hinweise = [f"Keine Daten für {s}." for s in syms if s not in ohlcv]
        funding = None
        try:
            coins = [strategien.coin_aus_symbol(s) for s in ohlcv]
            funding = strategien.lade_funding(coins, cfg["labor_funding_tage"], bot.ORDNER / "funding_cache.json",
                                              lambda t: LABOR.update(text=t))
            if funding is None or funding.empty:
                funding = None
        except Exception as e:
            hinweise.append(f"Funding-Daten nicht ladbar ({e}).")
        LABOR["text"] = "Rechne …"
        erg = strategien.rechne_vergleich(ohlcv, funding, daten_kapital().get("wert"), cfg["labor_kosten"], hinweise)
        LABOR_DATEI.write_text(json.dumps(erg, ensure_ascii=False), encoding="utf-8")
        LABOR["fehler"] = None
    except Exception as e:
        LABOR["fehler"] = str(e)
    finally:
        LABOR["laeuft"], LABOR["text"] = False, ""


def labor_start():
    with LABOR_SPERRE:
        if not LABOR["laeuft"]:
            LABOR.update(laeuft=True, fehler=None, text="Starte …")
            threading.Thread(target=labor_arbeit, daemon=True).start()
    return {"ok": True}


def daten_labor():
    erg = None
    if LABOR_DATEI.exists():
        try:
            erg = json.loads(LABOR_DATEI.read_text(encoding="utf-8"))
        except Exception:
            erg = None
    return {"laeuft": LABOR["laeuft"], "text": LABOR["text"], "fehler": LABOR["fehler"], "ergebnis": erg}


ENGINE = engine.Engine(bot.ORDNER, bot.lade_einstellungen, bot.log)


def labor_ergebnis():
    try:
        return json.loads(LABOR_DATEI.read_text(encoding="utf-8"))
    except Exception:
        return None


CHART_CACHE = {}


def daten_chart(query):
    """Kerzen fuer den Chart. Parameter: coin, iv (1m..1d), n (Anzahl). Kurz zwischengespeichert (3 s)."""
    coin = (query.get("coin") or ["BTC"])[0]
    iv = (query.get("iv") or ["15m"])[0]
    if not re.fullmatch(r"[A-Za-z0-9]{1,12}", coin) or iv not in strategien.INTERVALLE:
        raise ValueError("Ungültiger Coin oder Zeitraum.")
    try:
        n = max(50, min(1000, int((query.get("n") or ["300"])[0])))
    except ValueError:
        n = 300
    schluessel = (coin, iv, n)
    alt = CHART_CACHE.get(schluessel)
    if alt and time.time() - alt[0] < 3:
        kerzen = alt[1]
    else:
        kerzen = strategien.lade_kerzen_iv(coin, iv, n)
        CHART_CACHE[schluessel] = (time.time(), kerzen)
        if len(CHART_CACHE) > 60:
            CHART_CACHE.clear()
    return {"coin": coin, "iv": iv, "kerzen": kerzen, "marker": ENGINE.markierungen(coin),
            "preis": ENGINE.preise.get(coin)}


def daten_chart_coins():
    cfg = bot.lade_einstellungen()
    erst = [strategien.coin_aus_symbol(s) for s in cfg["labor_universum"]]
    alle = strategien.hl_coins()
    return {"coins": erst + sorted(c for c in alle if c not in erst), "intervalle": list(strategien.INTERVALLE)}


def daten_testing():
    return ENGINE.status_testing()


def daten_investing():
    return ENGINE.status_investing(bot.lade_einstellungen(), labor_ergebnis())


def zahl(wert):
    try:
        return float(str(wert).replace(",", ".").strip() or 0)
    except ValueError:
        raise ValueError("Bitte eine Zahl eingeben.")


def daten_log():
    if not bot.LOG_DATEI.exists():
        return {"text": "(noch keine Eintraege)"}
    return {"text": "\n".join(bot.LOG_DATEI.read_text(encoding="utf-8").splitlines()[-80:])}


def ausfuehren(funktion, *args):
    """Fuehrt einen Bot-Befehl aus und gibt dessen Text-Ausgabe zurueck."""
    with SPERRE:
        puffer = io.StringIO()
        with contextlib.redirect_stdout(puffer):
            try:
                funktion(*args)
            except SystemExit as e:
                if e.code not in (None, 0):
                    print(e.code)
            except Exception as e:
                print(f"FEHLER: {e}")
        return puffer.getvalue().strip() or "(fertig)"


def aktion(name):
    cfg = bot.lade_einstellungen()
    if name == "testlauf":
        return ausfuehren(bot.cmd_run, cfg, False, False)
    if name == "senden":
        return ausfuehren(bot.cmd_run, cfg, True, False)
    if name == "fortsetzen":
        return ausfuehren(bot.cmd_fortsetzen)
    raise ValueError("Unbekannte Aktion.")


# ------------------------------------------------------------------ Server
# ---------- Server-Modus: Passwort und Sitzungen ----------
def lade_zugang():
    try:
        return json.loads(ZUGANG_DATEI.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def speichere_zugang(z):
    tmp = ZUGANG_DATEI.with_suffix(".tmp")
    tmp.write_text(json.dumps(z), encoding="utf-8")
    try:
        os.chmod(tmp, 0o600)
    except OSError:
        pass
    os.replace(tmp, ZUGANG_DATEI)


def _hash(pw, salt):
    return hashlib.pbkdf2_hmac("sha256", pw.encode("utf-8"), salt, 300_000).hex()


def setze_passwort(pw):
    global TOKEN
    if len(pw) < 10:
        raise ValueError("Das Passwort braucht mindestens 10 Zeichen.")
    salt = os.urandom(16)
    TOKEN = secrets.token_urlsafe(16)
    speichere_zugang({"salt": salt.hex(), "hash": _hash(pw, salt), "token": TOKEN, "sitzungen": {}})


def passwort_stimmt(pw):
    z = lade_zugang()
    return bool(z) and hmac.compare_digest(_hash(pw, bytes.fromhex(z["salt"])), z["hash"])


def neue_sitzung():
    z = lade_zugang()
    sid = secrets.token_urlsafe(32)
    jetzt = time.time()
    z["sitzungen"] = {k: v for k, v in z.get("sitzungen", {}).items() if v > jetzt}
    z["sitzungen"][hashlib.sha256(sid.encode()).hexdigest()] = jetzt + SITZUNG_TAGE * 86400
    speichere_zugang(z)
    return sid


def sitzung_gueltig(sid):
    z = lade_zugang()
    if not z or not sid:
        return False
    return z.get("sitzungen", {}).get(hashlib.sha256(sid.encode()).hexdigest(), 0) > time.time()


def sitzung_beenden(sid):
    z = lade_zugang()
    if z and sid:
        z.get("sitzungen", {}).pop(hashlib.sha256(sid.encode()).hexdigest(), None)
        speichere_zugang(z)


LOGIN_HTML = r"""<!DOCTYPE html><html lang="de"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>Trend-Bot Anmeldung</title>
<style>:root{--bg:#f4f6f9;--c:#fff;--tx:#141a22;--mu:#5b6574;--ac:#2563eb;--bad:#b91c1c;--bd:#e2e6ec}
@media(prefers-color-scheme:dark){:root{--bg:#0e1218;--c:#171d26;--tx:#e8ecf2;--mu:#98a2b3;--ac:#6ea0ff;--bad:#f87171;--bd:#263042}}
body{margin:0;background:var(--bg);color:var(--tx);font:16px/1.45 system-ui,sans-serif;display:grid;place-items:center;min-height:100vh}
.k{background:var(--c);border:1px solid var(--bd);border-radius:14px;padding:22px;width:min(92vw,380px)}
input,button{width:100%;padding:12px;margin-top:10px;border-radius:10px;border:1px solid var(--bd);font:inherit;background:var(--bg);color:var(--tx)}
button{background:var(--ac);border-color:var(--ac);color:#fff;cursor:pointer}.mu{color:var(--mu);font-size:14px}.r{color:var(--bad)}</style></head>
<body><form class="k" onsubmit="return senden(event)"><h2 style="margin:0 0 6px">Trend-Bot</h2>
<p class="mu">__TEXT__</p>
<input id="pw" type="password" placeholder="Passwort" autocomplete="__AC__" required>
<button>__KNOPF__</button><p id="m" class="r"></p></form>
<script>
async function senden(e){e.preventDefault();const r=await fetch("__ZIEL__",{method:"POST",headers:{"Content-Type":"application/json"},
body:JSON.stringify({passwort:document.getElementById("pw").value})});const d=await r.json().catch(()=>({}));
if(r.ok)location.href="/";else document.getElementById("m").textContent=d.fehler||"Fehler";return false}
</script></body></html>"""


def login_seite():
    if lade_zugang():
        return (LOGIN_HTML.replace("__TEXT__", "Bitte melde dich an.").replace("__AC__", "current-password")
                .replace("__KNOPF__", "Anmelden").replace("__ZIEL__", "/login"))
    return (LOGIN_HTML.replace("__TEXT__", "Ersteinrichtung: Lege jetzt dein Passwort fest (mindestens 10 Zeichen). "
                               "Merke es dir gut, es schützt den Zugang zu deinem Bot.")
            .replace("__AC__", "new-password").replace("__KNOPF__", "Passwort festlegen").replace("__ZIEL__", "/setup"))


DATEIEN_UPDATE = ("bot.py", "dashboard.py", "strategien.py", "engine.py")


def server_update():
    """Server-Modus: holt die neuen Programmdateien von der Quelle (quelle.txt), prueft sie und startet neu."""
    import urllib.request
    try:
        basis = (bot.ORDNER / "quelle.txt").read_text(encoding="utf-8").strip().rstrip("/")
    except OSError:
        raise ValueError("Keine Quelle hinterlegt (quelle.txt fehlt). Bitte die Installation erneut ausführen.")
    if not basis.startswith("https://"):
        raise ValueError("Die Quelle muss mit https:// beginnen.")
    neu = {}
    for name in DATEIEN_UPDATE:
        req = urllib.request.Request(f"{basis}/{name}", headers={"User-Agent": "trend-bot-update"})
        with urllib.request.urlopen(req, timeout=30) as r:
            text = r.read().decode("utf-8")
        compile(text, name, "exec")          # Syntaxpruefung, bevor irgendetwas ersetzt wird
        neu[name] = text
    geaendert = [n for n, t in neu.items() if (bot.ORDNER / n).read_text(encoding="utf-8") != t]
    if not geaendert:
        return {"ok": True, "text": "Du hast schon die neueste Version."}
    for n in geaendert:
        (bot.ORDNER / (n + ".neu")).write_text(neu[n], encoding="utf-8")
    for n in geaendert:
        os.replace(bot.ORDNER / (n + ".neu"), bot.ORDNER / n)
    threading.Timer(1.5, lambda: os._exit(0)).start()      # der Dienst startet sich selbst neu
    return {"ok": True, "text": "Aktualisiert: " + ", ".join(geaendert) + ". Der Bot startet in wenigen Sekunden neu, danach Seite neu laden."}


LETZTER_PING = [0.0]


def ping():
    LETZTER_PING[0] = time.time()
    return {"ok": True}


def wache():
    """Beendet das Programm, wenn das Fenster geschlossen wurde (kein Lebenszeichen mehr)."""
    vorher = time.time()
    while True:
        time.sleep(10)
        jetzt = time.time()
        if jetzt - vorher > 60:           # Rechner war im Ruhezustand
            LETZTER_PING[0] = jetzt
        vorher = jetzt
        if LETZTER_PING[0] and jetzt - LETZTER_PING[0] > 180 and not bot.lade_einstellungen()["hintergrund"]:
            os._exit(0)


def oeffne_fenster(adresse):
    """Eigenes App-Fenster (Edge/Chrome ohne Adressleiste), sonst der normale Browser."""
    kandidaten = [os.path.expandvars(p) for p in (
        r"%ProgramFiles(x86)%\Microsoft\Edge\Application\msedge.exe",
        r"%ProgramFiles%\Microsoft\Edge\Application\msedge.exe",
        r"%ProgramFiles%\Google\Chrome\Application\chrome.exe",
        r"%ProgramFiles(x86)%\Google\Chrome\Application\chrome.exe",
        "/usr/bin/google-chrome", "/usr/bin/chromium",
        "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome")]
    for pfad in kandidaten:
        if os.path.exists(pfad):
            try:
                subprocess.Popen([pfad, f"--app={adresse}", "--window-size=1000,820"])
                return
            except OSError:
                pass
    webbrowser.open(adresse)


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def senden(self, obj, code=200, typ="application/json", kopf=()):
        body = (obj if isinstance(obj, str) else json.dumps(obj, ensure_ascii=False)).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", typ + "; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Frame-Options", "DENY")
        for k, v in kopf:
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def host_ok(self):
        if SERVER:      # hinter dem HTTPS-Vorsatz (Caddy); Schutz ist das Passwort
            return True
        return self.headers.get("Host", "").split(":")[0] in ("127.0.0.1", "localhost")

    def sid(self):
        for teil in self.headers.get("Cookie", "").split(";"):
            k, _, v = teil.strip().partition("=")
            if k == "sid":
                return v
        return ""

    def angemeldet(self):
        return (not SERVER) or sitzung_gueltig(self.sid())

    def client_ip(self):
        return (self.headers.get("X-Forwarded-For", "") or self.client_address[0]).split(",")[0].strip()

    def umleiten(self, ziel, kopf=()):
        self.send_response(302)
        self.send_header("Location", ziel)
        self.send_header("Content-Length", "0")
        for k, v in kopf:
            self.send_header(k, v)
        self.end_headers()

    def cookie(self, sid, tage):
        return [("Set-Cookie", f"sid={sid}; HttpOnly; Secure; SameSite=Strict; Path=/; Max-Age={tage * 86400}")]

    def server_post(self, pfad):
        """Anmeldung, Ersteinrichtung und Abmeldung. Gibt True zurueck, wenn die Anfrage damit erledigt ist."""
        if pfad not in ("/login", "/setup", "/logout"):
            return False
        if pfad == "/logout":
            sitzung_beenden(self.sid())
            self.senden({"ok": True}, kopf=self.cookie("", 0))
            return True
        try:
            d = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))) or b"{}")
        except ValueError:
            d = {}
        pw = str(d.get("passwort", ""))
        ip = self.client_ip()
        if pfad == "/setup":
            if lade_zugang():
                self.senden({"fehler": "Passwort ist schon gesetzt."}, 403)
                return True
            try:
                setze_passwort(pw)
            except ValueError as e:
                self.senden({"fehler": str(e)}, 400)
                return True
            self.senden({"ok": True}, kopf=self.cookie(neue_sitzung(), SITZUNG_TAGE))
            return True
        n, bis = LOGIN_FEHLER.get(ip, (0, 0))
        if bis > time.time():
            self.senden({"fehler": "Zu viele Versuche. Bitte warte 15 Minuten."}, 429)
            return True
        if lade_zugang() and passwort_stimmt(pw):
            LOGIN_FEHLER.pop(ip, None)
            self.senden({"ok": True}, kopf=self.cookie(neue_sitzung(), SITZUNG_TAGE))
            return True
        n += 1
        LOGIN_FEHLER[ip] = (n, time.time() + 900 if n >= 5 else 0)
        time.sleep(1)
        self.senden({"fehler": "Passwort falsch."}, 401)
        return True

    def do_GET(self):
        if not self.host_ok():
            return self.senden("verboten", 403, "text/plain")
        pfad = self.path.split("?")[0]
        query = urllib.parse.parse_qs(self.path.partition("?")[2])
        if SERVER and pfad == "/login":
            return self.senden(login_seite(), 200, "text/html")
        if not self.angemeldet():
            if pfad == "/":
                return self.umleiten("/login")
            return self.senden({"fehler": "nicht angemeldet"}, 401)
        if pfad == "/":
            return self.senden(HTML.replace("__TOKEN__", TOKEN).replace("__SERVER__", "true" if SERVER else "false"),
                               200, "text/html")
        routen = {"/api/status": daten_status, "/api/signale": daten_signale, "/api/backtest": daten_backtest,
                  "/api/einstellungen": daten_einstellungen, "/api/log": daten_log, "/api/ping": ping,
                  "/api/kapital": daten_kapital, "/api/labor": daten_labor,
                  "/api/testing": daten_testing, "/api/investing": daten_investing}
        if pfad == "/api/chart":
            try:
                return self.senden(daten_chart(query))
            except Exception as e:
                return self.senden({"fehler": str(e)}, 400)
        if pfad == "/api/chart/coins":
            return self.senden(daten_chart_coins())
        if pfad not in routen:
            return self.senden({"fehler": "nicht gefunden"}, 404)
        try:
            self.senden(routen[pfad]())
        except Exception as e:
            self.senden({"fehler": str(e)}, 500)

    def do_POST(self):
        if not self.host_ok():
            return self.senden({"fehler": "verboten"}, 403)
        if SERVER and self.server_post(self.path.split("?")[0]):
            return
        if not self.angemeldet():
            return self.senden({"fehler": "nicht angemeldet"}, 401)
        if self.headers.get("X-Token") != TOKEN:
            return self.senden({"fehler": "verboten"}, 403)
        try:
            d = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))) or b"{}")
            pfad = self.path.split("?")[0]
            if pfad == "/api/einstellungen":
                speichere_einstellungen(d)
                return self.senden({"ok": True})
            if pfad == "/api/schluessel":
                speichere_schluessel(str(d.get("key", "")).strip(), str(d.get("secret", "")).strip())
                return self.senden({"ok": True})
            if pfad == "/api/beenden":
                if SERVER:
                    return self.senden({"fehler": "Auf dem Server läuft der Bot dauerhaft."}, 400)
                threading.Timer(0.5, lambda: os._exit(0)).start()
                return self.senden({"ok": True})
            if pfad == "/api/update":
                if not SERVER:
                    return self.senden({"fehler": "Nur im Server-Modus."}, 400)
                return self.senden(server_update())
            if pfad == "/api/testing/start":
                ENGINE.testing_start(zahl(d.get("kapital")), bot.lade_einstellungen())
                return self.senden({"ok": True})
            if pfad == "/api/testing/stop":
                ENGINE.testing_stop()
                return self.senden({"ok": True})
            if pfad == "/api/testing/reset":
                ENGINE.testing_reset(zahl(d.get("kapital")), bot.lade_einstellungen())
                return self.senden({"ok": True})
            if pfad == "/api/investing/einzahlen":
                verteilt, reserve = ENGINE.einzahlen(zahl(d.get("betrag")), bot.lade_einstellungen(), labor_ergebnis())
                return self.senden({"ok": True, "verteilt": verteilt, "reserve": reserve})
            if pfad == "/api/investing/bestaetigen":
                ENGINE.ist_bestaetigen(d.get("id") or None)
                return self.senden({"ok": True})
            if pfad == "/api/labor/start":
                return self.senden(labor_start())
            if pfad == "/api/aktion":
                return self.senden({"text": aktion(d.get("aktion"))})
            self.senden({"fehler": "nicht gefunden"}, 404)
        except Exception as e:
            self.senden({"fehler": str(e)}, 400)


HTML = r"""<!DOCTYPE html><html lang="de"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>Trend-Bot Dashboard</title>
<style>
:root{--bg:#f4f6f9;--c:#fff;--tx:#141a22;--mu:#5b6574;--ac:#2563eb;--ok:#15803d;--bad:#b91c1c;--bd:#e2e6ec}
@media(prefers-color-scheme:dark){:root{--bg:#0e1218;--c:#171d26;--tx:#e8ecf2;--mu:#98a2b3;--ac:#6ea0ff;--ok:#4ade80;--bad:#f87171;--bd:#263042}}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--tx);font:15px/1.45 system-ui,sans-serif}
main{max-width:900px;margin:0 auto;padding:14px}h1{font-size:20px;margin:6px 0}
nav{display:flex;gap:6px;flex-wrap:wrap;margin:10px 0}
nav button,.btn{padding:9px 14px;border-radius:10px;border:1px solid var(--bd);background:var(--c);color:var(--tx);font:inherit;cursor:pointer}
nav button.on,.btn.p{background:var(--ac);border-color:var(--ac);color:#fff}.btn.d{border-color:var(--bad);color:var(--bad)}
.card{background:var(--c);border:1px solid var(--bd);border-radius:14px;padding:14px;margin-bottom:12px;overflow-x:auto}
.k{display:grid;grid-template-columns:repeat(auto-fit,minmax(130px,1fr));gap:10px}
#pnl-out td:not(:first-child),#pnl-out th{white-space:nowrap;font-size:13px}
.k div{background:var(--bg);border-radius:10px;padding:10px}.k span{display:block;font-size:12px;color:var(--mu)}.k b{font-size:17px}
table{width:100%;border-collapse:collapse}th,td{text-align:left;padding:7px 6px;border-bottom:1px solid var(--bd);font-size:14px}th{color:var(--mu);font-weight:600}
.g{color:var(--ok)}.r{color:var(--bad)}.mu{color:var(--mu);font-size:13px}
pre{background:var(--bg);border-radius:10px;padding:10px;white-space:pre-wrap;font-size:13px;max-height:320px;overflow:auto;margin:10px 0 0}
label{display:block;font-size:13px;color:var(--mu);margin:10px 0 3px}
input,select{width:100%;padding:9px;border-radius:9px;border:1px solid var(--bd);background:var(--bg);color:var(--tx);font:inherit}
.f{display:grid;grid-template-columns:repeat(auto-fit,minmax(220px,1fr));gap:0 12px}.row{display:flex;gap:8px;flex-wrap:wrap;margin-top:10px}
input[type=range]{padding:0;border:0;accent-color:var(--ac)}.sec{display:none}.sec.on{display:block}.warn{border-color:var(--bad)}
body{--modus:#2563eb;--ac:#2563eb}body[data-modul=investing]{--modus:#c2410c;--ac:#c2410c}
body::before{content:"";position:fixed;inset:0;border:5px solid var(--modus);pointer-events:none;z-index:50}
#banner{position:sticky;top:0;z-index:40;background:var(--modus);color:#fff;border-radius:12px;padding:10px 14px;margin:6px 0 10px;display:flex;justify-content:space-between;align-items:center;gap:8px;flex-wrap:wrap}
#b-text{font-weight:700}#banner .btn{background:rgba(255,255,255,.18);color:#fff;border-color:rgba(255,255,255,.6)}#banner .btn.on{background:#fff;color:#111;font-weight:700}
.big{font-size:22px}.btn:disabled{opacity:.5}
</style></head><body><main>
<div id="banner"><div id="b-text"></div><div class="row" style="margin:0"><button class="btn" id="m-testing" onclick="setModul('testing')">🧪 Testing</button><button class="btn" id="m-investing" onclick="setModul('investing')">💼 Investing</button></div></div>
<div class="card" id="kap" style="display:flex;justify-content:space-between;gap:10px;flex-wrap:wrap;align-items:center">Lade …</div>
<nav id="nav"></nav>

<section class="sec" id="s-uebersicht">
  <div class="card" id="konto">Lade …</div>
  <div class="card"><b>Positionen</b><div id="pos" class="mu">–</div></div>
  <div class="card"><b>Aktionen</b>
    <p class="mu">Der Testlauf zeigt nur, was der Bot tun würde. Gesendet wird erst mit dem zweiten Knopf (an das Paper-Konto, nur bei geöffneter US-Börse).</p>
    <div class="row"><button class="btn p" onclick="act('testlauf')">Testlauf (sendet nichts)</button>
    <button class="btn d" onclick="act('senden')">Orders an Paper-Konto senden</button>
    <button class="btn" onclick="act('fortsetzen')">Pause aufheben</button>
    <button class="btn" onclick="load('uebersicht')">Aktualisieren</button></div>
    <pre id="konsole">Noch keine Aktion ausgeführt.</pre></div>
</section>

<section class="sec" id="s-pnl"><div id="pnl-out"><div class="card">Lade …</div></div></section>

<section class="sec" id="s-charts">
  <div class="card"><b>Charts</b> <span class="mu">live von Hyperliquid, alle Perp-Märkte. Ziehen verschiebt, Mausrad oder zwei Finger zoomen, Maus oder Finger drauf zeigt die Werte.</span>
    <div class="f"><div><label>Markt</label><select id="ch-coin" onchange="chLaden(true)"></select></div>
    <div><label>Dauer einer Kerze</label><select id="ch-iv" onchange="chLaden(true)"><option>1m</option><option>5m</option><option selected>15m</option><option>1h</option><option>4h</option><option>1d</option></select></div>
    <div><label>Darstellung</label><select id="ch-typ" onchange="chZeichnen()"><option value="k">Kerzen</option><option value="l">Linie</option></select></div></div>
    <div style="display:flex;flex-wrap:wrap;gap:6px 16px;margin:10px 0;color:var(--tx)">
      <label><input type="checkbox" id="ch-vol" checked onchange="chZeichnen()" style="width:auto"> Volumen</label>
      <label><input type="checkbox" id="ch-ema" onchange="chZeichnen()" style="width:auto"> EMA 20 / 50</label>
      <label><input type="checkbox" id="ch-bb" onchange="chZeichnen()" style="width:auto"> Bollinger</label>
      <label><input type="checkbox" id="ch-rsi" onchange="chZeichnen()" style="width:auto"> RSI</label>
      <label><input type="checkbox" id="ch-mk" checked onchange="chZeichnen()" style="width:auto"> Trades des Bots</label></div>
    <div class="k" id="ch-kopf"></div>
    <canvas id="ch-cv" style="width:100%;height:460px;touch-action:none;margin-top:8px"></canvas>
    <div class="row"><button class="btn" onclick="chZoom(1.3)">Zoom +</button><button class="btn" onclick="chZoom(1/1.3)">Zoom −</button><button class="btn" onclick="chEnde()">Zum aktuellen Kurs</button></div>
    <div id="ch-info" class="mu"></div>
    <p class="mu">Marker: grünes Dreieck = Kauf, rotes Dreieck = Verkauf, schwarzer Kreis L = Liquidation (nur Trades aus Testing und Investing in diesem Markt).</p></div>
</section>

<section class="sec" id="s-live">
  <div class="card"><b>Live-Test: alle Strategien gleichzeitig</b>
    <p class="mu">Jede Strategie bekommt ihr eigenes virtuelles Konto mit demselben Startkapital und handelt mit Live-Kursen von Hyperliquid. Entschieden wird einmal täglich nach Tagesschluss (UTC), die Kurse unten aktualisieren sich alle 15 Sekunden. Läuft, solange dieses Programm offen ist; beim nächsten Start geht es weiter.</p>
    <div class="k" id="lv-preise"></div>
    <div class="f"><div><label>Startkapital pro Strategie (virtuell, USD)</label><input id="lv-kap" type="number" min="1" step="100"></div>
    <div><label>Tagesziel (USD pro Tag, optional)</label><input id="lv-ziel" type="number" min="0" step="5" oninput="zielSpeichern()"></div></div>
    <div id="lv-zielinfo" class="mu"></div>
    <div style="margin:10px 0"><label>Hebel (gilt für neue Einstiege der 5 Richtungsstrategien): <b id="lv-hv">1x</b></label>
      <input id="lv-hebel" type="range" min="1" max="50" step="1" value="1" oninput="hebelAnz('lv-hebel','lv-hv','lv-hw')" onchange="hebelSpeichern('hebel','lv-hebel')" style="width:100%">
      <div id="lv-hw" class="mu"></div>
      <div class="mu">Buy &amp; Hold und Funding Arbitrage laufen immer ohne Hebel als Vergleich. Pro Coin gilt höchstens der Börsen-Maximalhebel (BTC meist 40x, ETH 25x, SOL 20x, wird von Hyperliquid abgefragt).</div></div>
    <div class="row"><button class="btn p" onclick="lvStart()">Start / Fortsetzen</button><button class="btn" onclick="lvStop()">Stopp</button><button class="btn d" onclick="lvReset()">Zurücksetzen</button></div>
    <div id="lv-status" class="mu" style="margin-top:8px"></div></div>
  <div id="lv-out"></div>
</section>

<section class="sec" id="s-plan">
  <div class="card"><b>Monatliche Einzahlung</b>
    <p class="mu">Das Geld wird nur auf Strategien verteilt, die im Backtest (Strategie-Labor) in beiden Zeithälften im Plus waren und im Live-Test nicht im Minus stehen. Je stabiler eine Strategie, desto mehr bekommt sie, mit Obergrenze pro Strategie. Der Bot bucht nur im Hauptbuch und sendet nichts: Die Aufträge führst du selbst in Phantom aus und bestätigst sie unter "Positionen &amp; Aufträge".</p>
    <div id="iv-kopf"></div>
    <div class="f"><div><label>Einzahlung (USD)</label><input id="iv-monat" type="number" min="0" step="50" oninput="ivTabelle()"></div></div>
    <div class="row"><button class="btn p" onclick="ivEinzahlen()">Einzahlung jetzt verteilen</button><button class="btn" onclick="ivMonatSpeichern()">Betrag als Monatsbetrag merken</button></div>
    <div id="iv-msg" class="mu" style="margin-top:8px"></div></div>
  <div id="iv-plan"></div>
  <div class="card"><b>Regeln für die Aufteilung</b>
    <div class="f"><div><label>Höchstens pro Strategie (%)</label><input id="iv-cap" type="number" min="10" max="100"></div>
    <div><label>Höchstens Funding Arbitrage (%)</label><input id="iv-fcap" type="number" min="0" max="100"></div>
    <div><label>Live-Test zählt ab (Tage)</label><input id="iv-tage" type="number" min="0" max="365"></div></div>
    <div style="margin:10px 0"><label>Hebel im Investing (Wunsch): <b id="iv-hv">1x</b></label>
      <input id="iv-hebel" type="range" min="1" max="50" step="1" value="1" oninput="hebelAnz('iv-hebel','iv-hv','iv-hw')" style="width:100%">
      <div id="iv-hw" class="mu"></div>
      <label style="display:flex;gap:8px;align-items:center;color:var(--tx);margin-top:6px"><input type="checkbox" id="iv-ohne" style="width:auto"> Hebel auch ohne Backtest-Freigabe erlauben (eigene Verantwortung)</label>
      <div class="mu">Standard: Eine Strategie bekommt höchstens den Hebel, bei dem sie im Backtest stabil im Plus war und keine einzige Liquidation hatte. Darüber bleibt sie auf der freigegebenen Stufe. Die Häkchen-Option hebt diese Grenze auf.</div></div>
    <div class="row"><button class="btn p" onclick="ivRegeln()">Speichern</button></div><div id="iv-msg2" class="mu"></div></div>
</section>

<section class="sec" id="s-auftraege"><div id="iv-auftr"></div></section>

<section class="sec" id="s-labor">
  <div class="card"><b>Strategie-Labor</b>
    <p class="mu">Vergleicht sechs Strategien unter gleichen Bedingungen mit echten Kursen, nach Gebühren. Alle Regeln laufen mit festen Standardwerten (nicht auf die Daten optimiert). Signal am Tagesschluss, Ausführung mit 1 Tag Verzögerung. Das Funding-Modell nutzt Daten von Hyperliquid. Beim ersten Mal dauert das Laden einige Minuten.</p>
    <div class="f"><div><label>Werte (Yahoo-Symbole, Komma getrennt)</label><input id="l-sym"></div>
    <div><label>Gebühren der Richtungsstrategien</label><select id="l-kosten">
      <option value="hl_spot_taker">Hyperliquid Spot, Market-Orders (0,07 % + Slippage)</option>
      <option value="hl_spot_maker">Hyperliquid Spot, Limit-Orders (0,04 % + Slippage)</option>
      <option value="phantom_swap">Phantom In-App-Swap (0,85 % + Slippage)</option></select></div></div>
    <div class="row"><button class="btn p" id="l-btn" onclick="laborStart()">Vergleich berechnen</button></div>
    <div id="l-status" class="mu" style="margin-top:8px"></div></div>
  <div id="l-out"></div>
</section>

<section class="sec" id="s-risiko">
  <div class="card"><b>Einsatz</b>
    <label>Höchstens investiert, in % des Einsatzes: <b id="v-inv"></b></label><input type="range" id="r-inv" min="10" max="100" step="5">
    <label>Höchstens pro Wert (ETF/Coin): <b id="v-pos"></b></label><input type="range" id="r-pos" min="5" max="100" step="5">
    <label>Einsatz-Limit in USD (0 = ganzes Konto)</label><input id="r-lim" type="number" min="0" step="100"></div>
  <div class="card"><b>Risiko</b>
    <div class="row"><button class="btn" onclick="preset(2,10)">Vorsichtig</button><button class="btn" onclick="preset(3,15)">Ausgewogen</button><button class="btn" onclick="preset(5,25)">Mutig</button></div>
    <label>Tagesverlust-Stopp: <b id="v-tag"></b></label><input type="range" id="r-tag" min="0.5" max="10" step="0.5">
    <label>Drawdown-Stopp (Pause): <b id="v-dd"></b></label><input type="range" id="r-dd" min="5" max="50" step="1"></div>
  <div class="card"><b>Was das bedeutet</b><div id="r-sum" class="mu" style="margin-top:6px"></div>
    <div class="row"><button class="btn p" onclick="speichernRisiko()">Speichern</button></div><div id="msg3" class="mu"></div></div>
</section>

<section class="sec" id="s-signale"><div class="card" id="sig">Lade …</div>
  <p class="mu">HALTEN = Kurs liegt über dem Durchschnitt. CASH = darunter, der Anteil bleibt als Bargeld.</p></section>

<section class="sec" id="s-backtest"><div class="card">
  <div class="row" style="margin:0"><button class="btn p" onclick="load('backtest')">Backtest berechnen</button></div>
  <div id="bt" class="mu" style="margin-top:10px">Lädt historische Kurse (dauert einige Sekunden).</div></div></section>

<section class="sec" id="s-einstellungen">
  <div class="card"><b>Strategie</b>
    <label>Handelsplatz</label><select id="platz" onchange="setPlatz()"><option value="alpaca">Alpaca Paper-Konto (automatisch, Testgeld)</option><option value="phantom">Phantom App (Krypto, manuell: Zielbeträge)</option></select>
    <div class="f" id="form"></div>
    <div class="row"><button class="btn p" onclick="speichern()">Speichern</button></div><div id="msg1" class="mu"></div></div>
  <div class="card" id="prog"><b>Programm</b>
    <p class="mu">Der Live-Test und das Investing-Hauptbuch laufen nur, solange dieses Programm läuft (der PC darf nicht schlafen). Standard: Schließt du das Fenster, beendet sich das Programm nach etwa 3 Minuten. Mit der Option unten läuft es unsichtbar weiter; dann öffnest du es über die Starter-Datei wieder und beendest es hier mit dem Knopf.</p>
    <label style="display:flex;gap:8px;align-items:center;color:var(--tx)"><input type="checkbox" id="hg" style="width:auto" onchange="hgSpeichern()"> Im Hintergrund weiterlaufen, wenn das Fenster geschlossen wird</label>
    <div class="row"><button class="btn d" onclick="beenden()">Programm jetzt beenden</button></div><div id="msg5" class="mu"></div></div>
  <div class="card"><b>Dein Kapital</b>
    <p class="mu">Wird oben auf jeder Seite angezeigt. Mit Hyperliquid-Adresse (öffentliche Adresse, nur lesen, kein Schlüssel nötig) holt das Dashboard deinen Kontowert selbst. Ich habe nicht geprüft, welche Adresse Phantom für Perps nutzt: Trage die Adresse ein, unter der dein Hyperliquid-Konto läuft. Bei falscher Adresse steht dort 0 $. Sonst gilt der Betrag, den du hier einträgst.</p>
    <div class="f"><div><label>Kapital manuell (USD)</label><input id="k-man" type="number" min="0" step="100"></div>
    <div><label>Hyperliquid-Adresse (0x …, optional)</label><input id="k-hl" autocomplete="off"></div></div>
    <div class="row"><button class="btn p" onclick="speichernKapital()">Speichern</button></div><div id="msg4" class="mu"></div></div>
  <div class="card"><b>Verbindung zum Paper-Konto (Alpaca)</b>
    <p class="mu">Schlüssel werden nur lokal in der Datei .env gespeichert und hier nie wieder angezeigt.</p>
    <div class="f"><div><label>API-Key</label><input id="key" autocomplete="off"></div>
    <div><label>Secret</label><input id="secret" type="password" autocomplete="off"></div></div>
    <div class="row"><button class="btn p" onclick="schluessel()">Speichern &amp; testen</button></div><div id="msg2" class="mu"></div></div>
</section>

<section class="sec" id="s-protokoll"><div class="card"><button class="btn" onclick="load('protokoll')">Aktualisieren</button><pre id="log"></pre></div></section>
<p class="mu">Rechenhilfe, keine Anlageberatung, keine Gewinngarantie. Der Bot sendet nie selbst echte Aufträge.</p>
</main>
<script>
const SERVER=__SERVER__,T="__TOKEN__",$=id=>document.getElementById(id);
const esc=s=>String(s).replace(/[&<>"]/g,c=>({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;"}[c]));
const usd=n=>n.toLocaleString("de-DE",{style:"currency",currency:"USD"});
const num=(n,d=1)=>n.toLocaleString("de-DE",{maximumFractionDigits:d});
const pc=n=>`<span class="${n>=0?"g":"r"}">${n>=0?"+":""}${num(n)} %</span>`;
async function api(p,b){const r=await fetch(p,b?{method:"POST",headers:{"Content-Type":"application/json","X-Token":T},body:JSON.stringify(b)}:{});
  if(r.status===401){location.href="/login";throw new Error("Bitte neu anmelden.")}
  const j=await r.json();if(!r.ok||j.fehler)throw new Error(j.fehler||"Fehler");return j}
const tabs=[["live","Live-Test","testing"],["labor","Strategie-Labor","testing"],["uebersicht","ETF-Bot (Alpaca)","testing"],["risiko","ETF Einsatz &amp; Risiko","testing"],["signale","ETF Signale","testing"],["backtest","ETF Backtest","testing"],["plan","Plan &amp; Einzahlung","investing"],["auftraege","Positionen &amp; Aufträge","investing"],["pnl","PnL","both"],["charts","Charts","both"],["einstellungen","Einstellungen","both"],["protokoll","Protokoll","both"]];
let MODUL="testing",AKT="live";try{MODUL=localStorage.getItem("modul")||"testing"}catch(e){}
function setModul(m){MODUL=m;try{localStorage.setItem("modul",m)}catch(e){}
  document.body.dataset.modul=m;
  $("b-text").textContent=m==="testing"?"🧪 TESTING · virtuelles Geld – hier kann nichts verloren gehen":"💼 INVESTING · echtes Geld – Aufträge führst du selbst in Phantom aus";
  $("m-testing").classList.toggle("on",m==="testing");$("m-investing").classList.toggle("on",m==="investing");
  $("nav").innerHTML=tabs.filter(t=>t[2]===m||t[2]==="both").map(t=>`<button id="b-${t[0]}" onclick="show('${t[0]}')">${t[1]}</button>`).join("");
  show(tabs.some(t=>t[0]===AKT&&(t[2]===m||t[2]==="both"))?AKT:(m==="testing"?"live":"plan"))}
function show(n){AKT=n;tabs.forEach(t=>{$("s-"+t[0]).classList.toggle("on",t[0]===n);const b=$("b-"+t[0]);if(b)b.classList.toggle("on",t[0]===n)});load(n);kapital()}
async function load(n){try{
  if(n==="pnl"){await pnlLaden();return}
  if(n==="uebersicht"){const s=await api("/api/status");
    if(!s.verbunden){$("konto").innerHTML=`<b>Noch nicht verbunden</b><p class="mu">${esc(s.hinweis)}</p><button class="btn p" onclick="show('einstellungen')">Zu den Einstellungen</button>`;$("pos").textContent="–";return}
    $("konto").className="card"+(s.pausiert?" warn":"");
    $("konto").innerHTML=`<div class="k"><div><span>Kontowert</span><b>${usd(s.equity)}</b></div><div><span>Cash</span><b>${usd(s.cash)}</b></div>
    <div><span>Heute</span><b>${pc(s.tag)}</b></div><div><span>Abstand zum Höchststand</span><b>${pc(s.rueckgang)}</b></div>
    <div><span>Bot-Status</span><b class="${s.pausiert?"r":"g"}">${s.pausiert?"PAUSIERT":"aktiv"}</b></div>
    <div><span>US-Börse</span><b>${s.offen?"offen":"geschlossen"}</b></div><div><span>Letzte Entscheidung</span><b>${esc(s.rebalance||"noch nie")}</b></div></div>`;
    $("pos").innerHTML=s.positionen.length?`<table><tr><th>ETF</th><th>Wert</th><th>Gewinn/Verlust</th></tr>${s.positionen.map(p=>`<tr><td>${esc(p.symbol)}</td><td>${usd(p.wert)}</td><td>${pc(p.gv)}</td></tr>`).join("")}</table>`:"Keine Positionen."}
  if(n==="risiko"){const c=await api("/api/einstellungen");
    try{EQ=(await api("/api/status")).equity||0}catch(e){EQ=0}
    $("r-inv").value=c.max_investiert_prozent;$("r-pos").value=c.max_position_prozent;$("r-lim").value=c.einsatz_limit_usd;
    $("r-tag").value=c.tagesverlust_stopp_prozent;$("r-dd").value=c.max_drawdown_stopp_prozent;rsum()}
  if(n==="signale"){const s=await api("/api/signale");
    $("sig").innerHTML=`<p class="mu">Stand ${esc(s.stand)} · Trend = ${s.tage}-Tage-Durchschnitt · Cash-Anteil ${num(s.cash)} %</p><table><tr><th>ETF</th><th>Kurs</th><th>Durchschnitt</th><th>Signal</th><th>Ziel</th>${s.basis>0?"<th>Ziel in USD</th>":""}</tr>
    ${s.zeilen.map(z=>`<tr><td>${esc(z.symbol)}</td><td>${num(z.kurs,2)}</td><td>${num(z.sma,2)}</td><td class="${z.halten?"g":"r"}">${z.halten?"HALTEN":"CASH"}</td><td>${num(z.ziel)} %</td>${s.basis>0?`<td>${usd(z.usd)}</td>`:""}</tr>`).join("")}</table>`}
  if(n==="backtest"){$("bt").textContent="Berechne …";const b=await api("/api/backtest");const col=["#2563eb","#16a34a","#d97706","#9333ea"];
    const all=Object.values(b.kurven).flat(),mx=Math.max(...all),mn=Math.min(...all),N=b.x.length;
    const line=(y,c)=>`<polyline fill="none" stroke="${c}" stroke-width="1.8" points="${y.map((v,i)=>(40+(350*i/(N-1))).toFixed(1)+","+(10+190*(1-(v-mn)/(mx-mn))).toFixed(1)).join(" ")}"/>`;
    $("bt").innerHTML=`<table><tr><th>Variante</th><th>p. a.</th><th>Schwankung</th><th>Größter Rückgang</th></tr>${b.zeilen.map((z,i)=>`<tr><td style="color:${col[i]}">● ${esc(z.name)}</td><td>${num(z.cagr)} %</td><td>${num(z.vola)} %</td><td>${num(z.dd)} %</td></tr>`).join("")}</table>
    <svg viewBox="0 0 400 220" style="width:100%;margin-top:10px"><text x="2" y="14" font-size="9" fill="gray">${num(mx,0)}</text><text x="2" y="200" font-size="9" fill="gray">${num(mn,0)}</text>
    ${Object.values(b.kurven).map((y,i)=>line(y,col[i])).join("")}<text x="40" y="215" font-size="9" fill="gray">${esc(b.x[0])}</text><text x="390" y="215" font-size="9" fill="gray" text-anchor="end">${esc(b.x[N-1])}</text></svg>
    <p class="mu">Start 10.000. Die drei Trend-Varianten sollten ähnlich aussehen, sonst ist ein Ergebnis eher Zufall. Vergangenheit sagt nichts sicher über die Zukunft voraus.</p>`}
  if(n==="einstellungen"){const c=await api("/api/einstellungen");
    $("platz").value=c.handelsplatz;$("hg").checked=!!c.hintergrund;$("k-man").value=c.kapital_usd||"";$("k-hl").value=c.hl_adresse||"";$("form").innerHTML=F.map(f=>`<div><label>${f[1]}</label><input id="f-${f[0]}" value="${esc(c[f[0]])}"></div>`).join("")}
  if(n==="labor")await laborLaden();
  if(n==="charts"){chPtr();await chInit();return}
  if(n==="live"){const c=await api("/api/einstellungen");if(!$("lv-kap").value)$("lv-kap").value=c.kapital_usd>0?c.kapital_usd:10000;$("lv-hebel").value=c.hebel||1;hebelAnz("lv-hebel","lv-hv","lv-hw");if(!$("lv-ziel").value)$("lv-ziel").value=c.tagesziel_usd>0?c.tagesziel_usd:"";await lvLaden()}
  if(n==="plan"||n==="auftraege")await ivLaden();
  if(n==="protokoll")$("log").textContent=(await api("/api/log")).text;
}catch(e){const m={uebersicht:"konto",signale:"sig",backtest:"bt"}[n];if(m)$(m).innerHTML=`<span class="r">${esc(e.message)}</span>`}}
const F=[["universum","Werte, Komma getrennt (z. B. SPY, GLD oder BTC-USD, SOL-USD)"],["trend_tage","Trend-Tage"],["gebuehr_prozent","Gebühr im Backtest (% pro Handel)"],
 ["backtest_start","Backtest-Start (JJJJ-MM-TT)"],["min_order_usd","Mindest-Order (USD)"],["toleranz_prozent","Toleranz (% vom Depot)"]];
async function speichern(){const d={};F.forEach(f=>d[f[0]]=$("f-"+f[0]).value);
  try{await api("/api/einstellungen",d);$("msg1").innerHTML='<span class="g">Gespeichert.</span>'}catch(e){$("msg1").innerHTML=`<span class="r">${esc(e.message)}</span>`}}
async function schluessel(){try{await api("/api/schluessel",{key:$("key").value,secret:$("secret").value});$("key").value=$("secret").value="";
  const s=await api("/api/status");$("msg2").innerHTML=s.verbunden?'<span class="g">Verbunden.</span>':`<span class="r">${esc(s.hinweis)}</span>`}
  catch(e){$("msg2").innerHTML=`<span class="r">${esc(e.message)}</span>`}}
async function act(a){if(a==="senden"&&!confirm("Orders jetzt an das PAPER-Konto (Testgeld) senden?"))return;
  $("konsole").textContent="Läuft …";try{$("konsole").textContent=(await api("/api/aktion",{aktion:a})).text;if(a!=="testlauf")load("uebersicht")}catch(e){$("konsole").textContent=e.message}}
let EQ=0;const RK=["inv","pos","tag","dd"];
function rsum(){const v=k=>+$("r-"+k).value,lim=+$("r-lim").value,base=lim>0?(EQ>0?Math.min(EQ,lim):lim):EQ;
  RK.forEach(k=>$("v-"+k).textContent=num(v(k))+" %");
  $("r-sum").innerHTML=`Einsatz-Basis: <b>${base>0?usd(base):"dein Kontowert"}</b>. Höchstens <b>${base>0?usd(base*v("inv")/100):num(v("inv"))+" %"}</b> sind investiert, pro Wert höchstens <b>${base>0?usd(base*v("pos")/100):num(v("pos"))+" %"}</b> (bei vielen Werten greift die gleichmäßige Aufteilung zuerst).<br>Fällt das Konto an einem Tag um ${num(v("tag"))} %, sendet der Bot keine Orders. ${num(v("dd"))} % unter dem Höchststand pausiert er.<br>Je höher Einsatz und Stopps, desto größere Verluste sind möglich. Im Phantom-Modus greifen die Stopps nicht, weil der Bot dein Guthaben dort nicht sieht.`}
function preset(t,d){$("r-tag").value=t;$("r-dd").value=d;rsum()}
async function speichernRisiko(){try{await api("/api/einstellungen",{max_investiert_prozent:$("r-inv").value,max_position_prozent:$("r-pos").value,einsatz_limit_usd:$("r-lim").value||0,tagesverlust_stopp_prozent:$("r-tag").value,max_drawdown_stopp_prozent:$("r-dd").value});$("msg3").innerHTML='<span class="g">Gespeichert.</span>'}catch(e){$("msg3").innerHTML=`<span class="r">${esc(e.message)}</span>`}}
async function setPlatz(){try{await api("/api/einstellungen",{handelsplatz:$("platz").value});$("msg1").innerHTML='<span class="g">Handelsplatz gespeichert.</span>'}catch(e){$("msg1").innerHTML=`<span class="r">${esc(e.message)}</span>`}}
["r-inv","r-pos","r-tag","r-dd","r-lim"].forEach(id=>$(id).addEventListener("input",rsum));

async function kapital(){try{const k=await api("/api/kapital");
  $("kap").innerHTML=k.wert!=null?`<div><span class="mu">💰 Dein Kapital</span><br><b style="font-size:24px">${usd(k.wert)}</b></div><div class="mu" style="text-align:right;max-width:60%">${esc(k.quelle)}${k.hinweis?"<br>"+esc(k.hinweis):""}</div>`
   :`<div><b>💰 Kapital noch nicht gesetzt</b><br><span class="mu">${esc(k.hinweis||"")}</span></div><button class="btn p" onclick="show('einstellungen')">Eintragen</button>`}
  catch(e){$("kap").innerHTML=`<span class="r">${esc(e.message)}</span>`}}
async function speichernKapital(){try{await api("/api/einstellungen",{kapital_usd:$("k-man").value||0,hl_adresse:$("k-hl").value});$("msg4").innerHTML='<span class="g">Gespeichert.</span>';kapital()}
  catch(e){$("msg4").innerHTML=`<span class="r">${esc(e.message)}</span>`}}
let LT=null;
async function laborLaden(){const c=await api("/api/einstellungen");$("l-kosten").value=c.labor_kosten;$("l-sym").value=c.labor_universum;laborZeigen(await api("/api/labor"))}
function laborZeigen(j){clearTimeout(LT);
  $("l-status").innerHTML=j.laeuft?`<span class="mu">⏳ ${esc(j.text||"Läuft …")}</span>`:(j.fehler?`<span class="r">${esc(j.fehler)}</span>`:"");
  $("l-btn").disabled=j.laeuft;
  if(j.laeuft)LT=setTimeout(async()=>{try{laborZeigen(await api("/api/labor"))}catch(e){}},2000);
  if(j.ergebnis)laborRender(j.ergebnis);else if(!j.laeuft)$("l-out").innerHTML='<div class="card mu">Noch kein Vergleich berechnet.</div>'}
async function laborStart(){try{await api("/api/einstellungen",{labor_kosten:$("l-kosten").value,labor_universum:$("l-sym").value});
  await api("/api/labor/start",{});laborZeigen(await api("/api/labor"))}catch(e){$("l-status").innerHTML=`<span class="r">${esc(e.message)}</span>`}}
function hebelKarte(e){
  const R=e.zeilen.filter(z=>z.hebel_tabelle&&z.hebel_tabelle.length);if(!R.length)return"";
  const st=R[0].hebel_tabelle.map(h=>h.hebel);
  const zelle=h=>`<td style="white-space:nowrap" class="${h.frei?"g":(h.liq>0?"r":"")}">${pc(h.cagr)}<div class="mu">Rückgang ${num(h.dd,0)} %${h.hebel>1?" · Liq. "+h.liq:""}${h.frei?" ✔":""}</div></td>`;
  const rows=R.map(z=>`<tr><td><b>${esc(z.name)}</b></td>${z.hebel_tabelle.map(zelle).join("")}</tr>`).join("");
  const mh=Object.entries(e.max_hebel||{}).map(([c,v])=>esc(c)+" "+num(v,0)+"x").join(", ");
  return `<div class="card"><b>Hebel-Vergleich (Backtest)</b> <span class="mu">Rendite p. a. · größter Rückgang · Liquidationen (Anzahl) · ✔ = stabil, im Plus und ohne Liquidation (Grundlage der Freigabe im Investing)</span>
  <table style="margin-top:8px"><tr><th>Strategie</th>${st.map(h=>`<th>${h}x</th>`).join("")}</tr>${rows}</table>
  <p class="mu">Gerechnet je Coin mit Tagestief als Liquidationsprüfung (Wartungsmargin = 1/(2 × Maximalhebel), isoliertes Margin, bei Liquidation ist die Margin dieser Position weg), Perp-Gebühren und Funding. Höhere Stufen als der Börsen-Maximalhebel (${esc(mh)}) werden pro Coin auf diesen gekappt. Vereinfachungen: tägliche Entscheidungen, Tagestief statt Minutenkurse, gleiche Gewichtung je Coin. Reale Liquidationen können früher und teurer ausfallen.</p></div>`}
function hebelAnz(id,anz,hinw){const v=+$(id).value;$(anz).textContent=v+"x";
  const w=v>=20?`Bei ${v}x reicht ein Kursrückgang von etwa ${num(100/v*0.9,1)} % gegen dich zur Liquidation: die eingesetzte Summe dieser Position ist dann weg.`:(v>1?`Bei ${v}x liegt die Liquidation grob bei einem Rückgang von ${num(100/v*0.9,0)} %.`:"Ohne Hebel (Spot).");
  $(hinw).textContent=w}
async function hebelSpeichern(key,id){try{await api("/api/einstellungen",{[key]:$(id).value})}catch(e){alert(e.message)}}
function laborRender(e){
  const col=["#6b7280","#2563eb","#16a34a","#d97706","#9333ea","#db2777","#0891b2","#dc2626"],farbe={};e.zeilen.forEach((z,i)=>farbe[z.name]=col[i%col.length]);
  const Z=[...e.zeilen].sort((a,b)=>((a.typ==="neutral")-(b.typ==="neutral"))||((b.score==null?-99:b.score)-(a.score==null?-99:a.score)));let rang=0;
  const rows=Z.map(z=>`<tr><td>${z.score!=null&&z.typ!=="neutral"?++rang:"–"}</td><td style="color:${farbe[z.name]}"><b>● ${esc(z.name)}</b>${z.typ==="neutral"?' <span class="mu">(marktneutral)</span>':""}${z.wenig_trades?' <span class="mu">(wenige Trades)</span>':""}<div class="mu">${esc(z.text)}</div></td>
   <td>${pc(z.cagr)}</td><td>${z.typ==="neutral"?"–":num(z.sharpe,2)}</td><td>${num(z.dd)} %</td><td>${z.id==="bh"?"–":z.trades}</td><td>${z.trefferquote==null?"–":num(z.trefferquote,0)+" %"}</td>
   <td>${z.id==="bh"?"–":num(z.kosten_pa,2)+" %"}</td><td title="in beiden Zeithälften im Plus">${z.stabil?"✔":"✘"}</td><td><b>${usd(z.endwert)}</b></td>
   <td>${z.cagr_plattform&&z.cagr_plattform.phantom_swap!=null?pc(z.cagr_plattform.phantom_swap):"–"}</td></tr>`).join("");
  const keys=Object.keys(e.kurven),N=e.x.length,all=keys.flatMap(k=>e.kurven[k]).filter(v=>v>0),lo=Math.log(Math.min(...all)),hi=Math.log(Math.max(...all));
  const line=(y,c)=>`<polyline fill="none" stroke="${c}" stroke-width="1.8" points="${y.map((v,i)=>(40+350*i/(N-1)).toFixed(1)+","+(10+190*(1-(Math.log(Math.max(v,1e-9))-lo)/(hi-lo||1))).toFixed(1)).join(" ")}"/>`;
  $("l-out").innerHTML=`<div class="card"><b>Ergebnis in Klartext</b>${e.urteil.map(t=>`<p style="margin:8px 0">${esc(t)}</p>`).join("")}${e.hinweise.map(t=>`<p class="r" style="margin:8px 0">${esc(t)}</p>`).join("")}</div>
  <div class="card"><b>Vergleich</b> <span class="mu">Zeitraum ${esc(e.zeitraum[0])} bis ${esc(e.zeitraum[1])} · ${esc(e.kostenmodell)} · Endwert bei ${usd(e.basis)} Startkapital${e.kapital_gesetzt?"":" (Beispiel, dein Kapital ist nicht gesetzt)"}</span>
  <table style="margin-top:8px"><tr><th>#</th><th>Strategie</th><th>p. a.</th><th>Sharpe</th><th>Max. Rückgang</th><th>Trades</th><th>Treffer</th><th>Gebühren p. a.</th><th>Stabil</th><th>Endwert</th><th>p. a. mit Phantom-Swap</th></tr>${rows}</table>
  <p class="mu">Rang nach dem schwächeren Sharpe der beiden Zeithälften (stabil vor spektakulär). Funding Arbitrage ist marktneutral und steht ohne Rang am Ende: Der Sharpe ist dort nicht aussagekräftig. Stand ${esc(e.erstellt)}.</p></div>
  ${hebelKarte(e)}
  <div class="card"><b>Kapitalverlauf</b><svg viewBox="0 0 400 220" style="width:100%;margin-top:8px"><text x="2" y="14" font-size="8" fill="gray">${usd(Math.exp(hi))}</text><text x="2" y="200" font-size="8" fill="gray">${usd(Math.exp(lo))}</text>
  ${keys.map(k=>line(e.kurven[k],farbe[k])).join("")}<text x="40" y="215" font-size="9" fill="gray">${esc(e.x[0])}</text><text x="390" y="215" font-size="9" fill="gray" text-anchor="end">${esc(e.x[N-1])}</text></svg>
  <div class="mu">${keys.map(k=>`<span style="color:${farbe[k]};margin-right:12px">● ${esc(k)}</span>`).join("")}</div><p class="mu">Logarithmische Skala. Rechenmodell, keine Garantie, keine Anlageberatung.</p></div>`}
const FARBEN=["#6b7280","#2563eb","#16a34a","#d97706","#9333ea","#db2777","#0891b2","#dc2626"];
const zt=s=>new Date(s*1000).toLocaleString("de-DE",{day:"2-digit",month:"2-digit",hour:"2-digit",minute:"2-digit"});
/* ---------- Charts ---------- */
const CH={kerzen:[],marker:[],von:0,n:120,amEnde:true,hover:null,coins:false,ind:{},ptr:new Map(),drag:null,pinch:0};
const IVMS={"1m":6e4,"5m":3e5,"15m":9e5,"1h":36e5,"4h":144e5,"1d":864e5};
function chEma(c,n){const k=2/(n+1),r=[];let e=null;c.forEach((v,i)=>{e=e==null?v:v*k+e*(1-k);r.push(i<n-1?null:e)});return r}
function chBerechne(){const K=CH.kerzen,c=K.map(x=>x[4]);CH.ind.e20=chEma(c,20);CH.ind.e50=chEma(c,50);
  const m=[],u=[],l=[];for(let i=0;i<c.length;i++){if(i<19){m.push(null);u.push(null);l.push(null);continue}
    let s=0;for(let j=i-19;j<=i;j++)s+=c[j];const mm=s/20;let q=0;for(let j=i-19;j<=i;j++)q+=(c[j]-mm)**2;const sd=Math.sqrt(q/20);m.push(mm);u.push(mm+2*sd);l.push(mm-2*sd)}
  CH.ind.bm=m;CH.ind.bu=u;CH.ind.bl=l;
  const r=[];let ag=0,av=0;for(let i=0;i<c.length;i++){if(i==0){r.push(null);continue}const d=c[i]-c[i-1],g=Math.max(d,0),v=Math.max(-d,0);
    if(i<=14){ag+=g/14;av+=v/14;r.push(i<14?null:(av==0?100:100-100/(1+ag/av)))}else{ag=(ag*13+g)/14;av=(av*13+v)/14;r.push(av==0?100:100-100/(1+ag/av))}}
  CH.ind.rsi=r}
async function chInit(){try{if(!CH.coins){const j=await api("/api/chart/coins");$("ch-coin").innerHTML=j.coins.map(c=>`<option>${esc(c)}</option>`).join("");CH.coins=true}await chLaden(true)}catch(e){$("ch-info").innerHTML=`<span class="r">${esc(e.message)}</span>`}}
async function chLaden(reset){const coin=$("ch-coin").value,iv=$("ch-iv").value;if(!coin)return;
  try{const j=await api(`/api/chart?coin=${encodeURIComponent(coin)}&iv=${iv}&n=500`);
    if(coin!==$("ch-coin").value||iv!==$("ch-iv").value)return;
    const alt=CH.kerzen.length;CH.kerzen=j.kerzen;CH.marker=j.marker;CH.live=j.preis;chBerechne();
    const L=CH.kerzen.length;if(reset){CH.n=Math.min(120,L);CH.von=L-CH.n;CH.amEnde=true}
    else{CH.n=Math.min(CH.n,L);if(CH.amEnde)CH.von=L-CH.n;CH.von=Math.max(0,Math.min(CH.von,L-CH.n))}
    $("ch-info").textContent=L?"":"Keine Kerzen für diese Auswahl.";chZeichnen()}
  catch(e){$("ch-info").innerHTML=`<span class="r">${esc(e.message)}</span>`}}
function chZoom(f,fx){const L=CH.kerzen.length;if(!L)return;const alt=CH.n;let nn=Math.round(Math.max(20,Math.min(L,500,alt/f)));
  const anker=fx==null?1:fx;CH.von=CH.von+(alt-nn)*anker;CH.n=nn;CH.von=Math.max(0,Math.min(CH.von,L-nn));CH.amEnde=CH.von+CH.n>=L;chZeichnen()}
function chEnde(){const L=CH.kerzen.length;CH.von=Math.max(0,L-CH.n);CH.amEnde=true;chZeichnen()}
function chKopf(i){const K=CH.kerzen;if(!K.length)return;const k=K[i==null?K.length-1:i],pr=i==null||i==K.length-1;
  const ch=(k[4]/k[1]-1)*100,f=v=>num(v,v>=10?2:(v>=1?3:6));
  $("ch-kopf").innerHTML=`<div><span>${esc($("ch-coin").value)} ${i==null?"letzter Kurs":new Date(k[0]).toLocaleString("de-DE",{day:"2-digit",month:"2-digit",hour:"2-digit",minute:"2-digit"})}</span><b>${f(pr&&CH.live?CH.live:k[4])} $</b></div>
  <div><span>Kerze ±</span><b>${pc(ch)}</b></div><div><span>Open / Close</span><b>${f(k[1])} / ${f(k[4])}</b></div><div><span>Hoch / Tief</span><b>${f(k[2])} / ${f(k[3])}</b></div><div><span>Volumen</span><b>${num(k[5],0)}</b></div>`}
function chZeichnen(){const cv=$("ch-cv"),K=CH.kerzen;if(!cv)return;const dpr=window.devicePixelRatio||1,W=cv.clientWidth,H=cv.clientHeight;if(!W)return;
  cv.width=W*dpr;cv.height=H*dpr;const g=cv.getContext("2d");g.setTransform(dpr,0,0,dpr,0,0);g.clearRect(0,0,W,H);
  const cs=getComputedStyle(document.documentElement),UP=cs.getPropertyValue("--ok").trim()||"#16a34a",DN=cs.getPropertyValue("--bad").trim()||"#dc2626",MU=cs.getPropertyValue("--mu").trim()||"#888",BD=cs.getPropertyValue("--bd").trim()||"#ddd",TX=cs.getPropertyValue("--tx").trim()||"#000";
  if(!K.length){g.fillStyle=MU;g.font="14px system-ui";g.fillText("Lade …",12,24);return}
  const rsiAn=$("ch-rsi").checked,R=48,B=20,rsiH=rsiAn?Math.round(H*0.2):0,pl=6,pr=R,pt=6,pb=H-B-rsiH,PW=W-pl-pr;
  const i0=Math.round(CH.von),i1=Math.min(K.length,i0+CH.n),n=i1-i0,cw=PW/n,xm=i=>pl+(i-i0+0.5)*cw;
  let lo=Infinity,hi=-Infinity;for(let i=i0;i<i1;i++){lo=Math.min(lo,K[i][3]);hi=Math.max(hi,K[i][2]);if($("ch-bb").checked&&CH.ind.bu[i]!=null){hi=Math.max(hi,CH.ind.bu[i]);lo=Math.min(lo,CH.ind.bl[i])}}
  const pad=(hi-lo)*0.06||hi*0.01;lo-=pad;hi+=pad;const y=v=>pt+(pb-pt)*(1-(v-lo)/(hi-lo)),fp=v=>num(v,v>=10?2:(v>=1?3:6));
  g.font="11px system-ui";g.textBaseline="middle";g.lineWidth=1;
  for(let k=0;k<=5;k++){const v=lo+(hi-lo)*k/5,yy=y(v);g.strokeStyle=BD;g.beginPath();g.moveTo(pl,yy);g.lineTo(W-pr,yy);g.stroke();g.fillStyle=MU;g.textAlign="left";g.fillText(fp(v),W-pr+4,yy)}
  g.textAlign="center";const iv=$("ch-iv").value,step=Math.max(1,Math.round(n/5));
  for(let i=i0+Math.floor(step/2);i<i1;i+=step){const d=new Date(K[i][0]);g.fillStyle=MU;g.fillText(iv==="1d"?d.toLocaleDateString("de-DE",{day:"2-digit",month:"2-digit"}):d.toLocaleString("de-DE",{day:"2-digit",month:"2-digit",hour:"2-digit",minute:"2-digit"}),xm(i),H-rsiH-B/2)}
  if($("ch-vol").checked){let vm=0;for(let i=i0;i<i1;i++)vm=Math.max(vm,K[i][5]);for(let i=i0;i<i1;i++){const h=(pb-pt)*0.16*K[i][5]/(vm||1);g.fillStyle=(K[i][4]>=K[i][1]?UP:DN)+"55";g.fillRect(xm(i)-cw*0.35,pb-h,cw*0.7,h)}}
  const lin=(arr,col,w)=>{g.strokeStyle=col;g.lineWidth=w||1.4;g.beginPath();let on=false;for(let i=i0;i<i1;i++){if(arr[i]==null){on=false;continue}const xx=xm(i),yy=y(arr[i]);if(!on){g.moveTo(xx,yy);on=true}else g.lineTo(xx,yy)}g.stroke()};
  if($("ch-bb").checked){g.fillStyle="#6b728018";g.beginPath();let s=false;for(let i=i0;i<i1;i++){if(CH.ind.bu[i]==null)continue;const xx=xm(i);s?g.lineTo(xx,y(CH.ind.bu[i])):(g.moveTo(xx,y(CH.ind.bu[i])),s=true)}for(let i=i1-1;i>=i0;i--){if(CH.ind.bl[i]==null)continue;g.lineTo(xm(i),y(CH.ind.bl[i]))}g.fill();lin(CH.ind.bu,"#6b7280",1);lin(CH.ind.bl,"#6b7280",1);lin(CH.ind.bm,"#6b728099",1)}
  if($("ch-typ").value==="l"){lin(K.map(k=>k[4]),TX,1.8)}else{for(let i=i0;i<i1;i++){const k=K[i],c=k[4]>=k[1]?UP:DN,xx=xm(i);g.strokeStyle=c;g.fillStyle=c;g.lineWidth=1;g.beginPath();g.moveTo(xx,y(k[2]));g.lineTo(xx,y(k[3]));g.stroke();
    const t=y(Math.max(k[1],k[4])),h=Math.max(1,Math.abs(y(k[1])-y(k[4])));g.fillRect(xx-cw*0.35,t,Math.max(1,cw*0.7),h)}}
  if($("ch-ema").checked){lin(CH.ind.e20,"#d97706");lin(CH.ind.e50,"#9333ea")}
  if($("ch-mk").checked&&CH.marker.length){const ims=IVMS[iv];CH.marker.forEach(m=>{const tm=m.t*1000;let j=-1;for(let i=i0;i<i1;i++)if(K[i][0]<=tm&&tm<K[i][0]+ims)j=i;if(j<0)return;
    const kauf=m.aktion.startsWith("KAUF")||m.aktion.startsWith("HEDGE AUF"),liq=m.aktion.startsWith("LIQ"),xx=xm(j),yy=y(m.preis||K[j][4]);g.fillStyle=liq?"#000":(kauf?UP:DN);g.beginPath();
    if(liq){g.arc(xx,yy,6,0,7);g.fill();g.fillStyle="#fff";g.textAlign="center";g.fillText("L",xx,yy)}else if(kauf){g.moveTo(xx,yy-2);g.lineTo(xx-6,yy+10);g.lineTo(xx+6,yy+10);g.fill()}else{g.moveTo(xx,yy+2);g.lineTo(xx-6,yy-10);g.lineTo(xx+6,yy-10);g.fill()}})}
  const last=K[K.length-1],lp=CH.live||last[4],yl=y(lp);if(yl>pt&&yl<pb){const c=last[4]>=last[1]?UP:DN;g.setLineDash([4,3]);g.strokeStyle=c;g.beginPath();g.moveTo(pl,yl);g.lineTo(W-pr,yl);g.stroke();g.setLineDash([]);g.fillStyle=c;g.fillRect(W-pr,yl-9,pr,18);g.fillStyle="#fff";g.textAlign="left";g.fillText(fp(lp),W-pr+4,yl)}
  if(rsiAn){const top=H-rsiH,ry=v=>top+4+(rsiH-B/2-4)*(1-v/100);g.strokeStyle=BD;[30,70].forEach(v=>{g.beginPath();g.moveTo(pl,ry(v));g.lineTo(W-pr,ry(v));g.stroke();g.fillStyle=MU;g.textAlign="left";g.fillText(v,W-pr+4,ry(v))});
    g.strokeStyle="#2563eb";g.lineWidth=1.4;g.beginPath();let on=false;for(let i=i0;i<i1;i++){const v=CH.ind.rsi[i];if(v==null){on=false;continue}on?g.lineTo(xm(i),ry(v)):(g.moveTo(xm(i),ry(v)),on=true)}g.stroke();g.fillStyle=MU;g.textAlign="left";g.fillText("RSI 14",pl+4,top+10)}
  const h=CH.hover;if(h&&h.x>=pl&&h.x<=W-pr&&h.y>=pt&&h.y<=pb){const i=Math.max(i0,Math.min(i1-1,i0+Math.floor((h.x-pl)/cw)));g.setLineDash([3,3]);g.strokeStyle=MU;g.lineWidth=1;g.beginPath();g.moveTo(xm(i),pt);g.lineTo(xm(i),pb);g.moveTo(pl,h.y);g.lineTo(W-pr,h.y);g.stroke();g.setLineDash([]);
    g.fillStyle=TX;g.fillRect(W-pr,h.y-9,pr,18);g.fillStyle=cs.getPropertyValue("--c").trim()||"#fff";g.textAlign="left";g.fillText(fp(lo+(hi-lo)*(1-(h.y-pt)/(pb-pt))),W-pr+4,h.y);chKopf(i)}else chKopf(null)}
function chPtr(){const cv=$("ch-cv");if(cv.dataset.ok)return;cv.dataset.ok=1;
  const pos=e=>{const r=cv.getBoundingClientRect();return{x:e.clientX-r.left,y:e.clientY-r.top}};
  cv.addEventListener("pointerdown",e=>{cv.setPointerCapture(e.pointerId);CH.ptr.set(e.pointerId,pos(e));if(CH.ptr.size===1)CH.drag={x:pos(e).x,von:CH.von};else{const p=[...CH.ptr.values()];CH.pinch=Math.hypot(p[0].x-p[1].x,p[0].y-p[1].y)}});
  cv.addEventListener("pointermove",e=>{const p=pos(e);if(CH.ptr.has(e.pointerId))CH.ptr.set(e.pointerId,p);
    if(CH.ptr.size===2){const q=[...CH.ptr.values()],d=Math.hypot(q[0].x-q[1].x,q[0].y-q[1].y);if(CH.pinch>0&&d>0){chZoom(d/CH.pinch,0.5);}CH.pinch=d;return}
    if(CH.drag&&CH.ptr.size===1){const L=CH.kerzen.length,cw=(cv.clientWidth-54)/CH.n;CH.von=Math.max(0,Math.min(L-CH.n,CH.drag.von-(p.x-CH.drag.x)/cw));CH.amEnde=CH.von+CH.n>=L-0.5;CH.hover=null}else CH.hover=p;chZeichnen()});
  const ende=e=>{CH.ptr.delete(e.pointerId);CH.drag=null;CH.pinch=0;if(e.pointerType!=="mouse")CH.hover=null;chZeichnen()};
  cv.addEventListener("pointerup",ende);cv.addEventListener("pointercancel",ende);cv.addEventListener("pointerleave",()=>{CH.hover=null;chZeichnen()});
  cv.addEventListener("wheel",e=>{e.preventDefault();const p=pos(e);chZoom(e.deltaY<0?1.15:1/1.15,Math.max(0,Math.min(1,(p.x-6)/(cv.clientWidth-54))))},{passive:false});
  window.addEventListener("resize",()=>{if(AKT==="charts")chZeichnen()})}
const pn=n=>n==null?"–":`<span class="${n>=0?"g":"r"}">${n>=0?"+":"−"}${usd(Math.abs(n))}</span>`;
async function pnlLaden(){const inv=MODUL==="investing";const s=await api(inv?"/api/investing":"/api/testing");
  if(!s.vorhanden||!s.pnl){$("pnl-out").innerHTML=`<div class="card">${inv?"Es ist noch keine Einzahlung gebucht. Unter „Plan &amp; Einzahlung“ kannst du eine buchen.":"Der Live-Test ist noch nicht gestartet."}</div>`;return}
  const P=s.pnl,Z=[...P.zeilen].sort((a,b)=>b.pnl_usd-a.pnl_usd),col={};P.zeilen.forEach((z,i)=>col[z.name]=FARBEN[i%FARBEN.length]);
  let kopf="";
  if(P.gesamt){const g=P.gesamt;kopf=`<div class="card"><b>Gesamt</b> <span class="mu">alle Konten zusammen, Einzahlungen sind herausgerechnet</span><div class="k" style="margin-top:8px">
    <div><span>Gewinn/Verlust</span><b>${pn(g.pnl_usd)}</b></div><div><span>in Prozent</span><b>${pc(g.pnl_pct)}</b></div>
    <div><span>Letzte 24 Std.</span><b>${pn(g.h24)}</b></div><div><span>Letzte 7 Tage</span><b>${pn(g.d7)}</b></div>
    <div><span>Eingezahlt</span><b>${usd(g.einsatz)}</b></div><div><span>Aktueller Wert</span><b>${usd(g.wert)}</b></div>
    <div><span>Realisiert</span><b>${pn(g.real)}</b></div><div><span>Gebühren bisher</span><b>${usd(g.gebuehren)}</b></div></div></div>`}
  else{const b=Z[0],w=Z[Z.length-1];kopf=`<div class="card"><b>Testlauf</b> <span class="mu">${usd(s.start_kapital)} Startkapital je Strategie, seit ${num(s.tage,1)} Tagen</span><div class="k" style="margin-top:8px">
    <div><span>Beste Strategie</span><b>${esc(b.name)}<br>${pn(b.pnl_usd)}</b></div><div><span>Schwächste</span><b>${esc(w.name)}<br>${pn(w.pnl_usd)}</b></div></div></div>`}
  const rows=Z.map(z=>`<tr><td style="color:${col[z.name]}"><b>● ${esc(z.name)}</b></td><td>${pn(z.pnl_usd)}</td><td>${pc(z.pnl_pct)}</td><td>${pn(z.h24)}</td><td>${pn(z.d7)}</td><td>${pn(z.real)}</td><td>${pn(z.offen)}</td><td>${z.geschlossen?`${z.siege}/${z.geschlossen} (${num(z.siege/z.geschlossen*100,0)} %)`:"–"}</td><td>${usd(z.gebuehren)}</td></tr>`).join("");
  const ks=Object.keys(P.kurven),N=P.x.length;let chart='<p class="mu">Die Kurve füllt sich alle 5 Minuten.</p>';
  if(N>=2){const all=ks.flatMap(k=>P.kurven[k]).filter(v=>v!=null).concat([0]),lo=Math.min(...all),hi=Math.max(...all),sp=(hi-lo)||1,y0=10+190*(1-(0-lo)/sp);
    const line=(y,c,w)=>`<polyline fill="none" stroke="${c}" stroke-width="${w}" points="${y.map((v,i)=>v==null?"":(40+350*i/(N-1)).toFixed(1)+","+(10+190*(1-(v-lo)/sp)).toFixed(1)).join(" ")}"/>`;
    chart=`<svg viewBox="0 0 400 220" style="width:100%"><text x="2" y="14" font-size="8" fill="gray">${usd(hi)}</text><text x="2" y="200" font-size="8" fill="gray">${usd(lo)}</text><line x1="40" x2="390" y1="${y0.toFixed(1)}" y2="${y0.toFixed(1)}" stroke="gray" stroke-dasharray="3 3" stroke-width="0.7"/>${ks.map(k=>line(P.kurven[k],k==="Gesamt"?"#111827":col[k],k==="Gesamt"?2.6:1.6)).join("")}<text x="40" y="215" font-size="9" fill="gray">${zt(P.x[0])}</text><text x="390" y="215" font-size="9" fill="gray" text-anchor="end">${zt(P.x[N-1])}</text></svg><div class="mu">${ks.map(k=>`<span style="color:${k==="Gesamt"?"#111827":col[k]}">● ${esc(k)}</span>`).join(" · ")}</div>`}
  const T=(s.trades||[]).filter(t=>t.pnl!=null);
  const tr=T.length?`<table><tr><th>Zeit</th><th>Strategie</th><th>Aktion</th><th>Wert</th><th>Ergebnis</th></tr>${T.map(t=>`<tr><td>${zt(t.t)}</td><td>${esc(t.konto)}</td><td>${esc(t.aktion)}</td><td>${esc(t.coin)}</td><td>${pn(t.pnl)}</td></tr>`).join("")}</table>`:'<p class="mu">Noch keine geschlossene Position seit dem PnL-Update.</p>';
  const ar=(P.archiv||[]).length?`<div class="card"><b>Frühere Testläufe</b> <span class="mu">Stände, die vor einem Neustart gesichert wurden</span>${P.archiv.map(a=>`<details style="margin-top:6px"><summary>${new Date(a.beendet*1000).toLocaleDateString("de-DE")} · ${num(a.tage,1)} Tage · Start ${usd(a.start_kapital)}</summary><table><tr><th>Strategie</th><th>Wert</th><th>Gewinn/Verlust</th><th>±</th><th>Gebühren</th></tr>${a.zeilen.map(z=>`<tr><td>${esc(z.name)}</td><td>${usd(z.wert)}</td><td>${pn(z.pnl_usd)}</td><td>${pc(z.pnl_pct)}</td><td>${usd(z.gebuehren)}</td></tr>`).join("")}</table></details>`).join("")}</div>`:"";
  $("pnl-out").innerHTML=`${kopf}<div class="card"><b>Gewinn und Verlust je Strategie</b><div style="overflow-x:auto"><table style="margin-top:8px"><tr><th>Strategie</th><th>Gesamt</th><th>±</th><th>24 Std.</th><th>7 Tage</th><th>Realisiert</th><th>Offen</th><th>Treffer</th><th>Gebühren</th></tr>${rows}</table></div>
    <p class="mu">„Gesamt“ ist der exakte Unterschied zwischen heutigem Wert und eingesetztem Geld (inklusive Gebühren und Funding). „Realisiert“ und „Offen“ zählen nur Positionen, die seit dem PnL-Update eröffnet wurden; ältere Positionen sind in „Gesamt“ trotzdem enthalten. „Treffer“ = gewonnene von geschlossenen Positionen.</p></div>
  <div class="card"><b>Verlauf</b> <span class="mu">Gewinn und Verlust in Dollar über die Zeit</span>${chart}</div>
  <div class="card"><b>Zuletzt geschlossene Positionen</b>${tr}</div>${ar}`}
async function lvLaden(){lvZeigen(await api("/api/testing"))}
let ZT=null;function zielSpeichern(){clearTimeout(ZT);ZT=setTimeout(()=>api("/api/einstellungen",{tagesziel_usd:$("lv-ziel").value||0}).catch(()=>{}),600);if(window.LVS)lvZeigen(window.LVS)}
function lvZeigen(s){window.LVS=s;const zl=+$("lv-ziel").value||0,kap=+$("lv-kap").value||(s.start_kapital||0);
  $("lv-zielinfo").innerHTML=zl>0&&kap>0?`Für ${usd(zl)} pro Tag auf ${usd(kap)} Kapital brauchst du ${num(zl/kap*100,2)} % pro Tag, das sind etwa ${num(zl*365/kap*100,0)} % pro Jahr (ohne Zinseszins). Mit der Tabelle unten siehst du, was die Strategien im Live-Test tatsächlich pro Tag gebracht haben.`:"";
  $("lv-preise").innerHTML=Object.entries(s.preise).map(([c,p])=>`<div><span>${esc(c)} live</span><b>${p?usd(p):"–"}</b></div>`).join("")+`<div><span>Kurs-Alter</span><b>${s.preise_alter==null?"–":s.preise_alter+" s"}</b></div>`;
  $("lv-status").innerHTML=(s.fehler?`<span class="r">${esc(s.fehler)}</span><br>`:"")+(s.text?`⏳ ${esc(s.text)}<br>`:"")+(!s.vorhanden?"Noch nicht gestartet. Lege ein Startkapital fest und klicke Start.":
    `${s.laeuft?'<b class="g">● läuft</b>':'<b class="r">■ gestoppt</b>'} · seit ${num(s.tage,1)} Tagen · letzter Tagesschritt: ${esc(s.letzter_tag||"steht noch aus (erster Lauf lädt Daten)")} · ${esc(s.kostenmodell)} · Werte: ${esc(s.coins.join(", "))}`);
  if(!s.vorhanden){$("lv-out").innerHTML="";return}
  const Z=[...s.zeilen].sort((a,b)=>b.wert-a.wert);
  const col={};s.zeilen.forEach((z,i)=>col[z.name]=FARBEN[i%FARBEN.length]);
  const rows=Z.map(z=>`<tr><td style="color:${col[z.name]}"><b>● ${esc(z.name)}</b></td><td><b>${usd(z.wert)}</b></td><td>${pc(z.pnl)}</td><td>${s.tage>=1?`<span class="${(z.wert-s.start_kapital)/s.tage>=0?"g":"r"}">${usd((z.wert-s.start_kapital)/s.tage)}</span>${zl>0&&(z.wert-s.start_kapital)/s.tage>=zl?" ✔":""}`:"–"}</td><td>${esc(z.signal)}</td><td>${esc(z.pos)}</td><td>${z.trades}</td><td>${z.liquidiert?`<b class="r">${z.liquidiert}</b>`:"0"}</td><td>${usd(z.gebuehren)}</td></tr>`).join("");
  let chart='<p class="mu">Der Verlauf füllt sich alle 5 Minuten, sobald der erste Tagesschritt gelaufen ist.</p>';
  const ks=Object.keys(s.kurven),N=s.x.length;
  if(N>=2){const all=ks.flatMap(k=>s.kurven[k]).filter(v=>v!=null),lo=Math.min(...all),hi=Math.max(...all),sp=(hi-lo)||1;
    const line=(y,c)=>`<polyline fill="none" stroke="${c}" stroke-width="1.8" points="${y.map((v,i)=>v==null?"":(40+350*i/(N-1)).toFixed(1)+","+(10+190*(1-(v-lo)/sp)).toFixed(1)).join(" ")}"/>`;
    chart=`<svg viewBox="0 0 400 220" style="width:100%"><text x="2" y="14" font-size="8" fill="gray">${usd(hi)}</text><text x="2" y="200" font-size="8" fill="gray">${usd(lo)}</text>${ks.map(k=>line(s.kurven[k],col[k])).join("")}<text x="40" y="215" font-size="9" fill="gray">${zt(s.x[0])}</text><text x="390" y="215" font-size="9" fill="gray" text-anchor="end">${zt(s.x[N-1])}</text></svg><div class="mu">${ks.map(k=>`<span style="color:${col[k]};margin-right:12px">● ${esc(k)}</span>`).join("")}</div>`}
  const tr=s.trades.length?`<table><tr><th>Zeit</th><th>Strategie</th><th>Aktion</th><th>Wert</th><th>Betrag</th><th>Kurs</th></tr>${s.trades.map(t=>`<tr><td>${zt(t.t)}</td><td>${esc(t.konto)}</td><td>${esc(t.aktion)}</td><td>${esc(t.coin)}</td><td>${usd(t.usd)}</td><td>${num(t.preis,2)}</td></tr>`).join("")}</table>`:'<p class="mu">Noch keine Trades.</p>';
  $("lv-out").innerHTML=`<div class="card"><b>Alle Strategien parallel</b> <span class="mu">Startkapital je ${usd(s.start_kapital)} · "Signal heute" = Werte, die die Regel aktuell halten will</span><table style="margin-top:8px"><tr><th>Strategie</th><th>Wert</th><th>±</th><th>Ø pro Tag</th><th>Signal heute</th><th>Positionen</th><th>Trades</th><th>Liquid.</th><th>Gebühren</th></tr>${rows}</table></div>
  <div class="card"><b>Kapitalverlauf</b>${chart}</div><div class="card"><b>Letzte Trades</b>${tr}</div>`}
async function lvAktion(pfad,body){try{await api(pfad,body||{});await lvLaden()}catch(e){$("lv-status").innerHTML=`<span class="r">${esc(e.message)}</span>`}}
function lvStart(){lvAktion("/api/testing/start",{kapital:$("lv-kap").value})}
function lvStop(){lvAktion("/api/testing/stop")}
function lvReset(){if(confirm("Alle virtuellen Konten neu starten? Der bisherige Stand wird vorher im PnL-Archiv gespeichert."))lvAktion("/api/testing/reset",{kapital:$("lv-kap").value})}
let IV=null;
async function ivLaden(){const c=await api("/api/einstellungen");IV=await api("/api/investing");
  if(!$("iv-monat").value)$("iv-monat").value=c.invest_monatlich_usd||"";
  $("iv-cap").value=c.invest_max_pro_strategie_prozent;$("iv-fcap").value=c.invest_funding_max_prozent;$("iv-tage").value=c.invest_min_live_tage;$("iv-hebel").value=c.invest_hebel||1;$("iv-ohne").checked=!!c.invest_hebel_ohne_freigabe;hebelAnz("iv-hebel","iv-hv","iv-hw");
  ivZeigen()}
function ivZeigen(){const s=IV;if(!s)return;
  const tag=864e2*1000,n=Date.now();
  const kopf=s.vorhanden?`<div class="k"><div><span>Eingezahlt</span><b>${usd(s.eingezahlt)}</b></div><div><span>Aktueller Wert</span><b>${usd(s.wert)}</b></div><div><span>Ergebnis</span><b>${pc((s.wert/s.eingezahlt-1)*100)}</b></div>
    <div><span>Letzte Einzahlung</span><b>${s.letzte_einzahlung?new Date(s.letzte_einzahlung*1000).toLocaleDateString("de-DE"):"–"}</b></div>
    <div><span>Nächste fällig</span><b>${s.letzte_einzahlung?(()=>{const f=new Date(s.letzte_einzahlung*1000);f.setMonth(f.getMonth()+1);return (f.getTime()<=n?'<span class="r">fällig · ':"")+f.toLocaleDateString("de-DE")+(f.getTime()<=n?"</span>":"")})():"jetzt"}</b></div></div>`:'<p class="mu">Noch keine Einzahlung gebucht.</p>';
  $("iv-kopf").innerHTML=kopf+(s.fehler?`<p class="r">${esc(s.fehler)}</p>`:"")+(s.text?`<p class="mu">⏳ ${esc(s.text)}</p>`:"");
  ivTabelle();ivAuftraege()}
function ivTabelle(){const s=IV;if(!s)return;const b=+$("iv-monat").value||0,res=s.reserve||0,ges=b+res;
  const warn=s.labor_vorhanden?"":`<div class="card warn"><b>Noch kein Labor-Ergebnis</b><p class="mu">Wechsle zu Testing → Strategie-Labor und berechne den Vergleich. Bis dahin bleibt jede Einzahlung als Cash liegen.</p></div>`;
  const rows=s.plan.map(d=>`<tr><td><b>${esc(d.name)}</b></td><td>${d.cagr==null?"–":pc(d.cagr)}</td><td>${d.live_tage==null||d.live_tage<1?"noch zu kurz":num(d.live_tage,0)+" Tage: "+pc(d.live_pnl)}</td>
    <td class="${d.ok?"g":"r"}">${d.ok?"freigegeben":"gesperrt"}<div class="mu">${d.gruende.map(esc).join("<br>")}</div></td><td>${d.id==="fund"?"–":(d.hebel_wunsch>1?`<b>${num(d.hebel,0)}x</b> <span class="mu">(gewünscht ${num(d.hebel_wunsch,0)}x)</span>`:"1x")}<div class="mu">${esc(d.hebel_hinweis||"")}</div></td><td><b>${num(d.gewicht*100)} %</b></td><td>${usd(ges*d.gewicht)}</td></tr>`).join("");
  $("iv-plan").innerHTML=warn+`<div class="card"><b>Freigabe und Aufteilung</b><table style="margin-top:8px"><tr><th>Strategie</th><th>Backtest p. a.</th><th>Live-Test</th><th>Status</th><th>Hebel</th><th>Anteil</th><th>Betrag bei dieser Einzahlung</th></tr>${rows}
    <tr><td><b>Cash (nicht verteilt)</b></td><td></td><td></td><td class="mu">Rest durch Obergrenzen oder keine Freigabe</td><td></td><td><b>${num(s.cash_anteil)} %</b></td><td>${usd(ges*s.cash_anteil/100)}</td></tr></table>${res>0?`<p class="mu">Enthält ${usd(res)} Cash aus früheren Einzahlungen.</p>`:""}</div>`}
function ivAuftraege(){const s=IV;if(!s)return;
  if(!s.vorhanden){$("iv-auftr").innerHTML='<div class="card mu">Noch keine Einzahlung gebucht. Buche sie unter "Plan &amp; Einzahlung".</div>';return}
  const a=s.auftraege,sum=a.reduce((x,y)=>x+(y.gebuehr_phantom||0),0);
  const liste=a.length?`<table>${a.map(x=>`<tr><td>${esc(x.text)}</td><td class="mu">Gebühr ca. ${usd(x.gebuehr)}</td><td><button class="btn" onclick="ivBest('${esc(x.id)}')">Ausgeführt ✓</button></td></tr>`).join("")}</table>
    <div class="row"><button class="btn p" onclick="ivBest('')">Alle als ausgeführt bestätigen</button></div>${Object.keys(s.ziel_hebel||{}).length?'<p class="mu"><b>Hebel-Positionen:</b> Eröffne sie als Perp-Long auf Hyperliquid mit isoliertem Margin und stelle den Hebel dort pro Coin ein. Verschiedene Strategien auf demselben Coin sind an der Börse eine einzige Position; der angegebene Liquidationspreis ist der nächstgelegene. Eine Liquidation passiert an der Börse automatisch und sofort, auch wenn dieses Programm gerade nicht läuft.</p>':""}<p class="mu">Gebühren geschätzt nach dem Modell "${esc(s.kostenmodell)}". Würdest du die Käufe/Verkäufe als Phantom In-App-Swap machen, wären es ca. ${usd(sum)} (0,85 %).</p>`:'<p class="g"><b>Alles erledigt.</b> Dein Bestand entspricht dem Ziel.</p>';
  const ziel=Object.entries(s.ziel).map(([c,v])=>`<tr><td>${esc(c)}</td><td>${num(v.einheiten,5)}</td><td>${usd(v.usd)}</td><td>${s.ist[c]?num(s.ist[c].einheiten,5):"0"}</td></tr>`).join("")
    +Object.entries(s.ziel_hebel||{}).map(([c,v])=>`<tr><td>${esc(c)} <b>Perp-Long ${num(v.L,0)}x</b><div class="mu">Einsatz ${usd(v.margin)} · Liquidation ab ca. ${num(v.liq,2)} $</div></td><td>${num(v.einheiten,5)}</td><td>${usd(v.usd)}</td><td>${(s.ist_hebel||{})[c]?num(s.ist_hebel[c].einheiten,5):"0"}</td></tr>`).join("");
  const kt=s.konten.map(k=>`<tr><td><b>${esc(k.name)}</b></td><td>${usd(k.eingezahlt)}</td><td>${usd(k.wert)}</td><td>${pc(k.pnl)}</td><td>${esc(k.pos)}</td></tr>`).join("");
  const ez=s.einzahlungen.map(e=>`<tr><td>${new Date(e.t*1000).toLocaleDateString("de-DE")}</td><td>${usd(e.betrag)}</td><td class="mu">${Object.entries(e.verteilt).map(([k,v])=>esc(k)+" "+usd(v)).join(" · ")||"alles Cash"}</td></tr>`).join("");
  $("iv-auftr").innerHTML=`<div class="card"><b>Offene Aufträge für Phantom</b><p class="mu">Führe diese selbst aus und bestätige danach. Der Bot sieht dein Phantom-Guthaben nicht und geht davon aus, dass du genau das ausgeführt hast. Das Geld bleibt bei dir.</p>${liste}</div>
  <div class="card"><b>Ziel-Bestand</b> <span class="mu">(Summe aller Strategien)</span><table><tr><th>Wert</th><th>Ziel (Einheiten)</th><th>Ziel in USD</th><th>Dein bestätigter Bestand</th></tr>${ziel||'<tr><td colspan="4" class="mu">Aktuell nichts investiert, alles Cash.</td></tr>'}</table></div>
  <div class="card"><b>Konten je Strategie</b><table><tr><th>Strategie</th><th>Eingezahlt</th><th>Wert</th><th>±</th><th>Position</th></tr>${kt}</table></div>
  <div class="card"><b>Einzahlungen</b><table>${ez||'<tr><td class="mu">Keine</td></tr>'}</table></div>`}
async function ivEinzahlen(){const b=+$("iv-monat").value;if(!(b>0)){$("iv-msg").innerHTML='<span class="r">Bitte einen Betrag eingeben.</span>';return}
  if(!confirm(`${usd(b)} jetzt auf die freigegebenen Strategien verteilen? (Es wird nur gebucht, nichts gesendet.)`))return;
  try{const r=await api("/api/investing/einzahlen",{betrag:b});$("iv-msg").innerHTML=`<span class="g">Gebucht: ${Object.entries(r.verteilt).map(([k,v])=>esc(k)+" "+usd(v)).join(" · ")||"alles als Cash"}. Die Aufträge erscheinen unter "Positionen &amp; Aufträge" (nach wenigen Sekunden).</span>`;await ivLaden()}
  catch(e){$("iv-msg").innerHTML=`<span class="r">${esc(e.message)}</span>`}}
async function ivMonatSpeichern(){try{await api("/api/einstellungen",{invest_monatlich_usd:$("iv-monat").value||0});$("iv-msg").innerHTML='<span class="g">Monatsbetrag gemerkt.</span>'}catch(e){$("iv-msg").innerHTML=`<span class="r">${esc(e.message)}</span>`}}
async function ivRegeln(){try{await api("/api/einstellungen",{invest_max_pro_strategie_prozent:$("iv-cap").value,invest_funding_max_prozent:$("iv-fcap").value,invest_min_live_tage:$("iv-tage").value,invest_hebel:$("iv-hebel").value,invest_hebel_ohne_freigabe:$("iv-ohne").checked});$("iv-msg2").innerHTML='<span class="g">Gespeichert.</span>';await ivLaden()}catch(e){$("iv-msg2").innerHTML=`<span class="r">${esc(e.message)}</span>`}}
async function hgSpeichern(){try{await api("/api/einstellungen",{hintergrund:$("hg").checked});$("msg5").innerHTML='<span class="g">Gespeichert.</span>'}catch(e){$("msg5").innerHTML=`<span class="r">${esc(e.message)}</span>`}}
async function beenden(){if(!confirm("Programm beenden? Der Live-Test pausiert, bis du es wieder startest."))return;try{await api("/api/beenden",{})}catch(e){}document.body.innerHTML='<main><div class="card"><b>Programm beendet.</b><p class="mu">Du kannst dieses Fenster schließen. Zum Weitermachen startest du das Programm wieder.</p></div></main>'}
async function ivBest(id){try{await api("/api/investing/bestaetigen",{id:id});await ivLaden()}catch(e){alert(e.message)}}
setInterval(()=>{if(document.hidden)return;if(AKT==="live")lvLaden().catch(()=>{});if(AKT==="charts")chLaden(false);if(AKT==="pnl")pnlLaden().catch(()=>{});if(AKT==="plan"||AKT==="auftraege")ivLaden().catch(()=>{})},8000);
kapital();setInterval(kapital,60000);
setInterval(()=>fetch("/api/ping").catch(()=>{}),15000);fetch("/api/ping");
setModul(MODUL);
if(SERVER){$("prog").innerHTML='<b>Server</b><p class="mu">Der Bot läuft auf deinem Server rund um die Uhr, auch wenn dieses Fenster zu ist. Der Stand wird laufend gespeichert.</p><div class="row"><button class="btn" onclick="abmelden()">Abmelden</button><button class="btn" onclick="aktualisieren()">Auf neue Version aktualisieren</button></div><div id="msg6" class="mu"></div>'}
async function aktualisieren(){$("msg6").textContent="Prüfe auf neue Version …";try{const r=await api("/api/update",{});$("msg6").innerHTML='<span class="g">'+esc(r.text)+'</span>'}catch(e){$("msg6").innerHTML='<span class="r">'+esc(e.message)+'</span>'}}
async function abmelden(){await fetch("/logout",{method:"POST"});location.href="/login"}
</script></body></html>
"""


def start_server():
    """Server-Modus: kein Fenster, lauscht nur lokal (Caddy davor liefert HTTPS), laeuft rund um die Uhr."""
    global TOKEN
    z = lade_zugang()
    if z and z.get("token"):
        TOKEN = z["token"]
    server = ThreadingHTTPServer(("127.0.0.1", PORT), Handler)
    print(f"Server-Modus: Dashboard auf 127.0.0.1:{PORT} (Passwort: {'gesetzt' if z else 'noch nicht gesetzt'})", flush=True)
    ENGINE.start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("Beendet.")


def passwort_per_konsole():
    import getpass
    pw = getpass.getpass("Neues Passwort (mindestens 10 Zeichen): ")
    if pw != getpass.getpass("Noch einmal: "):
        raise SystemExit("Die Eingaben sind nicht gleich.")
    setze_passwort(pw)
    print("Passwort gesetzt. Alle alten Anmeldungen sind abgemeldet. Bitte den Dienst neu starten: sudo systemctl restart tradingbot")


def start():
    if SERVER:
        return start_server()
    adresse = f"http://127.0.0.1:{PORT}"
    try:
        server = ThreadingHTTPServer(("127.0.0.1", PORT), Handler)
    except OSError:
        oeffne_fenster(adresse)
        raise SystemExit("Das Dashboard läuft schon, das Fenster wurde geöffnet.")
    print(f"Dashboard läuft: {adresse}   (Beenden: Fenster schließen oder Strg+C)")
    ENGINE.start()
    threading.Timer(1, lambda: oeffne_fenster(adresse)).start()
    threading.Thread(target=wache, daemon=True).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("Beendet.")


if __name__ == "__main__":
    try:
        if "--passwort" in sys.argv:
            raise SystemExit(passwort_per_konsole())
        start()
    except SystemExit:
        raise
    except Exception:
        import traceback
        (bot.ORDNER / "fehler.txt").write_text(traceback.format_exc(), encoding="utf-8")
        raise
