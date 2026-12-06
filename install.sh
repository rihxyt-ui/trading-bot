#!/bin/bash
# Trend-Bot: Installation auf einem Ubuntu-Server (22.04 oder 24.04).
# Aufruf:  curl -fsSL <ADRESSE>/install.sh | bash -s -- <ADRESSE>
# <ADRESSE> ist der Ordner mit deinen Dateien, z. B. https://raw.githubusercontent.com/DEINNAME/trading-bot/main
# Mehrfaches Ausfuehren ist ungefaehrlich: es aktualisiert nur das Programm, deine Daten bleiben.
set -euo pipefail

BASE="${1:-${BOT_QUELLE:-}}"
BASE="${BASE%/}"
if [ -z "$BASE" ]; then echo "FEHLER: Die Adresse der Dateien fehlt."; exit 1; fi
if [ "$(id -u)" -ne 0 ]; then echo "FEHLER: Bitte als root ausfuehren."; exit 1; fi

DIR=/opt/trading-bot
export DEBIAN_FRONTEND=noninteractive
echo "== 1/6 System vorbereiten"
apt-get update -y
apt-get install -y python3 python3-venv python3-pip curl gpg ca-certificates debian-keyring debian-archive-keyring apt-transport-https

echo "== 2/6 Benutzer und Ordner"
id tradingbot >/dev/null 2>&1 || useradd --system --home-dir "$DIR" --shell /usr/sbin/nologin tradingbot
mkdir -p "$DIR"

echo "== 3/6 Programmdateien laden"
TMP=$(mktemp -d)
for f in bot.py dashboard.py strategien.py engine.py; do
  curl -fsSL "$BASE/$f" -o "$TMP/$f"
  python3 -c "import sys; compile(open(sys.argv[1], encoding='utf-8').read(), sys.argv[1], 'exec')" "$TMP/$f"
done
for f in bot.py dashboard.py strategien.py engine.py; do mv "$TMP/$f" "$DIR/$f"; done
if [ ! -f "$DIR/einstellungen.json" ]; then
  curl -fsSL "$BASE/einstellungen.json" -o "$DIR/einstellungen.json" || echo '{}' > "$DIR/einstellungen.json"
fi
echo "$BASE" > "$DIR/quelle.txt"
rm -rf "$TMP"

echo "== 4/6 Python-Pakete (dauert 1-3 Minuten)"
[ -x "$DIR/venv/bin/python" ] || python3 -m venv "$DIR/venv"
"$DIR/venv/bin/pip" install --quiet --upgrade pip
"$DIR/venv/bin/pip" install --quiet yfinance pandas alpaca-py
chown -R tradingbot:tradingbot "$DIR"
chmod 700 "$DIR"

echo "== 5/6 Dauerbetrieb einrichten"
cat > /etc/systemd/system/tradingbot.service <<UNIT
[Unit]
Description=Trend-Bot (Testing und Investing)
After=network-online.target
Wants=network-online.target

[Service]
User=tradingbot
WorkingDirectory=$DIR
Environment=BOT_SERVER=1
Environment=PYTHONUNBUFFERED=1
ExecStart=$DIR/venv/bin/python $DIR/dashboard.py
Restart=always
RestartSec=5
NoNewPrivileges=true
PrivateTmp=true
ProtectSystem=full
ProtectHome=true

[Install]
WantedBy=multi-user.target
UNIT
systemctl daemon-reload
systemctl enable tradingbot >/dev/null
systemctl restart tradingbot

echo "== 6/6 Sichere Internetadresse (HTTPS)"
if ! command -v caddy >/dev/null 2>&1; then
  curl -fsSL 'https://dl.cloudsmith.io/public/caddy/stable/gpg.key' | gpg --dearmor --yes -o /usr/share/keyrings/caddy-stable-archive-keyring.gpg
  curl -fsSL 'https://dl.cloudsmith.io/public/caddy/stable/debian.deb.txt' > /etc/apt/sources.list.d/caddy-stable.list
  apt-get update -y
  apt-get install -y caddy
fi
if [ -n "${BOT_DOMAIN:-}" ]; then
  DOMAIN="$BOT_DOMAIN"
else
  IP=$(curl -4 -fsS --max-time 10 https://api.ipify.org || true)
  if [ -z "$IP" ]; then IP=$(ip -4 route get 1.1.1.1 | awk '{for(i=1;i<=NF;i++) if($i=="src") print $(i+1)}' | head -1); fi
  DOMAIN="${IP//./-}.sslip.io"
fi
cat > /etc/caddy/Caddyfile <<CADDY
$DOMAIN {
    encode gzip
    reverse_proxy 127.0.0.1:8765
}
CADDY
systemctl enable caddy >/dev/null
systemctl restart caddy
echo "https://$DOMAIN" > "$DIR/adresse.txt"
chown tradingbot:tradingbot "$DIR/adresse.txt"

echo
echo "FERTIG. Dein Dashboard (nach 1-2 Minuten erreichbar):"
echo "   https://$DOMAIN"
echo "Beim ersten Aufruf legst du dein Passwort fest."
