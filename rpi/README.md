# Raspberry Pi edition

Runs the same dashboard as the ESP8266 firmware on a Raspberry Pi. A small Python 3 service reads the
Argent Data WR-01 over the Pi's serial port and serves `web/index.htm` + `web/app.js` unchanged, with the
same `/api` endpoints. Version string: 1.3.0-rpi..

Tested on the development machine with a simulated WR-01 on a pseudo-terminal (JSON and CSV reports).
It has not yet been run on a real Raspberry Pi with a real WR-01.

## Requirements

* Raspberry Pi (Zero W/2 W, 3, 4 or 5) with Raspberry Pi OS (Bookworm or later recommended).
* Python 3.9+; `pyserial` is installed into a virtual environment by `install.sh`.
* WR-01 connected to the GPIO UART, or a USB-to-TTL serial adapter.

## Wiring

Use the WR-01 **TTL** port. Per the WR-01 manual the TTL serial levels are **0 to 3.3 V**, and the RX input
must not exceed 3.5 V. Raspberry Pi GPIOs are also 3.3 V, so **no level shifter is needed** for the TTL port.
(If you ever use a 5 V USB-serial adapter, make sure its logic is 3.3 V, or fit a level shifter.)

| WR-01 terminal | Raspberry Pi | Header pin |
|---|---|---|
| **TX** (TTL out, 3.3 V) | **RXD, GPIO15** | pin 10 |
| **RX** (TTL in, 3.3 V) | **TXD, GPIO14** | pin 8 |
| **GND** | GND | pin 6 (or any GND) |
| **V+** (3.8–24 V) | 5 V, pin 2 or 4, *or a separate supply* | see below |
| ALM | not used by the Pi edition | – |
| TXI | **do not connect** | inverted output that swings from 0 V to V+ |

* Power: the WR-01 needs 3.8–24 V and about 8 mA, so the Pi's 5 V pins can power it. If the WR-01 has its
  own supply (e.g. 12 V or 19 V), connect that supply only to WR-01 V+ and share **GND** with the Pi. Never put
  more than 5 V on the Pi's 5 V pins.
* Keep the TTL cable short (a few metres at most, per the manual).
* USB-serial adapter instead of the GPIO UART: connect adapter RX to WR-01 TX, adapter TX to WR-01 RX, GND to GND,
  and install with `--serial /dev/ttyUSB0`.

## Install (one command)

On the Pi (Raspberry Pi OS or another Debian-based system), run:

```
curl -fsSL https://raw.githubusercontent.com/jarrodcorns/weather-station-rpi/main/rpi/get.sh | sudo bash
```

Dashboard on port 80 instead of 8080:

```
curl -fsSL https://raw.githubusercontent.com/jarrodcorns/weather-station-rpi/main/rpi/get.sh | sudo bash -s -- --port 80
```

`rpi/get.sh`:

1. checks that the system is a Raspberry Pi or Debian-based;
2. installs `git`, `curl`, `python3`, `python3-venv` and `rsync` with apt (`python3-serial` as a fallback);
3. clones the repository into `/opt/weather-station`, or updates it if it is already there
   (re-running the same command updates the station; settings and history are kept);
4. enables the GPIO UART and turns off the serial login console: with `raspi-config nonint`
   (`do_serial_cons 1`, `do_serial_hw 0`) when available, and by editing `config.txt` (`enable_uart=1`)
   and `cmdline.txt` in `/boot/firmware` or `/boot`. The original boot files are saved once as
   `*.weather-station.bak`. Skipped when you choose a USB serial adapter with `--serial /dev/ttyUSB0`;
5. looks for the serial device (`/dev/serial0`, `/dev/ttyAMA0`, then USB adapters);
6. runs `rpi/install.sh`, which installs and starts the `weather-station` service;
7. prints the dashboard address with the Pi's IP and the default admin password;
8. says whether a reboot is needed for the UART. It asks "Reboot now?" only when run in a terminal;
   add `--reboot` to reboot automatically, or `--no-reboot` to only print the reminder.

Other options: `--serial /dev/ttyUSB0` (USB-to-TTL adapter), `--ref v1.3.0` (a specific tag instead of `main`),
`--branch NAME`. Show them with `bash rpi/get.sh --help` after downloading the script.

