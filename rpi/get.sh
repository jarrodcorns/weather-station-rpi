#!/usr/bin/env bash
# Sedgefield Wind - one-command Raspberry Pi installer / updater.
#
#   curl -fsSL https://raw.githubusercontent.com/jarrodcorns/weather-station-rpi/main/rpi/get.sh | sudo bash
#   curl -fsSL https://raw.githubusercontent.com/jarrodcorns/weather-station-rpi/main/rpi/get.sh | sudo bash -s -- --port 80
#
# Options:
#   --port 8080|80            dashboard port (default 8080; on update the current port is kept unless given)
#   --serial auto|DEVICE      serial device (default auto: /dev/serial0, else a USB adapter)
#   --reboot                  reboot at the end if the UART settings changed
#   --no-reboot               never ask and never reboot (just print the reminder)
#   --branch NAME             git branch to install (default main)
#   --ref NAME                install a tag or commit instead (e.g. v1.2.11)
#   -h, --help
#
# Re-running the same command updates the station; settings and history in
# /var/lib/weather-station are kept.
set -euo pipefail

REPO_URL="${WS_REPO_URL:-https://github.com/jarrodcorns/weather-station-rpi.git}"
DEST=/opt/weather-station
UNIT=/etc/systemd/system/weather-station.service
BRANCH=main
REF=""
PORT=""
SERIAL=""
REBOOT_MODE=ask      # ask | yes | no

say()  { printf '%s\n' "$*"; }
step() { printf '\n== %s\n' "$*"; }
die()  { printf 'ERROR: %s\n' "$*" >&2; exit 1; }

usage() {
  cat << 'USAGE'
Sedgefield Wind - one-command Raspberry Pi installer / updater.

  curl -fsSL https://raw.githubusercontent.com/jarrodcorns/weather-station-rpi/main/rpi/get.sh | sudo bash
  curl -fsSL https://raw.githubusercontent.com/jarrodcorns/weather-station-rpi/main/rpi/get.sh | sudo bash -s -- --port 80

Options:
  --port 8080|80            dashboard port (default 8080; on update the current port is kept unless given)
  --serial auto|DEVICE      serial device (default auto: /dev/serial0, else a USB adapter)
  --reboot                  reboot at the end if the UART settings changed
  --no-reboot               never ask and never reboot (just print the reminder)
  --branch NAME             git branch to install (default main)
  --ref NAME                install a tag or commit instead (e.g. v1.2.11)
  -h, --help

Re-running the same command updates the station; settings and history in
/var/lib/weather-station are kept.
USAGE
}

need_val() { [ $# -ge 2 ] && [ -n "$2" ] || die "$1 needs a value"; }

while [ $# -gt 0 ]; do
  case "$1" in
    --port)      need_val "$@"; PORT="$2"; shift 2 ;;
    --port=*)    PORT="${1#*=}"; shift ;;
    --serial)    need_val "$@"; SERIAL="$2"; shift 2 ;;
    --serial=*)  SERIAL="${1#*=}"; shift ;;
    --branch)    need_val "$@"; BRANCH="$2"; REF=""; shift 2 ;;
    --ref)       need_val "$@"; REF="$2"; shift 2 ;;
    --reboot)    REBOOT_MODE=yes; shift ;;
    --no-reboot) REBOOT_MODE=no; shift ;;
    -h|--help)   usage; exit 0 ;;
    *) die "unknown option $1 (try --help)" ;;
  esac
done

if [ -n "$PORT" ] && ! [[ "$PORT" =~ ^[0-9]+$ && "$PORT" -ge 1 && "$PORT" -le 65535 ]]; then
  die "--port must be a number from 1 to 65535"
fi

if [ "$(id -u)" -ne 0 ]; then
  die "run as root, e.g.: curl -fsSL https://raw.githubusercontent.com/jarrodcorns/weather-station-rpi/main/rpi/get.sh | sudo bash"
fi

# ---------------------------------------------------------------- platform check
step "Checking the system"
IS_PI=0
MODEL=""
if [ -r /proc/device-tree/model ]; then
  MODEL="$(tr -d '\0' < /proc/device-tree/model)"
  case "$MODEL" in *Raspberry\ Pi*) IS_PI=1 ;; esac
fi
OS_ID=""; OS_LIKE=""; OS_NAME=""
if [ -r /etc/os-release ]; then
  # shellcheck disable=SC1091
  . /etc/os-release
  OS_ID="${ID:-}"; OS_LIKE="${ID_LIKE:-}"; OS_NAME="${PRETTY_NAME:-$OS_ID}"
fi
if [ "$IS_PI" = 1 ]; then
  say "Raspberry Pi detected: $MODEL ($OS_NAME)"
elif [[ " $OS_ID $OS_LIKE " == *" debian "* ]] || [ "$OS_ID" = "raspbian" ]; then
  say "Debian-based system: $OS_NAME (not a Raspberry Pi; continuing)"
