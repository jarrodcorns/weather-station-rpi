#!/usr/bin/env bash
# Sedgefield Wind - Raspberry Pi installer (Raspberry Pi OS, 32- or 64-bit, or other Debian-based systems).
#   sudo bash rpi/install.sh [--port 8080|80] [--serial /dev/serial0|/dev/ttyUSB0|auto]
# Installs the service "weather-station", enables the UART and disables the serial login console.
# Safe to run again: it updates the program files and keeps settings and history.
# For a one-command install or update, see rpi/get.sh.
set -euo pipefail

PORT=""
SERIAL=""
while [ $# -gt 0 ]; do
  case "$1" in
    --port)   [ $# -ge 2 ] || { echo "--port needs a value"; exit 1; }; PORT="$2"; shift 2 ;;
    --port=*) PORT="${1#*=}"; shift ;;
    --serial) [ $# -ge 2 ] || { echo "--serial needs a value"; exit 1; }; SERIAL="$2"; shift 2 ;;
    --serial=*) SERIAL="${1#*=}"; shift ;;
    -h|--help) echo "usage: sudo bash rpi/install.sh [--port 8080|80] [--serial auto|DEVICE]"; exit 0 ;;
    *) echo "unknown option $1"; exit 1 ;;
  esac
done

if [ "$(id -u)" -ne 0 ]; then echo "Run with sudo: sudo bash rpi/install.sh"; exit 1; fi

SRC="$(cd "$(dirname "$0")/.." && pwd)"
DEST=/opt/weather-station
DATA=/var/lib/weather-station
UNIT=/etc/systemd/system/weather-station.service

# On an update keep the port and serial device already configured, unless given again
if [ -f "$UNIT" ]; then
  [ -n "$PORT" ]   || PORT="$(sed -n 's/^Environment=WS_PORT=//p' "$UNIT" | head -n1)"
  [ -n "$SERIAL" ] || SERIAL="$(sed -n 's|^Environment=WS_SERIAL=||p' "$UNIT" | head -n1)"
fi
PORT="${PORT:-8080}"
SERIAL="${SERIAL:-auto}"
if ! [[ "$PORT" =~ ^[0-9]+$ ]] || [ "$PORT" -lt 1 ] || [ "$PORT" -gt 65535 ]; then
  echo "--port must be a number from 1 to 65535 (got '$PORT')"; exit 1
fi

HAVE_SYSTEMD=0
if command -v systemctl >/dev/null 2>&1 && [ -d /run/systemd/system ]; then HAVE_SYSTEMD=1; fi
export DEBIAN_FRONTEND=noninteractive
export PIP_CACHE_DIR="${PIP_CACHE_DIR:-/tmp/weather-station-pip-cache}" PIP_DISABLE_PIP_VERSION_CHECK=1

echo "== Packages"
if command -v apt-get >/dev/null 2>&1; then
  apt-get update -q || echo "warning: apt-get update failed; trying with the existing package lists"
  apt-get install -y -q python3 python3-venv rsync \
    || { command -v python3 >/dev/null 2>&1 || { echo "python3 is required"; exit 1; }
         echo "warning: apt-get install failed; continuing with what is installed"; }
  apt-get install -y -q python3-pip >/dev/null 2>&1 || true
else
  command -v python3 >/dev/null 2>&1 || { echo "python3 is required (apt-get not found)"; exit 1; }
fi

echo "== User and folders"
NOLOGIN=/usr/sbin/nologin; [ -x "$NOLOGIN" ] || NOLOGIN=/sbin/nologin
id -u weather >/dev/null 2>&1 || useradd --system --home "$DATA" --shell "$NOLOGIN" weather
getent group dialout >/dev/null 2>&1 && usermod -aG dialout weather || true
mkdir -p "$DEST" "$DATA"
copy_tree() {  # $1 = source dir, $2 = destination dir
  if [ "$1" -ef "$2" ] 2>/dev/null; then return 0; fi   # already in place (e.g. cloned into /opt)
  if command -v rsync >/dev/null 2>&1; then
    rsync -a --delete --exclude 'venv' --exclude 'data' --exclude '__pycache__' "$1"/ "$2"/
  else
    mkdir -p "$2"; cp -a "$1"/. "$2"/
  fi
}
copy_tree "$SRC/rpi" "$DEST/rpi"
copy_tree "$SRC/web" "$DEST/web"
chown -R weather:weather "$DATA"
chmod 750 "$DATA"

echo "== Python environment"
if [ ! -x "$DEST/rpi/venv/bin/python" ]; then
  rm -rf "$DEST/rpi/venv"
  python3 -m venv "$DEST/rpi/venv" 2>/dev/null || true