If the UART settings changed, reboot (`sudo reboot`) before expecting WR-01 data.

## Manual install (fallback)

```
sudo apt install -y git
git clone https://github.com/jarrodcorns/weather-station-rpi.git
cd weather-station-rpi
sudo bash rpi/install.sh                 # dashboard on port 8080
sudo bash rpi/install.sh --port 80       # or on port 80
sudo bash rpi/install.sh --serial /dev/ttyUSB0
```

Or download `weather-station-rpi-v1.3.0.zip` from the
[Releases](https://github.com/jarrodcorns/weather-station-rpi/releases) page, unzip it and run `sudo bash rpi/install.sh`
(the zip also contains `rpi/get.sh`).

`install.sh`:

1. installs `python3`, `python3-venv`, `rsync`;
2. creates the system user `weather` (member of `dialout`) and copies `rpi/` and `web/` to `/opt/weather-station`
   (skipped if the source is already there);
3. creates `/opt/weather-station/rpi/venv` and installs `pyserial` (falls back to the system `python3-serial` if a venv cannot be created);
4. enables the UART (`enable_uart=1`) and disables the serial login console (`raspi-config`, `cmdline.txt`, `serial-getty`);
5. installs and starts the systemd service `weather-station`.

Running `install.sh` again keeps the port and serial device already configured unless you pass them again.
Reboot if the installer says the serial settings changed.

Open `http://<pi-ip>:8080/` (or `http://raspberrypi.local:8080/`). Sign in with the default admin password
**`changeme123`** and **change it in Settings straight away**.

Useful commands:

```
systemctl status weather-station
journalctl -u weather-station -f
sudo systemctl restart weather-station
sudo bash /opt/weather-station/rpi/uninstall.sh   # keeps history/settings; add --purge to delete them
```

Data is stored in `/var/lib/weather-station/`: `settings.json` (mode 600) and `history.sqlite`.
Back up that folder to keep history and settings.

Run without installing (for testing):

```
pip install pyserial
python3 rpi/weather_station.py --port 8080 --serial /dev/serial0 --data ./rpi-data
```

## What the Pi edition supports

| Feature | Pi edition |
|---|---|
| Live dashboard, wind dial, flyability, live chart, site map | yes, same web files |
| Live push over Server-Sent Events (`/api/stream`) | yes |
| History charts, ranges, hourly view (`/api/history`) | yes, from SQLite (no 14-day ring limit) |
| History CSV / full download (admin) | yes |
| Settings, site, calibration, flyability limits (`/api/config`, backup/restore) | yes, stored in JSON |
| Admin sign-in, session tokens, 5 wrong tries → 30 min lockout | yes |
| Public vs admin visibility (CSV and Site page admin-only) | yes, same dashboard rules |
| Open-Meteo forecast (`/api/weather`) | yes, fetched by the Pi when it has internet; phones can still post one |
| WR-01 JSON and CSV reports, auto-baud | yes |
| WR-01 Modbus RTU mode | implemented (polls registers 1–19 once per second), not tested on hardware |
| WR-01 console (`/api/wr01`) | yes |
| Clear history / rain (`/api/clear`) | yes |
| Test notification (ntfy / Telegram) | yes, sends a test message |
| Rain totals, tips, rate | yes |
| Station status / storage pages | yes, with Pi values (memory, disk) |

## Not supported (ESP-only) or different

* **OTA firmware update** (`/update`, `/api/ota`): returns "not supported". Update by re-running the
  `get.sh` one-liner, or with `git pull` and `sudo bash rpi/install.sh`.
* **Own Wi-Fi hotspot, captive portal, Wi-Fi scan/join/mode from the dashboard**: the Pi's network is managed by
  Raspberry Pi OS (`nmcli`, `raspi-config`). Those endpoints return "not supported" or an empty scan.
* **GSM / 4G modem**: not implemented.
* **ALM input**: not read (always shown inactive).
* **Automatic push notifications** (gust / wind / flyability alerts): only the manual *test* notification is implemented.
* **Weather Underground upload**: not implemented.
* **Restart button**: disabled by default (returns an error); use `systemctl`.
* The clock is the Pi's own clock (NTP); browser time sync is ignored.
* History direction spread (`sd`) is computed from the stored vector sums, which can differ slightly from the
  ESP's Yamartino value.
