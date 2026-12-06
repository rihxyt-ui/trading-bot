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
    "invest_min_live_tage": (int, 0, 365)}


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

<section class="sec" id="s-live">
  <div class="card"><b>Live-Test: alle Strategien gleichzeitig</b>
    <p class="mu">Jede Strategie bekommt ihr eigenes virtuelles Konto mit demselben Startkapital und handelt mit Live-Kursen von Hyperliquid. Entschieden wird einmal täglich nach Tagesschluss (UTC), die Kurse unten aktualisieren sich alle 15 Sekunden. Läuft, solange dieses Programm offen ist; beim nächsten Start geht es weiter.</p>
    <div class="k" id="lv-preise"></div>
    <div class="f"><div><label>Startkapital pro Strategie (virtuell, USD)</label><input id="lv-kap" type="number" min="1" step="100"></div></div>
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
const tabs=[["live","Live-Test","testing"],["labor","Strategie-Labor","testing"],["uebersicht","ETF-Bot (Alpaca)","testing"],["risiko","ETF Einsatz &amp; Risiko","testing"],["signale","ETF Signale","testing"],["backtest","ETF Backtest","testing"],["plan","Plan &amp; Einzahlung","investing"],["auftraege","Positionen &amp; Aufträge","investing"],["einstellungen","Einstellungen","both"],["protokoll","Protokoll","both"]];
let MODUL="testing",AKT="live";try{MODUL=localStorage.getItem("modul")||"testing"}catch(e){}
function setModul(m){MODUL=m;try{localStorage.setItem("modul",m)}catch(e){}
  document.body.dataset.modul=m;
  $("b-text").textContent=m==="testing"?"🧪 TESTING · virtuelles Geld – hier kann nichts verloren gehen":"💼 INVESTING · echtes Geld – Aufträge führst du selbst in Phantom aus";
  $("m-testing").classList.toggle("on",m==="testing");$("m-investing").classList.toggle("on",m==="investing");
  $("nav").innerHTML=tabs.filter(t=>t[2]===m||t[2]==="both").map(t=>`<button id="b-${t[0]}" onclick="show('${t[0]}')">${t[1]}</button>`).join("");
  show(tabs.some(t=>t[0]===AKT&&(t[2]===m||t[2]==="both"))?AKT:(m==="testing"?"live":"plan"))}
