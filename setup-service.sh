#!/usr/bin/env bash
# Настраивает сервер чата как systemd-сервис: спрашивает пароль и порт, пишет unit и запускает.
# Запуск:  bash setup-service.sh
set -e

DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
USER_NAME="$(id -un)"
PY="$DIR/.venv/bin/python"
[ -x "$PY" ] || PY="$(command -v python3)"
PWFILE="$HOME/.chat_password"
UNIT="${UNIT_PATH:-/etc/systemd/system/console-chat.service}"
SUDO="${SUDO-sudo}"

read -rsp "Пароль чата (любой; просто Enter = без проверки пароля): " P; echo
read -rp "Порт [5000]: " PORT; PORT="${PORT:-5000}"

CAP=""
if [ "$PORT" -lt 1024 ]; then
    CAP="AmbientCapabilities=CAP_NET_BIND_SERVICE"  # разрешение занять порт ниже 1024, например 443
fi

if [ -n "$P" ]; then
    printf '%s\n' "$P" > "$PWFILE"
    chmod 600 "$PWFILE"
    ARGS="--password-file $PWFILE"
else
    rm -f "$PWFILE"
    ARGS="--no-password"
fi

$SUDO tee "$UNIT" > /dev/null <<UNITFILE
[Unit]
Description=Console Chat Server
After=network.target

[Service]
Type=simple
User=$USER_NAME
WorkingDirectory=$DIR
ExecStart=$PY server.py -p $PORT $ARGS
Restart=always
RestartSec=5
$CAP

[Install]
WantedBy=multi-user.target
UNITFILE

$SUDO systemctl daemon-reload
$SUDO systemctl enable console-chat
$SUDO systemctl restart console-chat
sleep 2
$SUDO systemctl --no-pager status console-chat | head -n 6 || true
$SUDO journalctl -u console-chat -n 5 --no-pager || true
echo
echo "Готово. Клиентам: git pull и входить с этим же паролем."