else
  die "this installer needs Raspberry Pi OS or another Debian-based system (found: ${OS_NAME:-unknown})"
fi
command -v apt-get >/dev/null 2>&1 || die "apt-get not found; this installer needs a Debian-based system"
HAVE_SYSTEMD=0
if command -v systemctl >/dev/null 2>&1 && [ -d /run/systemd/system ]; then HAVE_SYSTEMD=1; fi

# Keep the current port / serial on an update unless the user gave new ones
if [ -f "$UNIT" ]; then
  [ -n "$PORT" ]   || PORT="$(sed -n 's/^Environment=WS_PORT=//p' "$UNIT" | head -n1)"
  [ -n "$SERIAL" ] || SERIAL="$(sed -n 's|^Environment=WS_SERIAL=||p' "$UNIT" | head -n1)"
fi
PORT="${PORT:-8080}"
SERIAL="${SERIAL:-auto}"

# ---------------------------------------------------------------- packages
step "Installing packages (git, curl, python3, python3-venv)"
export DEBIAN_FRONTEND=noninteractive
apt-get update -q || say "warning: apt-get update failed; trying with the existing package lists"
apt-get install -y -q git curl ca-certificates python3 python3-venv rsync \
  || die "could not install the required packages (is the Pi online?)"
# pyserial from apt is only a fallback; install.sh normally uses a venv
python3 -c 'import serial' 2>/dev/null || apt-get install -y -q python3-serial || true

# ---------------------------------------------------------------- code
step "Getting the source code"
TARGET="$BRANCH"; [ -n "$REF" ] && TARGET="$REF"
if [ -d "$DEST/.git" ]; then
  say "Updating existing checkout in $DEST ($TARGET)"
  git config --global --get-all safe.directory 2>/dev/null | grep -qx "$DEST" \
    || git config --global --add safe.directory "$DEST"
  git -C "$DEST" remote set-url origin "$REPO_URL"
  git -C "$DEST" fetch -q --tags --force origin || die "git fetch failed (is the Pi online?)"
  if [ -n "$REF" ]; then
    git -C "$DEST" checkout -q --force "$REF" || die "could not check out $REF"
  else
    git -C "$DEST" checkout -q -B "$BRANCH" "origin/$BRANCH" \
      || die "branch $BRANCH not found on origin"
  fi
  say "Now at: $(git -C "$DEST" log -1 --format='%h %s')"
else
  TMP="$(mktemp -d /tmp/weather-station.XXXXXX)"
  trap 'rm -rf "$TMP"' EXIT
  say "Cloning $REPO_URL ($TARGET)"
  git clone -q --branch "$TARGET" "$REPO_URL" "$TMP/repo" 2>/dev/null \
    || { rm -rf "$TMP/repo"; git clone -q "$REPO_URL" "$TMP/repo" && git -C "$TMP/repo" checkout -q "$TARGET"; } \
    || die "git clone failed (is the Pi online?)"
  if [ -e "$DEST" ]; then
    # Installed earlier from a zip: keep a copy, keep the data folder untouched
    BACKUP="/opt/weather-station.bak.$(date +%Y%m%d%H%M%S)"
    say "Replacing the existing $DEST (copy kept in $BACKUP)"
    mv "$DEST" "$BACKUP"
  fi
  mv "$TMP/repo" "$DEST"
  say "Now at: $(git -C "$DEST" log -1 --format='%h %s')"
fi
[ -f "$DEST/rpi/install.sh" ] || die "$DEST/rpi/install.sh is missing"

# ---------------------------------------------------------------- serial port
step "Serial port"
GPIO_UART=1
case "$SERIAL" in
  /dev/ttyUSB*|/dev/ttyACM*) GPIO_UART=0 ;;
esac

backup_once() {  # keep the very first version of a boot file
  [ -f "$1" ] && [ ! -e "$1.weather-station.bak" ] && cp -p "$1" "$1.weather-station.bak"
  return 0
}

find_boot_file() {  # $1 = file name; prints the path if it exists
  local d
  for d in /boot/firmware /boot; do
    if [ -f "$d/$1" ]; then echo "$d/$1"; return 0; fi
  done
  return 1
}

uart_enabled_now() {
  local c="$1"
  grep -Eq '^[[:space:]]*enable_uart[[:space:]]*=[[:space:]]*1' "$c" && return 0
  # Pi 5: the GPIO UART is on by default unless disabled
  if [ "$IS_PI" = 1 ] && [[ "$MODEL" == *"Raspberry Pi 5"* ]] \
     && ! grep -Eq '^[[:space:]]*enable_uart[[:space:]]*=[[:space:]]*0' "$c"; then
    return 0
  fi
  return 1
}