function show(n){AKT=n;tabs.forEach(t=>{$("s-"+t[0]).classList.toggle("on",t[0]===n);const b=$("b-"+t[0]);if(b)b.classList.toggle("on",t[0]===n)});load(n);kapital()}
async function load(n){try{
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
  if(n==="live"){const c=await api("/api/einstellungen");if(!$("lv-kap").value)$("lv-kap").value=c.kapital_usd>0?c.kapital_usd:10000;await lvLaden()}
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
  <div class="card"><b>Kapitalverlauf</b><svg viewBox="0 0 400 220" style="width:100%;margin-top:8px"><text x="2" y="14" font-size="8" fill="gray">${usd(Math.exp(hi))}</text><text x="2" y="200" font-size="8" fill="gray">${usd(Math.exp(lo))}</text>
  ${keys.map(k=>line(e.kurven[k],farbe[k])).join("")}<text x="40" y="215" font-size="9" fill="gray">${esc(e.x[0])}</text><text x="390" y="215" font-size="9" fill="gray" text-anchor="end">${esc(e.x[N-1])}</text></svg>
  <div class="mu">${keys.map(k=>`<span style="color:${farbe[k]};margin-right:12px">● ${esc(k)}</span>`).join("")}</div><p class="mu">Logarithmische Skala. Rechenmodell, keine Garantie, keine Anlageberatung.</p></div>`}
const FARBEN=["#6b7280","#2563eb","#16a34a","#d97706","#9333ea","#db2777","#0891b2","#dc2626"];
const zt=s=>new Date(s*1000).toLocaleString("de-DE",{day:"2-digit",month:"2-digit",hour:"2-digit",minute:"2-digit"});
async function lvLaden(){lvZeigen(await api("/api/testing"))}
function lvZeigen(s){
  $("lv-preise").innerHTML=Object.entries(s.preise).map(([c,p])=>`<div><span>${esc(c)} live</span><b>${p?usd(p):"–"}</b></div>`).join("")+`<div><span>Kurs-Alter</span><b>${s.preise_alter==null?"–":s.preise_alter+" s"}</b></div>`;
  $("lv-status").innerHTML=(s.fehler?`<span class="r">${esc(s.fehler)}</span><br>`:"")+(s.text?`⏳ ${esc(s.text)}<br>`:"")+(!s.vorhanden?"Noch nicht gestartet. Lege ein Startkapital fest und klicke Start.":
    `${s.laeuft?'<b class="g">● läuft</b>':'<b class="r">■ gestoppt</b>'} · seit ${num(s.tage,1)} Tagen · letzter Tagesschritt: ${esc(s.letzter_tag||"steht noch aus (erster Lauf lädt Daten)")} · ${esc(s.kostenmodell)} · Werte: ${esc(s.coins.join(", "))}`);
  if(!s.vorhanden){$("lv-out").innerHTML="";return}
  const Z=[...s.zeilen].sort((a,b)=>b.wert-a.wert);
  const col={};s.zeilen.forEach((z,i)=>col[z.name]=FARBEN[i%FARBEN.length]);
  const rows=Z.map(z=>`<tr><td style="color:${col[z.name]}"><b>● ${esc(z.name)}</b></td><td><b>${usd(z.wert)}</b></td><td>${pc(z.pnl)}</td><td>${esc(z.signal)}</td><td>${esc(z.pos)}</td><td>${z.trades}</td><td>${usd(z.gebuehren)}</td></tr>`).join("");
  let chart='<p class="mu">Der Verlauf füllt sich alle 5 Minuten, sobald der erste Tagesschritt gelaufen ist.</p>';
  const ks=Object.keys(s.kurven),N=s.x.length;
  if(N>=2){const all=ks.flatMap(k=>s.kurven[k]).filter(v=>v!=null),lo=Math.min(...all),hi=Math.max(...all),sp=(hi-lo)||1;
    const line=(y,c)=>`<polyline fill="none" stroke="${c}" stroke-width="1.8" points="${y.map((v,i)=>v==null?"":(40+350*i/(N-1)).toFixed(1)+","+(10+190*(1-(v-lo)/sp)).toFixed(1)).join(" ")}"/>`;
    chart=`<svg viewBox="0 0 400 220" style="width:100%"><text x="2" y="14" font-size="8" fill="gray">${usd(hi)}</text><text x="2" y="200" font-size="8" fill="gray">${usd(lo)}</text>${ks.map(k=>line(s.kurven[k],col[k])).join("")}<text x="40" y="215" font-size="9" fill="gray">${zt(s.x[0])}</text><text x="390" y="215" font-size="9" fill="gray" text-anchor="end">${zt(s.x[N-1])}</text></svg><div class="mu">${ks.map(k=>`<span style="color:${col[k]};margin-right:12px">● ${esc(k)}</span>`).join("")}</div>`}
  const tr=s.trades.length?`<table><tr><th>Zeit</th><th>Strategie</th><th>Aktion</th><th>Wert</th><th>Betrag</th><th>Kurs</th></tr>${s.trades.map(t=>`<tr><td>${zt(t.t)}</td><td>${esc(t.konto)}</td><td>${esc(t.aktion)}</td><td>${esc(t.coin)}</td><td>${usd(t.usd)}</td><td>${num(t.preis,2)}</td></tr>`).join("")}</table>`:'<p class="mu">Noch keine Trades.</p>';
  $("lv-out").innerHTML=`<div class="card"><b>Alle Strategien parallel</b> <span class="mu">Startkapital je ${usd(s.start_kapital)} · "Signal heute" = Werte, die die Regel aktuell halten will</span><table style="margin-top:8px"><tr><th>Strategie</th><th>Wert</th><th>±</th><th>Signal heute</th><th>Positionen</th><th>Trades</th><th>Gebühren</th></tr>${rows}</table></div>
  <div class="card"><b>Kapitalverlauf</b>${chart}</div><div class="card"><b>Letzte Trades</b>${tr}</div>`}
async function lvAktion(pfad,body){try{await api(pfad,body||{});await lvLaden()}catch(e){$("lv-status").innerHTML=`<span class="r">${esc(e.message)}</span>`}}
function lvStart(){lvAktion("/api/testing/start",{kapital:$("lv-kap").value})}
function lvStop(){lvAktion("/api/testing/stop")}
function lvReset(){if(confirm("Alle virtuellen Konten löschen und mit dem Startkapital neu beginnen?"))lvAktion("/api/testing/reset",{kapital:$("lv-kap").value})}
let IV=null;
async function ivLaden(){const c=await api("/api/einstellungen");IV=await api("/api/investing");
  if(!$("iv-monat").value)$("iv-monat").value=c.invest_monatlich_usd||"";
  $("iv-cap").value=c.invest_max_pro_strategie_prozent;$("iv-fcap").value=c.invest_funding_max_prozent;$("iv-tage").value=c.invest_min_live_tage;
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
    <td class="${d.ok?"g":"r"}">${d.ok?"freigegeben":"gesperrt"}<div class="mu">${d.gruende.map(esc).join("<br>")}</div></td><td><b>${num(d.gewicht*100)} %</b></td><td>${usd(ges*d.gewicht)}</td></tr>`).join("");
  $("iv-plan").innerHTML=warn+`<div class="card"><b>Freigabe und Aufteilung</b><table style="margin-top:8px"><tr><th>Strategie</th><th>Backtest p. a.</th><th>Live-Test</th><th>Status</th><th>Anteil</th><th>Betrag bei dieser Einzahlung</th></tr>${rows}
    <tr><td><b>Cash (nicht verteilt)</b></td><td></td><td></td><td class="mu">Rest durch Obergrenzen oder keine Freigabe</td><td><b>${num(s.cash_anteil)} %</b></td><td>${usd(ges*s.cash_anteil/100)}</td></tr></table>${res>0?`<p class="mu">Enthält ${usd(res)} Cash aus früheren Einzahlungen.</p>`:""}</div>`}
