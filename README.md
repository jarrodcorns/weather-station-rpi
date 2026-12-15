# Weather Station — Sedgefield Wind (Raspberry Pi edition)

Wind and rain station dashboard for **paraglider pilots** at the **Cloud 9 launch, Sedgefield** (Western Cape, South Africa),
running on a **Raspberry Pi**. A small Python 3 service reads an **Argent Data Systems WR-01** wind/rain interface over
the Pi's serial port and serves the same mobile-friendly dashboard as the ESP boards.

![Dashboard](docs/screenshot-dashboard.png)

## Easiest install (3 steps)

1. **Wire the WR-01** to the Pi: WR-01 **TX → GPIO15 / RXD (pin 10)**, WR-01 **RX → GPIO14 / TXD (pin 8)**,
   **GND → pin 6**. Leave TXI unconnected. (3.3 V TTL, no level shifter needed.)
2. **Run one line on the Pi** (Raspberry Pi OS or another Debian-based system):

   ```bash
   curl -fsSL https://raw.githubusercontent.com/jarrodcorns/weather-station-rpi/main/rpi/get.sh | sudo bash
   ```

   It installs the packages, clones this repository to `/opt/weather-station`, enables the serial port, turns off
   the serial login console, installs the `weather-station` service and prints the dashboard address.
   Reboot if it says so. Port 80 instead of 8080: add `-s -- --port 80` after `bash`.
3. **Open the dashboard** at `http://<pi-ip>:8080/` (or `http://raspberrypi.local:8080/`), sign in as admin with
   **`changeme123`** and change the password in Settings straight away.

Run the same command again to update; settings and history in `/var/lib/weather-station` are kept.

**Power warning:** the WR-01 accepts 3.8–24 V on V+. The Pi's 5 V pin (pin 2 or 4) can power it. If the WR-01 has its
own 12 V or 19 V supply, that supply goes **only to WR-01 V+**; share only GND with the Pi, and never put more than
5 V on the Pi's 5 V pins.

Full details, options, the manual install and the supported-feature table: [rpi/README.md](rpi/README.md).

## Other boards

| Board | Repository | One-line install |
|---|---|---|
| ESP8266 (NodeMCU) | [jarrodcorns/weather-station](https://github.com/jarrodcorns/weather-station) | `irm https://raw.githubusercontent.com/jarrodcorns/weather-station/main/install/flash.ps1 \| iex` |
| ESP32-C3 | [jarrodcorns/weather-station-esp32c3](https://github.com/jarrodcorns/weather-station-esp32c3) | `irm https://raw.githubusercontent.com/jarrodcorns/weather-station-esp32c3/main/install/flash.ps1 \| iex` |
| ESP32-C6 | [jarrodcorns/weather-station-esp32c6](https://github.com/jarrodcorns/weather-station-esp32c6) | `irm https://raw.githubusercontent.com/jarrodcorns/weather-station-esp32c6/main/install/flash.ps1 \| iex` |
| Raspberry Pi | this repository | see above |

The install guide for all boards (PDF) is attached to the [latest release](https://github.com/jarrodcorns/weather-station-rpi/releases/latest).

## Layout

```
rpi/              weather_station.py (the service), get.sh (one-line installer), install.sh, uninstall.sh, systemd unit
web/              dashboard (index.htm, app.js, app.css), shared with the ESP firmware
offline-viewer/   standalone viewer for exported history CSV/JSON
docs/             screenshot
```

> The Pi edition has been tested with a simulated WR-01 and the installer in a Debian 13 chroot,
> **not yet on a real Raspberry Pi with a real WR-01**.

## License

[MIT](LICENSE)