REBOOT_NEEDED=0
if [ "$GPIO_UART" = 1 ]; then
  CONFIG="$(find_boot_file config.txt || true)"
  CMDLINE="$(find_boot_file cmdline.txt || true)"

  if command -v raspi-config >/dev/null 2>&1; then
    say "Using raspi-config: serial login shell off, serial hardware on"
    raspi-config nonint do_serial_cons 1 || say "warning: raspi-config do_serial_cons failed"
    raspi-config nonint do_serial_hw 0   || say "warning: raspi-config do_serial_hw failed"
  fi

  if [ -n "$CONFIG" ]; then
    if uart_enabled_now "$CONFIG"; then
      say "UART already enabled in $CONFIG"
    else
      backup_once "$CONFIG"
      if grep -Eq '^[[:space:]]*enable_uart[[:space:]]*=' "$CONFIG"; then
        sed -i -E 's/^[[:space:]]*enable_uart[[:space:]]*=.*/enable_uart=1/' "$CONFIG"
      else
        # make sure the new line starts on its own line
        [ -z "$(tail -c1 "$CONFIG")" ] || echo >> "$CONFIG"
        printf '\n# Sedgefield Wind: enable the GPIO UART for the WR-01\nenable_uart=1\n' >> "$CONFIG"
      fi
      say "Enabled the UART in $CONFIG (backup: $CONFIG.weather-station.bak)"
      REBOOT_NEEDED=1
    fi
  else
    say "No config.txt found in /boot/firmware or /boot; skipping enable_uart"
  fi

  if [ -n "$CMDLINE" ]; then
    if grep -Eq '(^| )console=(serial0|ttyAMA0|ttyS0|ttyAMA10)(,[0-9]+)?( |$)' "$CMDLINE"; then
      backup_once "$CMDLINE"
      # cmdline.txt is a single line: remove only the serial console argument(s)
      sed -i -E 's/(^| )console=(serial0|ttyAMA0|ttyS0|ttyAMA10)(,[0-9]+)?//g; s/^ +//; s/  +/ /g' "$CMDLINE"
      say "Removed the serial login console from $CMDLINE (backup: $CMDLINE.weather-station.bak)"
      REBOOT_NEEDED=1
    else
      say "No serial login console in $CMDLINE"
    fi
  fi

  if [ "$HAVE_SYSTEMD" = 1 ]; then
    systemctl disable --now serial-getty@ttyS0.service serial-getty@ttyAMA0.service \
      serial-getty@serial0.service >/dev/null 2>&1 || true
  fi
else
  say "USB serial adapter selected ($SERIAL); UART boot settings left unchanged"
fi

DETECTED=""
for p in "$SERIAL" /dev/serial0 /dev/ttyAMA0 /dev/ttyUSB0 /dev/ttyACM0; do
  [ "$p" = auto ] && continue
  if [ -e "$p" ]; then DETECTED="$p"; break; fi
done
if [ -n "$DETECTED" ]; then
  say "Serial device: $DETECTED"
else
  say "Serial device: none found yet (normal before the reboot that enables the UART;"
  say "the service keeps looking and uses /dev/serial0 once it appears)"
fi

# ---------------------------------------------------------------- install
step "Running rpi/install.sh (port $PORT, serial $SERIAL)"
export WS_SKIP_SERIAL_SETUP=1     # already done above
bash "$DEST/rpi/install.sh" --port "$PORT" --serial "$SERIAL"

# ---------------------------------------------------------------- result
IP="$(hostname -I 2>/dev/null | awk '{print $1}')"
HOSTN="$(hostname 2>/dev/null || echo raspberrypi)"
SUFFIX=":$PORT"; [ "$PORT" = 80 ] && SUFFIX=""
step "Sedgefield Wind on this Raspberry Pi"
say "Dashboard:      http://${IP:-<pi-ip>}${SUFFIX}/"
say "                http://${HOSTN}.local${SUFFIX}/"
say "Admin sign-in:  click \"Admin sign in\", default password changeme123"
say "                Change it in Settings straight away."
say "Update later:   run this same command again"
say "Logs:           journalctl -u weather-station -f"

if [ "$REBOOT_NEEDED" = 1 ]; then
  say ""
  say ">>> REBOOT NEEDED: the UART settings change only takes effect after a reboot."
  if [ "$REBOOT_MODE" = yes ]; then
    say "Rebooting in 5 seconds (--reboot)..."
    sleep 5; systemctl reboot || reboot || shutdown -r now
  elif [ "$REBOOT_MODE" = no ]; then
    say "Reboot when convenient: sudo reboot"
  elif { : < /dev/tty; } 2>/dev/null; then
    ans=""
    printf 'Reboot now? [y/N] ' > /dev/tty
    read -r ans < /dev/tty || ans=""
    case "$ans" in
      y|Y|yes|YES) systemctl reboot || reboot || shutdown -r now ;;
      *) say "Not rebooting. Reboot when convenient: sudo reboot" ;;
    esac
  else
    say "Reboot when convenient: sudo reboot   (or add --reboot to this command)"
  fi
else
  say ""
  say "No reboot needed."
fi