function ivAuftraege(){const s=IV;if(!s)return;
  if(!s.vorhanden){$("iv-auftr").innerHTML='<div class="card mu">Noch keine Einzahlung gebucht. Buche sie unter "Plan &amp; Einzahlung".</div>';return}
  const a=s.auftraege,sum=a.reduce((x,y)=>x+(y.gebuehr_phantom||0),0);
  const liste=a.length?`<table>${a.map(x=>`<tr><td>${esc(x.text)}</td><td class="mu">Gebühr ca. ${usd(x.gebuehr)}</td><td><button class="btn" onclick="ivBest('${esc(x.id)}')">Ausgeführt ✓</button></td></tr>`).join("")}</table>
    <div class="row"><button class="btn p" onclick="ivBest('')">Alle als ausgeführt bestätigen</button></div><p class="mu">Gebühren geschätzt nach dem Modell "${esc(s.kostenmodell)}". Würdest du die Käufe/Verkäufe als Phantom In-App-Swap machen, wären es ca. ${usd(sum)} (0,85 %).</p>`:'<p class="g"><b>Alles erledigt.</b> Dein Bestand entspricht dem Ziel.</p>';
  const ziel=Object.entries(s.ziel).map(([c,v])=>`<tr><td>${esc(c)}</td><td>${num(v.einheiten,5)}</td><td>${usd(v.usd)}</td><td>${s.ist[c]?num(s.ist[c].einheiten,5):"0"}</td></tr>`).join("");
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
async function ivRegeln(){try{await api("/api/einstellungen",{invest_max_pro_strategie_prozent:$("iv-cap").value,invest_funding_max_prozent:$("iv-fcap").value,invest_min_live_tage:$("iv-tage").value});$("iv-msg2").innerHTML='<span class="g">Gespeichert.</span>';await ivLaden()}catch(e){$("iv-msg2").innerHTML=`<span class="r">${esc(e.message)}</span>`}}
async function hgSpeichern(){try{await api("/api/einstellungen",{hintergrund:$("hg").checked});$("msg5").innerHTML='<span class="g">Gespeichert.</span>'}catch(e){$("msg5").innerHTML=`<span class="r">${esc(e.message)}</span>`}}
async function beenden(){if(!confirm("Programm beenden? Der Live-Test pausiert, bis du es wieder startest."))return;try{await api("/api/beenden",{})}catch(e){}document.body.innerHTML='<main><div class="card"><b>Programm beendet.</b><p class="mu">Du kannst dieses Fenster schließen. Zum Weitermachen startest du das Programm wieder.</p></div></main>'}
async function ivBest(id){try{await api("/api/investing/bestaetigen",{id:id});await ivLaden()}catch(e){alert(e.message)}}
setInterval(()=>{if(document.hidden)return;if(AKT==="live")lvLaden().catch(()=>{});if(AKT==="plan"||AKT==="auftraege")ivLaden().catch(()=>{})},8000);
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