fi
if [ -x "$DEST/rpi/venv/bin/pip" ] && "$DEST/rpi/venv/bin/pip" install --quiet --upgrade pip >/dev/null 2>&1 \
   && "$DEST/rpi/venv/bin/pip" install --quiet pyserial; then
  PY="$DEST/rpi/venv/bin/python"
else
  echo "Could not set up the virtual environment; using the system python3 with pyserial instead"
  rm -rf "$DEST/rpi/venv"
  if ! python3 -c 'import serial' 2>/dev/null; then
    apt-get install -y -q python3-serial 2>/dev/null \
      || python3 -m pip install --quiet --break-system-packages pyserial 2>/dev/null \
      || python3 -m pip install --quiet pyserial \
      || { echo "pyserial could not be installed (try: sudo apt install python3-serial)"; exit 1; }
  fi
  PY=/usr/bin/python3
fi
"$PY" -c 'import serial' || { echo "pyserial is not importable"; exit 1; }

echo "== Serial port"
REBOOT_NEEDED=0
if [ "${WS_SKIP_SERIAL_SETUP:-0}" = 1 ]; then
  echo "(serial boot settings already handled by rpi/get.sh)"
elif [ "$SERIAL" = "auto" ] || [ "$SERIAL" = "/dev/serial0" ] || [ "$SERIAL" = "/dev/ttyAMA0" ]; then
  backup_once() { [ -f "$1" ] && [ ! -e "$1.weather-station.bak" ] && cp -p "$1" "$1.weather-station.bak"; return 0; }
  if command -v raspi-config >/dev/null 2>&1; then
    raspi-config nonint do_serial_cons 1 || true
    raspi-config nonint do_serial_hw 0 || true
  fi
  CONFIG=/boot/firmware/config.txt; [ -f "$CONFIG" ] || CONFIG=/boot/config.txt
  if [ -f "$CONFIG" ] && ! grep -Eq '^[[:space:]]*enable_uart[[:space:]]*=[[:space:]]*1' "$CONFIG"; then
    backup_once "$CONFIG"
    if grep -Eq '^[[:space:]]*enable_uart[[:space:]]*=' "$CONFIG"; then
      sed -i -E 's/^[[:space:]]*enable_uart[[:space:]]*=.*/enable_uart=1/' "$CONFIG"
    else
      [ -z "$(tail -c1 "$CONFIG")" ] || echo >> "$CONFIG"
      printf '\n# Sedgefield Wind: enable the GPIO UART for the WR-01\nenable_uart=1\n' >> "$CONFIG"
    fi
    REBOOT_NEEDED=1
  fi
  # Disable the serial login console, keep the UART hardware enabled
  for c in /boot/firmware/cmdline.txt /boot/cmdline.txt; do
    if [ -f "$c" ] && grep -Eq '(^| )console=(serial0|ttyAMA0|ttyS0|ttyAMA10)(,[0-9]+)?( |$)' "$c"; then
      backup_once "$c"
      sed -i -E 's/(^| )console=(serial0|ttyAMA0|ttyS0|ttyAMA10)(,[0-9]+)?//g; s/^ +//; s/  +/ /g' "$c"
      REBOOT_NEEDED=1
    fi
  done
  if [ "$HAVE_SYSTEMD" = 1 ]; then
    systemctl disable --now serial-getty@ttyS0.service serial-getty@ttyAMA0.service serial-getty@serial0.service >/dev/null 2>&1 || true
  fi
fi

echo "== Service"
sed -e "s/^Environment=WS_PORT=.*/Environment=WS_PORT=${PORT}/" \
    -e "s|^Environment=WS_SERIAL=.*|Environment=WS_SERIAL=${SERIAL}|" \
    -e "s|^ExecStart=[^ ]*|ExecStart=${PY}|" \
    "$SRC/rpi/weather-station.service" > "$UNIT"
if [ "$HAVE_SYSTEMD" = 1 ]; then
  systemctl daemon-reload
  systemctl enable weather-station.service >/dev/null 2>&1 || true
  systemctl restart weather-station.service
  sleep 2
  if systemctl is-active --quiet weather-station.service; then
    echo "Service weather-station is running."
  else
    echo "warning: weather-station is not running yet. See: journalctl -u weather-station -e"
  fi
else
  echo "systemd is not running here; service file written to $UNIT but not started."
fi

IP="$(hostname -I 2>/dev/null | awk '{print $1}')"
SUFFIX=":${PORT}"; [ "$PORT" = 80 ] && SUFFIX=""
echo
echo "Done. Dashboard: http://${IP:-<pi-ip>}${SUFFIX}/   (also http://$(hostname).local${SUFFIX}/)"
echo "Default admin password: changeme123  -> sign in and change it in Settings."
echo "Logs: journalctl -u weather-station -f"
if [ "$REBOOT_NEEDED" = 1 ]; then echo "Serial settings changed: reboot the Pi (sudo reboot)."; fi
