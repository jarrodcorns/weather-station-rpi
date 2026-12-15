#!/usr/bin/env python3
"""Sedgefield Wind - Raspberry Pi edition.

Reads an Argent Data WR-01 wind/rain interface over the Pi UART (or a USB-serial
adapter) and serves the SAME dashboard (web/index.htm + app.js) as the ESP8266
firmware, with the same /api endpoints.

  python3 weather_station.py [--port 8080] [--serial /dev/serial0] [--data DIR] [--web DIR]

History is stored in SQLite, settings in a JSON file. Standard library only,
except pyserial for the serial port (pip install pyserial).
Logic mirrors the ESP8266 firmware v1.2.11: wr01_parse.h, sample_logic.h,
rain_acc.h, store.cpp (minute records, trend / flyability) and webapi.cpp.
"""
import argparse, csv, io, json, math, os, re, secrets, shutil, socket, sqlite3
import subprocess, sys, threading, time, urllib.request
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler
from urllib.parse import urlparse, parse_qs

VERSION = "1.3.0-rpi"
START = time.time()
LOCK = threading.RLock()

# ---------------------------------------------------------------- plausibility (sample_logic.h)
WIND_AVG_MAX = 120.0 / 3.6
GUST_MAX = 150.0 / 3.6
GUST_ADD = 30.0 / 3.6
JUMP = 12.0

def avg_plausible(ms):
    return ms is not None and ms >= 0 and ms <= WIND_AVG_MAX

def gust_plausible(g, ref):
    if g is None or not (g >= 0) or g > GUST_MAX:
        return False
    if ref is not None and ref >= 0:
        cap = 4 * ref + GUST_ADD
        old = max(ref * 8, ref + 10)
        cap = min(cap, old)
        if g > 8 and g > cap:
            return False
    return True

def stored_gust_ok(g, a):
    return g is not None and g >= 0 and g <= GUST_MAX and g <= 4 * a + GUST_ADD

class SpeedFilter:
    def __init__(self):
        self.last, self.suspect = -1.0, -1.0
    def accept(self, s):
        if not avg_plausible(s):
            return False
        if self.last < 0:
            self.last = s; return True
        if abs(s - self.last) <= JUMP:
            self.last = s; self.suspect = -1; return True
        if self.suspect >= 0 and abs(s - self.suspect) <= JUMP / 2:
            self.last = s; self.suspect = -1; return True
        self.suspect = s
        return False

# ---------------------------------------------------------------- rain (rain_acc.h)
class RainAcc:
    def __init__(self):
        self.last = -1.0; self.pending = -1.0; self.pend_n = 0
        self.today = 0.0; self.tips = 0; self.tips_today = 0; self.seq = 0

def tip_mm(v):
    return v if 0.05 <= v <= 5.0 else 0.2794

def tips_from_mm(mm, tip):
    return max(1, int(math.floor(mm / tip + 0.5)))

def rain_accept(st, total, tip):
    """Returns (add_mm, event)."""
    if total is None or not (total >= 0):
        return 0.0, None
    tip = tip_mm(tip)
    maxd, eps = tip * 10 + 0.05, tip * 0.25
    same = lambda a, b: abs(a - b) <= eps
    def hold(v):
        if st.pending >= 0 and same(v, st.pending):
            st.pend_n += 1
        else:
            st.pending, st.pend_n = v, 1
    def clear():
        st.pending, st.pend_n = -1.0, 0
    def tipped(add):
        n = tips_from_mm(add, tip)
        st.today += add; st.tips += n; st.tips_today += n; st.seq += 1
        return add
    if st.last < 0:
        hold(total)
        if st.pend_n >= 2:
            st.last = total; clear(); return 0.0, "lock"
        return 0.0, "hold"
    d = total - st.last
    if d > eps:
        hold(total)
        if st.pend_n < 2:
            return 0.0, "hold"
        d = total - st.last; clear()
        if d > maxd:
            st.last = total; return 0.0, "spike"
        if d > eps:
            st.last = total
            return tipped(d), "tip"
        return 0.0, "hold"
    if d < -eps:
        hold(total)
        if st.pend_n < 2:
            return 0.0, "hold"
        clear(); st.last = total
        if eps < total <= maxd:
            return tipped(total), "reset-add"
        return 0.0, "reset"
    clear()
    return 0.0, None

# ---------------------------------------------------------------- WR-01 parsing (wr01_parse.h)
def parse_csv(line):
    t = line.strip().split(",")
    if len(t) != 15:
        return None
    if t[2] != "mph" or t[4] != "m/s" or t[9] != "in" or t[13] != "mm":
        return None
    key = {"I": "instant", "2M": "2min", "10M": "10min", "C": "custom"}.get(t[0])
    if not key:
        return None
    try:
        p = {"wind_speed": float(t[3]), "wind_dir": int(t[5])}
        f = {key: p, "rain_1hr": float(t[10]), "rain_24hr": float(t[11]), "rain_total": float(t[12]),
             "last_rain": int(t[14]), "kind": "C"}
    except ValueError:
        return None
    return f

def parse_json_line(line):
    try:
        d = json.loads(line)
    except Exception:
        return None
    if not isinstance(d, dict):
        return None
    f, any_ = {"kind": "J"}, False
    for k in ("instant", "2min", "10min", "custom"):
        if isinstance(d.get(k), dict):
            f[k] = d[k]; any_ = True
    if d.get("rain_total") is not None:
        for k in ("rain_1hr", "rain_24hr", "rain_total", "last_rain"):
            f[k] = d.get(k)
        any_ = True
    return f if any_ else None

def mb_crc(data):
    crc = 0xFFFF
    for b in data:
        crc ^= b
        for _ in range(8):
            crc = (crc >> 1) ^ 0xA001 if crc & 1 else crc >> 1
    return crc

def mb_read_req(addr, reg1, count):
    a = reg1 - 1
    body = bytes([addr, 0x04, a >> 8, a & 0xFF, count >> 8, count & 0xFF])
    c = mb_crc(body)
    return body + bytes([c & 0xFF, c >> 8])

def mb_decode(r, addr):
    if len(r) < 43 or r[0] != addr or r[1] != 0x04 or r[2] != 38:
        return None
    c = mb_crc(r[:41])
    if (c & 0xFF) != r[41] or (c >> 8) != r[42]:
        return None
    v = [0] * 20
    for i in range(19):
        v[i + 1] = (r[3 + 2 * i] << 8) | r[4 + 2 * i]
    return {"instant": {"wind_dir": v[1], "wind_speed": v[7] / 100},
            "2min": {"wind_dir": v[2], "wind_speed": v[8] / 100},
            "10min": {"wind_dir": v[3], "wind_speed": v[9] / 100, "gust": v[12] / 100},
            "custom": {"wind_dir": v[4], "wind_speed": v[10] / 100, "gust": v[13] / 100},
            "rain_1hr": v[15] / 100, "rain_24hr": v[16] / 100, "rain_total": v[18] / 100,
            "last_rain": v[19], "kind": "M"}

# ---------------------------------------------------------------- settings
DEFAULTS = {
    "siteName": "Sedgefield - Cloud 9", "lat": -34.0060, "lon": 22.7939, "elevation": 138,
    "launchHeading": 245, "vaneOffset": 0, "declination": -29.2, "tzOffsetMin": 120,
    "logIntervalMin": 1, "units": "kmh", "accent": "cyan", "speedFactor": 1.0, "rainPerTip": 0.2794,
    "alertOn": True, "alertWind": 30, "alertGust": 38, "alertRain": 2,
    "flyMin": 12, "flyMax": 30, "flyGustMax": 35, "flyGustSpread": 12, "flyAvgMin": 20,
    "dirMin": 113, "dirMax": 247,
    "apSsid": "Sedgefield-Wind", "apChannel": 6, "hostname": "weather", "captive": True,
    "probeOnline": False, "staSsid": "", "wifiMode": "both",
    "wrMode": "auto", "wrBaud": 115200, "wrAutoBaud": True, "mbAddr": 1,
    "wxEnabled": True, "wxIntervalMin": 30, "upEnabled": False, "upUrl": "", "upIntervalSec": 300,
    "gsmEnabled": False, "apn": "internet", "apnUser": "", "gsmBaud": 38400,
    "nOn": False, "ntfyUrl": "https://ntfy.sh", "ntfyTopic": "", "tgChat": "",
    "nAdmin": True, "nGust": False, "nFly": False, "nWind": False, "nGustKmh": 40,
    "nFlyTimes": "07:00", "nWindMin": 15, "nWindMax": 28, "nDirFrom": 200, "nDirTo": 250,
    "nWindWin": 15, "nWindSd": 4, "nWindSpread": 12, "nCoolMin": 120,
}
SECRETS = {"apPass": "changeme123", "staPass": "", "adminPass": "changeme123", "apnPass": "", "simPin": "", "tgToken": ""}
PUBLIC_KEYS = ["siteName", "lat", "lon", "elevation", "launchHeading", "vaneOffset", "declination", "tzOffsetMin",
               "units", "accent", "speedFactor", "rainPerTip", "alertOn", "alertWind", "alertGust", "alertRain",
               "flyMin", "flyMax", "flyGustMax", "flyGustSpread", "flyAvgMin", "dirMin", "dirMax", "wxEnabled", "hostname"]
LEN_RULES = {  # key: (lo, hi, allow_empty, message)
    "apSsid": (1, 32, False, "Hotspot name must be 1-32 characters"),
    "apPass": (8, 63, False, "Hotspot password must be 8-63 characters (WPA2)"),
    "staSsid": (1, 32, True, "Wi-Fi client SSID must be 1-32 characters"),
    "staPass": (8, 63, True, "Wi-Fi client password must be empty or 8-63 characters"),
    "adminPass": (4, 63, False, "Admin password must be 4-63 characters"),
    "hostname": (1, 24, False, "mDNS name must be 1-24 characters"),
    "ntfyTopic": (1, 64, True, "ntfy topic must be up to 64 characters"),
    "ntfyUrl": (8, 96, True, "ntfy server URL must be up to 96 characters"),
    "tgToken": (20, 64, True, "Telegram bot token looks wrong"),
    "tgChat": (1, 24, True, "Telegram chat id must be up to 24 characters"),
    "nFlyTimes": (1, 60, True, "Flyability times: up to 60 characters, e.g. 07:00, 12:30"),
}

class Settings:
    def __init__(self, path):
        self.path = path
        self.d = dict(DEFAULTS); self.d.update(SECRETS)
        try:
            with open(path) as f:
                saved = json.load(f)
            for k, v in saved.items():
                if k in self.d:
                    self.d[k] = v
        except FileNotFoundError:
            self.save()
        except Exception as e:
            print("[cfg] could not read %s: %s (using defaults)" % (path, e), file=sys.stderr)

    def __getitem__(self, k):
        return self.d[k]
    def get(self, k, default=None):
        return self.d.get(k, default)

    def save(self):
        os.makedirs(os.path.dirname(self.path) or ".", exist_ok=True)
        tmp = self.path + ".tmp"
        with open(tmp, "w") as f:
            json.dump(self.d, f, indent=2, sort_keys=True)
        os.chmod(tmp, 0o600)
        os.replace(tmp, self.path)

    def to_json(self, secrets_, admin):
        if admin:
            out = {k: v for k, v in self.d.items() if k not in SECRETS}
            if secrets_:
                out.update({k: v for k, v in self.d.items() if k in SECRETS})
            out["tgSet"] = bool(self.d.get("tgToken"))
        else:
            out = {k: self.d[k] for k in PUBLIC_KEYS}
        out["cfgVer"] = 4
        out["fw"] = VERSION
        out["gsmBuild"] = False
        out["platform"] = "rpi"
        return out

    def from_json(self, body):
        """Returns (error or None)."""
        for k, (lo, hi, allow_empty, msg) in LEN_RULES.items():
            if k in body and body[k] is not None:
                n = len(str(body[k]))
                if (n < lo or n > hi) and not (allow_empty and n == 0):
                    return msg
        for k, v in body.items():
            if k in ("auth", "token", "password", "cfgVer", "fw", "gsmBuild", "platform"):
                continue
            if k in self.d and v is not None:
                cur = self.d[k]
                try:
                    if isinstance(cur, bool):
                        v = v if isinstance(v, bool) else str(v).lower() in ("1", "true", "on")
                    elif isinstance(cur, int):
                        v = int(v)
                    elif isinstance(cur, float):
                        v = float(v)
                    elif isinstance(cur, str):
                        v = str(v)
                except (TypeError, ValueError):
                    continue
                self.d[k] = v
        d = self.d
        if not 1 <= d["apChannel"] <= 13: d["apChannel"] = 6
        if not 0.2 <= d["speedFactor"] <= 5: d["speedFactor"] = 1
        if not 0.01 <= d["rainPerTip"] <= 5: d["rainPerTip"] = 0.2794
        if d["logIntervalMin"] not in (1, 5, 10): d["logIntervalMin"] = 1
        if d["wifiMode"] not in ("ap", "sta", "both"): d["wifiMode"] = "both"
        if d["flyAvgMin"] not in (5, 10, 15, 20, 30): d["flyAvgMin"] = 20
        return None

# ---------------------------------------------------------------- state
class State:
    def __init__(self):
        self.f = {}                 # merged latest WR-01 frame
        self.kind = None
        self.frames = 0; self.bad = 0
        self.last_frame = 0.0
        self.baud = 0
        self.raw_dir = -1
        self.port_err = ""
        self.filter = SpeedFilter()
        self.rain = RainAcc()
        self.last_tip = 0
        self.tips_log = []          # (epoch, mm) of accepted tips, last 30 days
        self.day = None
        # open minute accumulator
        self.cur_min = 0
        self.acc = self.new_acc()
        self.recent = []            # last 60 completed minute records, oldest first
        self.wx = None; self.wx_t = 0; self.wx_err = ""
        self.wx_posted = False
    @staticmethod
    def new_acc():
        return {"sum": 0.0, "n": 0, "mx": 0.0, "mn": 1e9, "sx": 0.0, "sy": 0.0, "nd": 0, "rain": 0.0}

S = State()
CFG = None
DB = None
ARGS = None

def now():
    return time.time()

def link_ok():
    return S.last_frame and now() - S.last_frame < 10

def apply_offset(d):
    if d is None:
        return -1
    try:
        d = int(d)
    except (TypeError, ValueError):
        return -1
    if d <= 0 or d > 360:
        return -1
    return int(round(math.fmod(d + float(CFG["vaneOffset"]) + 720.0, 360.0))) % 360

def local_day(t):
    return int((t + CFG["tzOffsetMin"] * 60) // 86400)

# ---------------------------------------------------------------- storage
def db_open(path):
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    db = sqlite3.connect(path, check_same_thread=False)
    db.execute("PRAGMA journal_mode=WAL")
    db.execute("""CREATE TABLE IF NOT EXISTS minutes (t INTEGER PRIMARY KEY, s REAL, g REAL, l REAL,
                  sx REAL, sy REAL, nd INTEGER, rain REAL, n INTEGER, k INTEGER)""")
    db.execute("CREATE TABLE IF NOT EXISTS meta (k TEXT PRIMARY KEY, v TEXT)")
    db.commit()
    return db

def meta_get(k, default=None):
    r = DB.execute("SELECT v FROM meta WHERE k=?", (k,)).fetchone()
    return r[0] if r else default

def meta_set(k, v):
    DB.execute("INSERT OR REPLACE INTO meta VALUES (?,?)", (k, str(v))); DB.commit()

def store_minute(t0, acc, k):
    if acc["n"] == 0 and acc["rain"] <= 0:
        return None
    s = acc["sum"] / acc["n"] if acc["n"] else None
    g = acc["mx"] if acc["n"] else None
    l = acc["mn"] if acc["n"] else None
    rec = {"t": t0, "s": s, "g": g, "l": l, "sx": acc["sx"], "sy": acc["sy"], "nd": acc["nd"],
           "rain": acc["rain"], "n": acc["n"], "k": k}
    with LOCK:
        DB.execute("INSERT OR REPLACE INTO minutes VALUES (?,?,?,?,?,?,?,?,?,?)",
                   (t0, s, g, l, acc["sx"], acc["sy"], acc["nd"], acc["rain"], acc["n"], k))
        DB.commit()
        S.recent.append(rec)
        del S.recent[:-60]
    return rec

def load_recent():
    rows = DB.execute("SELECT t,s,g,l,sx,sy,nd,rain,n,k FROM minutes ORDER BY t DESC LIMIT 60").fetchall()
    S.recent = [dict(zip(("t", "s", "g", "l", "sx", "sy", "nd", "rain", "n", "k"), r)) for r in reversed(rows)]
    try:
        S.tips_log = json.loads(meta_get("tips", "[]"))
    except Exception:
        S.tips_log = []
    if S.tips_log:
        S.last_tip = int(S.tips_log[-1][0])
    # today's rain from stored minutes
    t = now()
    day0 = local_day(t) * 86400 - CFG["tzOffsetMin"] * 60
    r = DB.execute("SELECT COALESCE(SUM(rain),0) FROM minutes WHERE t>=?", (day0,)).fetchone()
    S.rain.today = float(r[0] or 0)

# ---------------------------------------------------------------- ingest
def num(v, default=-1.0):
    try:
        return float(v)
    except (TypeError, ValueError):
        return default

def calibrate(f):
    k = float(CFG["speedFactor"]); r = float(CFG["rainPerTip"]) / 0.2794
    f = json.loads(json.dumps(f))
    for key in ("instant", "2min", "10min", "custom"):
        p = f.get(key)
        if isinstance(p, dict):
            for kk in ("wind_speed", "gust"):
                if num(p.get(kk)) > 0:
                    p[kk] = num(p[kk]) * k
    for kk in ("rain_1hr", "rain_24hr", "rain_total"):
        if num(f.get(kk)) > 0:
            f[kk] = num(f[kk]) * r
    ref = -1.0
    for key in ("instant", "2min", "10min", "custom"):
        p = f.get(key)
        if isinstance(p, dict) and num(p.get("wind_speed")) > ref:
            ref = num(p.get("wind_speed"))
    for key in ("instant", "2min", "10min", "custom"):
        p = f.get(key)
        if not isinstance(p, dict):
            continue
        if p.get("wind_speed") is not None and not avg_plausible(num(p.get("wind_speed"))):
            p["wind_speed"] = -1
        if p.get("gust") is not None and not gust_plausible(num(p.get("gust")), ref):
            p["gust"] = -1
    return f

def close_minutes_until(m):
    """Advance the minute tracker to minute m."""
    K = int(CFG["logIntervalMin"])
    if S.cur_min == 0:
        S.cur_min = m
        return
    if m == S.cur_min:
        return
    if m > S.cur_min and m - S.cur_min < 120:
        # close the open minute; group into K-minute records
        start = S.cur_min
        if K == 1:
            store_minute(start * 60, S.acc, 1)
            S.acc = State.new_acc()
        else:
            S.period = getattr(S, "period", None) or State.new_acc()
            merge_acc(S.period, S.acc); S.acc = State.new_acc()
            if (start + 1) % K == 0:
                store_minute((start + 1 - K) * 60, S.period, K); S.period = State.new_acc()
        S.cur_min = m
        # minutes with no data in between are simply gaps
    elif m > S.cur_min + 1 or S.cur_min - m > 2:
        S.acc = State.new_acc(); S.period = State.new_acc(); S.cur_min = m   # big clock jump: drop partial
    # else: clock jitter < 2 min backwards: stay

def merge_acc(dst, src):
    dst["sum"] += src["sum"]; dst["n"] += src["n"]; dst["mx"] = max(dst["mx"], src["mx"])
    dst["mn"] = min(dst["mn"], src["mn"]); dst["sx"] += src["sx"]; dst["sy"] += src["sy"]
    dst["nd"] += src["nd"]; dst["rain"] += src["rain"]

def ingest(frame, sample):
    with LOCK:
        f = calibrate(frame)
        inst = f.get("instant") if isinstance(f.get("instant"), dict) else None
        if inst is not None and not S.filter.accept(num(inst.get("wind_speed"))):
            f.pop("instant", None); inst = None; sample = False; S.bad += 1
        for key in ("instant", "2min", "10min", "custom"):
            if key in f:
                S.f[key] = f[key]
        if f.get("rain_total") is not None:
            for kk in ("rain_1hr", "rain_24hr", "rain_total", "last_rain"):
                S.f[kk] = f.get(kk)
        S.kind = f.get("kind"); S.last_frame = now(); S.frames += 1
        if inst is not None:
            try:
                S.raw_dir = int(inst.get("wind_dir"))
            except (TypeError, ValueError):
                pass
        if sample:
            store_sample(f)

def store_sample(f):
    t = now()
    d = local_day(t)
    if S.day is None:
        S.day = d
    elif d != S.day:
        S.day = d
        day0 = d * 86400 - CFG["tzOffsetMin"] * 60
        r = DB.execute("SELECT COALESCE(SUM(rain),0) FROM minutes WHERE t>=?", (day0,)).fetchone()
        S.rain.today = float(r[0] or 0) + S.acc["rain"]; S.rain.tips_today = 0
    close_minutes_until(int(t // 60))
    inst = f.get("instant") if isinstance(f.get("instant"), dict) else {}
    spd = num(inst.get("wind_speed"))
    g = spd
    ref = spd
    for key in ("2min", "10min", "custom"):
        p = f.get(key)
        if isinstance(p, dict) and num(p.get("wind_speed")) > ref:
            ref = num(p.get("wind_speed"))
    cust = f.get("custom")
    if isinstance(cust, dict) and cust.get("gust") is not None and gust_plausible(num(cust.get("gust")), ref):
        g = max(g, num(cust.get("gust")))
    if not avg_plausible(spd):
        spd = -1
    if g >= 0 and not gust_plausible(g, ref):
        g = spd if spd >= 0 else -1
    a = S.acc
    if spd >= 0:
        a["sum"] += spd; a["n"] += 1
        if g >= 0:
            a["mx"] = max(a["mx"], g)
        a["mn"] = min(a["mn"], spd)
    dt = apply_offset(inst.get("wind_dir")) if inst else -1
    if dt >= 0:
        a["sx"] += math.sin(math.radians(dt)); a["sy"] += math.cos(math.radians(dt)); a["nd"] += 1
    if f.get("rain_total") is not None:
        add, ev = rain_accept(S.rain, num(f.get("rain_total")), float(CFG["rainPerTip"]))
        if add > 0.001:
            a["rain"] += add
            S.last_tip = int(t)
            S.tips_log.append([int(t), add])
            S.tips_log = [x for x in S.tips_log if x[0] >= t - 31 * 86400]
            meta_set("tips", json.dumps(S.tips_log))

def ticker():
    """Close minutes even when the WR-01 stops sending, and fetch the forecast."""
    while True:
        time.sleep(2)
        try:
            with LOCK:
                m = int(now() // 60)
                if S.cur_min and m > S.cur_min:
                    close_minutes_until(m)
        except Exception as e:
            print("[tick]", e, file=sys.stderr)

# ---------------------------------------------------------------- trend / flyability (store.cpp computeTrend)
def in_window(d):
    lo, hi = int(CFG["dirMin"]), int(CFG["dirMax"])
    return lo <= d <= hi if lo <= hi else (d >= lo or d <= hi)

def rec_dir(r):
    if not r["nd"]:
        return -1
    return int(round(math.degrees(math.atan2(r["sx"] / r["nd"], r["sy"] / r["nd"])) + 360)) % 360

def rec_sd(r):
    if not r["nd"]:
        return 0.0
    R = math.hypot(r["sx"], r["sy"]) / r["nd"]
    R = min(1.0, max(1e-9, R))
    return math.degrees(math.sqrt(-2 * math.log(R)))

def yamartino_pair(r):
    return r

def compute_trend():
    W = int(CFG["flyAvgMin"])
    t = {"slope": 0.0, "dchg": 0.0, "gf": 0.0, "sd": 0.0, "a10": -1, "g10": -1, "l10": -1, "d10": -1,
         "win": W, "fly": -1, "why": "no data"}
    n = 0; nW = 0; ndW = 0
    sx = sy = sxx = sxy = dsx = dsy = 0.0
    mxW, mnW, sumW, sdW = 0.0, 1e9, 0.0, 0.0
    def take(spd, gust, lull, dir_, dsd, inW, inSlope, slopeX):
        nonlocal n, nW, ndW, sx, sy, sxx, sxy, dsx, dsy, mxW, mnW, sumW, sdW
        if inSlope and spd is not None and spd >= 0:
            sx += slopeX; sy += spd; sxx += slopeX * slopeX; sxy += slopeX * spd; n += 1
        if not inW:
            return
        if spd is not None and spd >= 0:
            sumW += spd; nW += 1
        if gust is not None and gust_plausible(gust, spd if spd is not None and spd >= 0 else -1):
            mxW = max(mxW, gust)
        elif spd is not None and spd >= 0:
            mxW = max(mxW, spd)
        if lull is not None and lull < 1e8:
            mnW = min(mnW, lull)
        if dir_ is not None and dir_ >= 0 and dir_ != 0xFFFF:
            dd = dir_ % 360
            dsx += math.sin(math.radians(dd)); dsy += math.cos(math.radians(dd)); ndW += 1; sdW += dsd
    a = S.acc
    cur = None
    if a["n"]:
        mean = a["sum"] / a["n"]
        d = -1
        if a["nd"]:
            d = int(round(math.degrees(math.atan2(a["sx"] / a["nd"], a["sy"] / a["nd"])) + 360)) % 360
            if d == 0: d = 360
        cur = {"mean": mean, "dir": d}
        take(mean, a["mx"], a["mn"], d, 0, True, True, 0)
    recs = S.recent
    cnt = len(recs)
    items = []   # (age, rec)
    for i, r in enumerate(recs):
        items.append((cnt - i, r))
    for age, r in items:
        if not r["n"] or r["s"] is None:
            continue
        s_, g_, l_ = r["s"], r["g"], r["l"]
        if not avg_plausible(s_):
            continue
        if not stored_gust_ok(g_, s_):
            g_ = s_
        take(s_, g_, l_, rec_dir(r), rec_sd(r), age <= W, age <= 30, -age)
    if n >= 5:
        den = n * sxx - sx * sx
        if den > 0:
            t["slope"] = (n * sxy - sx * sy) / den * 10
    t["a10"] = sumW / nW if nW else -1
    t["g10"] = mxW if (nW and mxW > 0) else (t["a10"] if nW else -1)
    t["l10"] = mnW if (nW and mnW < 1e8) else -1
    t["d10"] = int(round(math.degrees(math.atan2(dsx, dsy)) + 360)) % 360 if ndW else -1
    t["sd"] = sdW / ndW if ndW else 0
    if t["a10"] > 0.3 and t["g10"] > 0:
        t["gf"] = t["g10"] / t["a10"]
    # direction change: mean dir of minutes 1..W (incl. current) vs W+1..2W
    def mean_dir(frm, to, inc_now):
        x = y = 0.0; ok = False
        if inc_now and frm <= 0 and a["nd"]:
            x += a["sx"]; y += a["sy"]; ok = True
        for age, r in items:
            if frm <= age <= to and r["nd"]:
                x += r["sx"]; y += r["sy"]; ok = True
        return (math.degrees(math.atan2(x, y)) % 360, ok)
    dn, okn = mean_dir(1, W, True)
    do, oko = mean_dir(W + 1, 2 * W, False)
    if okn and oko:
        t["dchg"] = math.fmod(dn - do + 540.0, 360.0) - 180.0
    if link_ok() and t["a10"] >= 0 and t["d10"] >= 0:
        av = t["a10"] * 3.6
        g = max(t["g10"], t["a10"]) * 3.6
        l = (t["l10"] if t["l10"] >= 0 else t["a10"]) * 3.6
        score, why = 2, []
        def fail(s):
            nonlocal score; score = 0; why.append(s)
        def warn(s):
            nonlocal score
            if score > 1: score = 1
            why.append(s)
        if not in_window(t["d10"]):
            fail("direction %d\u00b0 outside window %d-%d" % (t["d10"], CFG["dirMin"], CFG["dirMax"]))
        if av < CFG["flyMin"]:
            (fail if av < CFG["flyMin"] * 0.75 else warn)("too light" if av < CFG["flyMin"] * 0.75 else "light")
        if av > CFG["flyMax"]: fail("too strong")
        elif av > CFG["flyMax"] * 0.85: warn("near max wind")
        if g > CFG["flyGustMax"]: fail("gusts too strong")
        elif g > CFG["flyGustMax"] * 0.85: warn("gusty")
        if g - l > CFG["flyGustSpread"]: fail("gust spread %.0f km/h" % (g - l))
        elif g - l > CFG["flyGustSpread"] * 0.8: warn("turbulent")
        if t["slope"] * 3.6 > 4: warn("wind increasing")
        t["fly"] = score
        t["why"] = "; ".join(why) or "within limits"
    return t

def r2(v):
    if v is None:
        return -1
    return round(float(v) + 0.0, 2)

def period(key):
    p = S.f.get(key)
    return p if isinstance(p, dict) else None

def rain_sum_since(t0):
    r = DB.execute("SELECT COALESCE(SUM(rain),0) FROM minutes WHERE t>=?", (t0,)).fetchone()
    return float(r[0] or 0) + S.acc["rain"] + (getattr(S, "period", None) or {}).get("rain", 0)

# ---------------------------------------------------------------- network info (read-only)
def run(cmd, timeout=4):
    try:
        return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout).stdout
    except Exception:
        return ""

_net_cache = {"t": 0, "d": None}
def net_info():
    if _net_cache["d"] and now() - _net_cache["t"] < 10:
        return _net_cache["d"]
    ip, gw, iface = "", "", ""
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("1.1.1.1", 80)); ip = s.getsockname()[0]; s.close()
    except Exception:
        pass
    out = run(["ip", "route", "show", "default"])
    m = re.search(r"default via (\S+) dev (\S+)", out)
    if m:
        gw, iface = m.group(1), m.group(2)
    ssid, rssi = "", 0
    if iface.startswith("wl"):
        ssid = run(["iwgetid", "-r"]).strip()
        mm = re.search(r"signal:\s*(-?\d+)", run(["iw", "dev", iface, "link"]))
        if mm:
            rssi = int(mm.group(1))
    d = {"ip": ip, "gw": gw, "iface": iface, "ssid": ssid, "rssi": rssi,
         "hostname": socket.gethostname()}
    _net_cache.update(t=now(), d=d)
    return d

def mem_available():
    try:
        for ln in open("/proc/meminfo"):
            if ln.startswith("MemAvailable:"):
                return int(ln.split()[1]) * 1024
    except Exception:
        pass
    return 0

# ---------------------------------------------------------------- API payloads
def live_json():
    with LOCK:
        t = int(now())
        inst = period("instant") or {}
        w = {"s": r2(num(inst.get("wind_speed"))) if inst else -1,
             "d": apply_offset(inst.get("wind_dir")) if inst else -1,
             "draw": S.raw_dir}
        p2 = period("2min")
        if p2:
            w.update(s2=r2(num(p2.get("wind_speed"))), d2=apply_offset(p2.get("wind_dir")), g2=r2(num(p2.get("gust"))))
        p10 = period("10min")
        if p10:
            w.update(s10=r2(num(p10.get("wind_speed"))), d10=apply_offset(p10.get("wind_dir")), g10=r2(num(p10.get("gust"))))
        pc = period("custom")
        if pc:
            w["gc"] = r2(num(pc.get("gust")))
        rs = S.rain
        tnow = now()
        h1 = sum(x[1] for x in S.tips_log if x[0] >= tnow - 3600)
        since = (tnow - S.last_tip) if S.last_tip else 1e9
        rate = 0.0
        if h1 > 0.0001 and since < 3600:
            rate = h1 * (1 - since / 3600)
        lr = S.f.get("last_rain")
        d7 = sum(x[1] for x in S.tips_log if x[0] >= tnow - 7 * 86400)
        d30 = sum(x[1] for x in S.tips_log)
        rain = {"h1": r2(num(S.f.get("rain_1hr"))), "h24": r2(num(S.f.get("rain_24hr"))), "tot": r2(num(S.f.get("rain_total"))),
                "today": r2(rs.today + S.acc["rain"] + (getattr(S, "period", None) or {}).get("rain", 0)),
                "rate": r2(rate), "d7": r2(d7), "d30": r2(d30),
                "last": -1 if lr is None else int(lr),
                "tips": rs.tips_today, "seq": rs.seq, "lastTip": S.last_tip, "tipMm": CFG["rainPerTip"]}
        tr = compute_trend()
        trr = {k: (r2(v) if isinstance(v, float) else v) for k, v in tr.items()}
        ni = net_info()
        net = {"sta": bool(ni["ip"]), "ip": ni["ip"], "rssi": ni["rssi"], "clients": 0,
               "staState": "connected" if ni["ip"] else "off", "staSsid": ni["ssid"], "gw": ni["gw"],
               "inet": bool(ni["gw"]), "staErr": "", "apIp": "", "apSsid": "", "ch": 0,
               "mdns": ni["hostname"] + ".local", "wifiMode": "sta", "apUp": False, "apFallback": False,
               "apFallbackMsg": "", "excl": "sta", "staReconnects": 0, "staDiscReason": 0, "staDiscReasonTxt": "",
               "gsm": False, "reg": False, "data": False, "csq": 0, "op": "", "gip": "", "ginfo": "",
               "wx": S.wx_t, "wxErr": S.wx_err, "upLast": 0, "upCode": 0, "upN": 0,
               "platform": "rpi"}
        return {"t": t, "tv": True, "ts": "system", "up": int(now() - START), "ok": bool(link_ok()),
                "age": int(now() - S.last_frame) if S.last_frame else -1,
                "src": {"J": "json", "C": "csv", "M": "modbus"}.get(S.kind, "none"),
                "baud": S.baud, "frames": S.frames, "bad": S.bad, "w": w, "r": rain, "tr": trr,
                "alm": False, "net": net, "heap": mem_available(), "platform": "rpi"}

def hist_capacity():
    r = DB.execute("SELECT MIN(t), MAX(t), COUNT(*) FROM minutes").fetchone()
    oldest = r[0] or 0
    K = int(CFG["logIntervalMin"])
    free = shutil.disk_usage(ARGS.data).free
    per_day = 86400 / (60 * K)
    days = min(3650, int(free / (120 * per_day))) if per_day else 0   # capped at 10 years for display
    return {"recBytes": 120, "intMin": K, "minSlots": int(days * per_day), "minBytes": 0, "minDays": days,
            "hrSlots": 0, "hrBytes": 0, "hrDays": days, "flushMin": 1, "pending": 0,
            "oldestMin": oldest, "oldestHr": oldest, "minFull": False, "hrFull": False, "minFullAt": 0, "hrFullAt": 0,
            "records": r[2] or 0, "backend": "sqlite"}

def history(frm, to, pts, force_hourly=False):
    K = int(CFG["logIntervalMin"])
    span = max(60, to - frm)
    hourly = force_hourly or span > 14 * 86400
    res = 3600 if hourly else 60 * K
    pts = max(1, pts)
    step = max(res, ((span // res + pts - 1) // pts) * res)
    rows = DB.execute("SELECT t,s,g,l,sx,sy,nd,rain,n FROM minutes WHERE t>=? AND t<=? ORDER BY t",
                      ((frm // step) * step, to)).fetchall()
    buckets = {}
    for (t, s, g, l, sx, sy, nd, rain, n) in rows:
        b = buckets.setdefault((t // step) * step, {"s": 0.0, "sw": 0, "g": None, "l": None, "sx": 0.0, "sy": 0.0,
                                                   "nd": 0, "rain": 0.0, "sd": 0.0, "sdn": 0})
        b["rain"] += rain or 0
        if not n or s is None:
            continue
        if not avg_plausible(s):
            continue                                   # junk average: drop wind, keep rain
        if not stored_gust_ok(g, s):
            g = s
        g = max(g, s); l = min(l, s)
        b["s"] += s * n; b["sw"] += n
        b["g"] = g if b["g"] is None else max(b["g"], g)
        b["l"] = l if b["l"] is None else min(b["l"], l)
        if nd:
            b["sx"] += sx; b["sy"] += sy; b["nd"] += nd
            R = min(1.0, max(1e-9, math.hypot(sx, sy) / nd))
            b["sd"] += math.degrees(math.sqrt(-2 * math.log(R))); b["sdn"] += 1
    out = []
    for bs in sorted(buckets):
        b = buckets[bs]
        if b["sw"]:
            s = b["s"] / b["sw"]
            d = int(round(math.degrees(math.atan2(b["sx"], b["sy"]))) % 360) if b["nd"] else -1
            out.append([bs, round(s, 2), round(b["g"], 2), round(b["l"], 2), d, round(b["rain"], 2),
                        round(b["sd"] / b["sdn"]) if b["sdn"] else 0])
        else:
            out.append([bs, None, None, None, -1, round(b["rain"], 2), 0])
    return {"frm": frm, "to": to, "step": step, "res": res, "rows": out}

def parse_range(s):
    if not s:
        return 86400
    m = re.match(r"(\d+)([mhdy]?)", s)
    if not m:
        return 86400
    v, u = int(m.group(1)), m.group(2)
    return v * {"m": 60, "h": 3600, "d": 86400, "y": 365 * 86400}.get(u, 1) or 86400

# ---------------------------------------------------------------- forecast
def wx_url():
    return ("https://api.open-meteo.com/v1/forecast?latitude=%s&longitude=%s"
            "&current=temperature_2m,relative_humidity_2m,wind_speed_10m,wind_direction_10m,wind_gusts_10m,"
            "weather_code,pressure_msl,cloud_cover"
            "&hourly=temperature_2m,wind_speed_10m,wind_direction_10m,wind_gusts_10m,precipitation_probability,"
            "precipitation,weather_code&daily=sunrise,sunset&forecast_days=2&timezone=auto&wind_speed_unit=ms"
            % (CFG["lat"], CFG["lon"]))

def wx_loop():
    path = os.path.join(ARGS.data, "wx.json")
    try:
        S.wx = open(path, "rb").read(); S.wx_t = int(os.path.getmtime(path))
    except Exception:
        pass
    while True:
        wait = max(5, int(CFG["wxIntervalMin"]) * 60)
        if CFG["wxEnabled"]:
            try:
                req = urllib.request.Request(wx_url(), headers={"User-Agent": "sedgefield-wind-rpi/" + VERSION})
                body = urllib.request.urlopen(req, timeout=20).read()
                json.loads(body)
                S.wx, S.wx_t, S.wx_err = body, int(now()), ""
                with open(path, "wb") as f:
                    f.write(body)
            except Exception as e:
                S.wx_err = str(e)[:120]
        else:
            wait = 60
        time.sleep(wait)

# ---------------------------------------------------------------- notifications (ntfy / Telegram)
NOTE = {"seq": 0, "last": {"seq": 0, "ok": False, "ntfy": 0, "tg": 0, "at": 0, "err": ""}, "sent": 0}

def send_notify(title, msg):
    res = {"ntfy": 0, "tg": 0, "err": ""}
    if CFG["ntfyTopic"]:
        try:
            url = CFG["ntfyUrl"].rstrip("/") + "/" + CFG["ntfyTopic"]
            req = urllib.request.Request(url, data=msg.encode(), headers={"Title": title.encode("ascii", "ignore").decode(),
                                                                          "User-Agent": "sedgefield-wind-rpi"})
            res["ntfy"] = urllib.request.urlopen(req, timeout=15).status
        except Exception as e:
            res["err"] = str(e)[:100]
    if CFG["tgToken"] and CFG["tgChat"]:
        try:
            data = json.dumps({"chat_id": CFG["tgChat"], "text": title + "\n" + msg}).encode()
            req = urllib.request.Request("https://api.telegram.org/bot%s/sendMessage" % CFG["tgToken"], data=data,
                                         headers={"Content-Type": "application/json"})
            res["tg"] = urllib.request.urlopen(req, timeout=15).status
        except Exception as e:
            res["err"] = (res["err"] + " " + str(e)[:80]).strip()
    NOTE["last"] = {"seq": NOTE["seq"], "ok": res["ntfy"] == 200 or res["tg"] == 200, "ntfy": res["ntfy"],
                    "tg": res["tg"], "at": int(now()), "err": res["err"]}
    NOTE["sent"] += 1
    return NOTE["last"]

# ---------------------------------------------------------------- serial reader
BAUDS = [115200, 9600, 19200, 38400, 57600, 14400, 4800]

class SerialLink:
    def __init__(self):
        self.ser = None
        self.lock = threading.Lock()
        self.last_good = now()
        self.last_switch = now()
        self.baud_idx = -1
        self.last_inst_line = 0
        self.buf = b""

    def find_port(self):
        if ARGS.serial and ARGS.serial != "auto":
            return ARGS.serial
        for p in ("/dev/serial0", "/dev/ttyAMA0", "/dev/ttyUSB0", "/dev/ttyACM0", "/dev/ttyUSB1"):
            if os.path.exists(p):
                return p
        return None

    def open(self, baud):
        import serial
        if self.ser:
            try: self.ser.close()
            except Exception: pass
            self.ser = None
        port = self.find_port()
        if not port:
            raise RuntimeError("no serial port found (tried /dev/serial0, /dev/ttyAMA0, /dev/ttyUSB0, /dev/ttyACM0)")
        self.ser = serial.Serial(port, baud, timeout=0.2)
        S.baud = baud; self.buf = b""
        print("[wr01] %s @ %d baud (%s)" % (port, baud, CFG["wrMode"]), flush=True)

    def loop(self):
        baud = int(CFG["wrBaud"])
        while True:
            try:
                if self.ser is None:
                    self.open(baud)
                if CFG["wrMode"] == "modbus":
                    self.modbus_once()
                else:
                    self.text_once()
                if CFG["wrAutoBaud"] and CFG["wrMode"] != "modbus" and now() - self.last_good > 6 and now() - self.last_switch > 6:
                    self.last_switch = now()
                    self.baud_idx = (self.baud_idx + 1) % len(BAUDS)
                    baud = BAUDS[self.baud_idx]
                    self.open(baud)
            except Exception as e:
                S.port_err = str(e)[:160]
                print("[wr01] serial error: %s (retry in 5 s)" % e, flush=True)
                self.ser = None
                time.sleep(5)

    def text_once(self):
        data = self.ser.read(512)
        if not data:
            return
        self.buf += data
        while b"\n" in self.buf:
            line, self.buf = self.buf.split(b"\n", 1)
            self.handle_line(line.decode("utf-8", "ignore"))
        if len(self.buf) > 2000:
            self.buf = b""

    def handle_line(self, line):
        s = line.strip()
        if not s:
            return
        if s.startswith("{"):
            f = parse_json_line(s)
            if f:
                self.last_good = now()
                ingest(f, "instant" in f)
                return
        else:
            f = parse_csv(s)
            if f:
                self.last_good = now()
                if "instant" in f:
                    self.last_inst_line = now()
                sample = "instant" in f or now() - self.last_inst_line > 5
                if "instant" not in f and sample:
                    f["instant"] = f.get("2min") or f.get("custom") or {}
                ingest(f, sample)
                return
        S.bad += 1

    def modbus_once(self):
        with self.lock:
            self.ser.reset_input_buffer()
            self.ser.write(mb_read_req(int(CFG["mbAddr"]), 1, 19))
            r = self.ser.read(43)
        f = None
        for i in range(0, max(0, len(r) - 42)):
            f = mb_decode(r[i:], int(CFG["mbAddr"]))
            if f:
                break
        if f:
            self.last_good = now()
            ingest(f, True)
        time.sleep(1)

    def command(self, cmd, wait=1.2):
        if not self.ser:
            return "(serial port not open)"
        with self.lock:
            try:
                self.ser.reset_input_buffer()
                self.ser.write((cmd + "\r\n").encode())
                out, t0 = b"", now()
                while now() - t0 < wait:
                    chunk = self.ser.read(256)
                if chunk:
                    out += chunk
                self.buf = b""
                return out.decode("utf-8", "ignore")
            except Exception as e:
                return "(serial error: %s)" % e

LINK = SerialLink()

# ---------------------------------------------------------------- auth (webapi.cpp)
AUTH = {"fails": 0, "until": 0.0}
SESS = {}   # token -> last activity

def locked():
    if AUTH["until"] and now() >= AUTH["until"]:
        AUTH.update(fails=0, until=0.0)
    return AUTH["until"] > 0

def lock_json(err):
    lk = locked()
    return {"error": err, "locked": lk, "retrySec": int(max(0, AUTH["until"] - now()) + 0.999) if lk else 0,
            "left": 0 if lk else 5 - AUTH["fails"]}

def note_fail():
    if locked():
        return
    AUTH["fails"] += 1
    if AUTH["fails"] >= 5:
        AUTH["until"] = now() + 1800
        if CFG["nOn"] and CFG["nAdmin"]:
            threading.Thread(target=send_notify, args=("Wind station: admin sign-in locked", "5 wrong passwords."), daemon=True).start()

def token_ok(a, touch=True):
    if not a or a not in SESS:
        return False
    if now() - SESS[a] > 1800:
        SESS.pop(a, None); return False
    if touch:
        SESS[a] = now()
    return True

def looks_like_token(a):
    return len(a) == 16 and all(c in "0123456789abcdef" for c in a)

# ---------------------------------------------------------------- HTTP
WEB = None
MIME = {".htm": "text/html; charset=utf-8", ".html": "text/html; charset=utf-8", ".js": "application/javascript",
        ".css": "text/css", ".png": "image/png", ".svg": "image/svg+xml", ".ico": "image/x-icon", ".json": "application/json"}

class H(BaseHTTPRequestHandler):
    server_version = "SedgefieldWindPi/" + VERSION
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *a):
        if ARGS.verbose:
            sys.stderr.write("%s %s\n" % (self.address_string(), fmt % a))

    # helpers
    def body_json(self):
        n = int(self.headers.get("Content-Length", 0) or 0)
        raw = self.rfile.read(n) if n else b""
        self._raw = raw
        try:
            b = json.loads(raw.decode("utf-8", "ignore")) if raw else {}
            return b if isinstance(b, dict) else {}
        except Exception:
            return {}

    def js(self, obj, code=200, headers=None):
        b = obj if isinstance(obj, bytes) else json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(b)))
        self.send_header("Cache-Control", "no-store")
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(b)

    def deny(self):
        return self.js(lock_json("admin sign-in locked" if locked() else "admin password required"), 401)

    def auth_value(self, body=None):
        h = self.headers.get("X-Auth") or ""
        if h:
            return h
        q = parse_qs(urlparse(self.path).query)
        if q.get("auth"):
            return q["auth"][0]
        if isinstance(body, dict):
            return str(body.get("token") or body.get("auth") or "")
        return ""

    def is_admin(self, body=None):
        if not CFG["adminPass"]:
            return True
        a = self.auth_value(body)
        if token_ok(a):
            return True
        if not a or locked():
            return False
        if a == CFG["adminPass"]:
            AUTH["fails"] = 0; return True
        if not looks_like_token(a):
            note_fail()
        return False

    def do_HEAD(self):
        self.do_GET()

    def do_GET(self):
        u = urlparse(self.path)
        q = {k: v[0] for k, v in parse_qs(u.query).items()}
        p = u.path
        if p == "/api/live":
            return self.js(live_json())
        if p == "/api/stream":
            return self.stream()
        if p == "/api/config":
            admin = self.is_admin()
            if q.get("backup") == "1":
                if not admin:
                    return self.deny()
                return self.js(CFG.to_json(True, True), headers={"Content-Disposition": 'attachment; filename="weather-station-settings.json"'})
            return self.js(CFG.to_json(False, admin))
        if p == "/api/authstate":
            return self.js(lock_json(""))
        if p == "/api/session":
            if not self.is_admin():
                return self.deny()
            a = self.auth_value()
            rem = max(0, int(1800 - (now() - SESS[a]))) if a in SESS else 1800
            return self.js({"ok": True, "idleSec": 1800, "remainSec": rem})
        if p == "/api/status":
            if not self.is_admin():
                return self.deny()
            ni = net_info()
            du = shutil.disk_usage(ARGS.data)
            dbs = sum(os.path.getsize(os.path.join(ARGS.data, f)) for f in os.listdir(ARGS.data)) if os.path.isdir(ARGS.data) else 0
            return self.js({"fw": VERSION, "built": "Raspberry Pi", "platform": "rpi", "gsmBuild": False,
                            "up": int(now() - START), "reset": "service start", "resetInfo": "",
                            "heap": mem_available(), "maxBlock": mem_available(), "frag": 0,
                            "chip": "rpi", "flash": du.total, "sketch": 0, "sketchFree": du.free, "cpu": os.cpu_count() or 0,
                            "fsTotal": du.total, "fsUsed": du.used, "apSsid": "", "apIp": "", "clients": 0, "ch": 0, "mac": "",
                            "sta": bool(ni["ip"]), "staSsid": ni["ssid"], "staIp": ni["ip"], "rssi": ni["rssi"],
                            "staState": "connected" if ni["ip"] else "off", "gw": ni["gw"], "inet": bool(ni["gw"]), "staErr": "",
                            "wifiMode": "sta", "apUp": False, "apFallback": False, "excl": "sta", "staReconnects": 0,
                            "staDiscReason": 0, "staDiscReasonTxt": "", "kaMiss": 0, "disc": [],
                            "mdns": ni["hostname"] + ".local", "gsm": False, "gsmReg": False, "gsmData": False, "csq": 0,
                            "op": "", "ginfo": "", "t": int(now()), "tv": True, "ts": "system",
                            "link": bool(link_ok()), "age": int(now() - S.last_frame) if S.last_frame else -1,
                            "src": S.kind or "-", "baud": S.baud, "frames": S.frames, "bad": S.bad,
                            "vaneFault": bool(period("instant")) and str((period("instant") or {}).get("wind_dir")) == "0",
                            "alm": False, "minutesInRam": len(S.recent), "hist": hist_capacity(),
                            "serial": LINK.find_port() or "", "serialErr": S.port_err})
        if p == "/api/storage":
            if not self.is_admin():
                return self.deny()
            du = shutil.disk_usage(ARGS.data)
            return self.js({"total": du.total, "used": du.used, "minuteDays": 0, "hourDays": 0, "hist": hist_capacity(), "boots": []})
        if p in ("/api/history", "/api/history.csv"):
            csv_ = p.endswith(".csv")
            dl = q.get("download") == "1"
            if (csv_ or dl) and not self.is_admin():
                return self.deny()
            to = int(float(q.get("to", now())))
            frm = int(float(q["from"])) if "from" in q else to - parse_range(q.get("range", "24h"))
            pts = int(q.get("points", 30000 if (dl or csv_) else 720))
            if not dl and not csv_ and pts > 1500:
                pts = 1500
            pts = max(10, min(30000, pts))
            with LOCK:
                h = history(frm, to, pts, q.get("res") == "hour")
            if csv_:
                out = io.StringIO(); w = csv.writer(out, lineterminator="\n")
                w.writerow(["time_local", "epoch_utc", "wind_avg_kmh", "gust_kmh", "lull_kmh", "dir_deg_true", "dir_sd_deg", "rain_mm"])
                tz = CFG["tzOffsetMin"] * 60
                for row in h["rows"]:
                    k = lambda v: "" if v is None else round(v * 3.6, 1)
                    w.writerow([time.strftime("%Y-%m-%d %H:%M", time.gmtime(row[0] + tz)), row[0], k(row[1]), k(row[2]), k(row[3]), row[4], row[6], row[5]])
                b = out.getvalue().encode()
                self.send_response(200); self.send_header("Content-Type", "text/csv"); self.send_header("Content-Length", str(len(b)))
                self.send_header("Content-Disposition", 'attachment; filename="wind-history.csv"'); self.end_headers()
                self.wfile.write(b); return
            return self.js({"format": "sedgefield-wind-v1", "units": "m/s,mm,deg", "from": h["frm"], "to": h["to"],
                            "step": h["step"], "res": h["res"], "cols": ["t", "s", "g", "l", "d", "r", "sd"], "rows": h["rows"]})
        if p == "/api/weather":
            if not S.wx:
                return self.js({"error": "no cached forecast"}, 404)
            self.send_response(200); self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(S.wx))); self.send_header("X-Fetched", str(S.wx_t))
            self.send_header("Access-Control-Expose-Headers", "X-Fetched"); self.end_headers()
            self.wfile.write(S.wx); return
        if p == "/api/ota":
            if not self.is_admin():
                return self.deny()
            return self.js({"error": "not supported on the Raspberry Pi edition", "supported": False, "platform": "rpi",
                            "sketch": 0, "free": 0, "max": 0, "md5": "", "flash": 0, "fs": 0, "arduinoOta": False,
                            "host": socket.gethostname(), "fw": VERSION})
        if p == "/api/notify/status":
            if not self.is_admin():
                return self.deny()
            return self.js({"on": CFG["nOn"], "ntfy": bool(CFG["ntfyTopic"]), "tg": bool(CFG["tgToken"] and CFG["tgChat"]),
                            "queued": 0, "sent": NOTE["sent"], "dropped": 0, "online": True, "timeOk": True,
                            "heap": mem_available(), "last": NOTE["last"]})
        if p == "/api/wifi/scan":
            if not self.is_admin():
                return self.deny()
            return self.js({"state": "done", "networks": [],
                            "note": "Wi-Fi is managed by Raspberry Pi OS (nmcli / raspi-config), not by the dashboard."})
        if p.startswith("/firmware/"):
            return self.js({"error": "not supported on the Raspberry Pi edition"}, 404)
        if p == "/update":
            self.send_response(302); self.send_header("Location", "/#tools"); self.send_header("Content-Length", "0"); self.end_headers(); return
        if p in ("/generate_204", "/gen_204"):
            self.send_response(204); self.send_header("Content-Length", "0"); self.end_headers(); return
        if p.startswith("/api/"):
            return self.js({"error": "not found"}, 404)
        return self.serve_static(p)

    def serve_static(self, p):
        if p in ("", "/"):
            p = "/index.htm"
        rel = os.path.normpath(p.lstrip("/"))
        if rel.startswith(".."):
            self.send_error(403); return
        path = os.path.join(WEB, rel)
        if not os.path.isfile(path):
            self.send_error(404); return
        data = open(path, "rb").read()
        self.send_response(200)
        self.send_header("Content-Type", MIME.get(os.path.splitext(path)[1], "application/octet-stream"))
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "max-age=60")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(data)

    def stream(self):
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Connection", "keep-alive")
        self.send_header("X-Accel-Buffering", "no")
        self.end_headers()
        try:
            self.wfile.write(b"retry: 3000\n\n")
            last_frames, last_t = -1, 0
            while True:
                if S.frames != last_frames or now() - last_t >= 1:
                    last_frames, last_t = S.frames, now()
                    self.wfile.write(("data: " + json.dumps(live_json()) + "\n\n").encode())
                else:
                    self.wfile.write(b": keepalive\n\n")
                self.wfile.flush()
                time.sleep(1)
        except Exception:
            return

    def do_POST(self):
        u = urlparse(self.path)
        p = u.path
        b = self.body_json()
        if p == "/api/login":
            if locked():
                return self.js(lock_json("admin sign-in locked"), 429)
            pw = str(b.get("password") or b.get("auth") or "")
            if not pw:
                return self.js(lock_json("enter the admin password"), 401)
            if pw == CFG["adminPass"]:
                AUTH["fails"] = 0
                tok = secrets.token_hex(8)
                SESS[tok] = now()
                if len(SESS) > 8:
                    for k in sorted(SESS, key=SESS.get)[:len(SESS) - 8]:
                        SESS.pop(k, None)
                return self.js({"ok": True, "token": tok, "idleSec": 1800})
            note_fail()
            return self.js(lock_json("admin sign-in locked" if locked() else "wrong password"), 429 if locked() else 401)
        if p == "/api/logout":
            SESS.pop(self.auth_value(b), None)
            return self.js({"ok": True})
        if p == "/api/time":
            # The Pi keeps its own clock (systemd-timesyncd / NTP); nothing to set.
            if b.get("force") and not self.is_admin(b):
                return self.deny()
            return self.js({"used": False})
        if p == "/api/weather":
            raw = getattr(self, "_raw", b"")
            try:
                json.loads(raw)
                S.wx = raw; S.wx_t = int(parse_qs(u.query).get("t", [int(now())])[0])
                return self.js({"ok": True})
            except Exception:
                return self.js({"ok": False}, 400)
        if p == "/update":
            if not self.is_admin(b):
                return self.deny()
            return self.js({"error": "OTA firmware update is not supported on the Raspberry Pi edition. Update with git pull and restart the service."}, 501)
        if p == "/api/notify/test":
            if not self.is_admin(b):
                return self.deny()
            if not CFG["ntfyTopic"] and not (CFG["tgToken"] and CFG["tgChat"]):
                return self.js({"error": "Set an ntfy topic or a Telegram bot token and chat id first (and Save)."}, 400)
            NOTE["seq"] += 1
            threading.Thread(target=send_notify, args=("Wind station test", "Test notification from the Raspberry Pi station."), daemon=True).start()
            return self.js({"ok": True, "seq": NOTE["seq"]})
        need = p in ("/api/config", "/api/restart", "/api/reboot", "/api/clear", "/api/wifi/sta", "/api/wifi/mode",
                     "/api/wifi/forget", "/api/wr01")
        if need and not self.is_admin(b):
            return self.deny()
        if p == "/api/config":
            old = CFG["adminPass"]
            err = CFG.from_json(b)
            if err:
                return self.js({"error": err}, 400)
            try:
                CFG.save()
            except Exception as e:
                return self.js({"error": "could not write config: %s" % e}, 500)
            if CFG["adminPass"] != old:
                SESS.clear()
            return self.js({"ok": True, "reboot": False, "apSsid": CFG["apSsid"]})
        if p in ("/api/restart", "/api/reboot"):
            if ARGS.allow_restart:
                def later():
                    time.sleep(1.5)
                    subprocess.run(["sudo", "-n", "systemctl", "restart", "weather-station.service"])
                threading.Thread(target=later, daemon=True).start()
                return self.js({"ok": True})
            return self.js({"error": "restart is disabled; run: sudo systemctl restart weather-station"}, 501)
        if p == "/api/clear":
            if str(b.get("confirm", "")) != "DELETE":
                return self.js({"error": "type DELETE to confirm"}, 400)
            what = b.get("what", "history")
            with LOCK:
                if what in ("history", "all"):
                    DB.execute("DELETE FROM minutes"); DB.commit(); S.recent = []
                if what in ("rain", "all"):
                    S.tips_log = []; meta_set("tips", "[]"); S.rain.today = 0; S.acc["rain"] = 0
                if what == "all":
                    S.wx = None
            if b.get("wr01"):
                LINK.command("!1000=1", 0.8)
            return self.js({"ok": True})
        if p == "/api/wr01":
            cmds = b.get("cmds") if isinstance(b.get("cmds"), list) else [b.get("cmd", "")]
            return self.js({"replies": [{"cmd": c, "reply": LINK.command(str(c), 0.9 if len(cmds) > 1 else 1.5)} for c in cmds]})
        if p in ("/api/wifi/sta", "/api/wifi/mode", "/api/wifi/forget"):
            return self.js({"error": "Wi-Fi is managed by Raspberry Pi OS on this station (nmcli / raspi-config)."}, 501)
        return self.js({"error": "not found"}, 404)

def main():
    global CFG, DB, ARGS, WEB
    here = os.path.dirname(os.path.abspath(__file__))
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--port", type=int, default=int(os.environ.get("WS_PORT", "8080")))
    ap.add_argument("--bind", default="0.0.0.0")
    ap.add_argument("--serial", default=os.environ.get("WS_SERIAL", "auto"), help="serial device, or auto")
    ap.add_argument("--data", default=os.environ.get("WS_DATA", os.path.join(here, "data")))
    ap.add_argument("--web", default=os.environ.get("WS_WEB", os.path.join(here, "..", "web")))
    ap.add_argument("--no-serial", action="store_true", help="serve the dashboard without opening a serial port")
    ap.add_argument("--allow-restart", action="store_true", help="let the dashboard Restart button restart the systemd service")
    ap.add_argument("-v", "--verbose", action="store_true")
    ARGS = ap.parse_args()
    ARGS.data = os.path.abspath(ARGS.data)
    WEB = os.path.abspath(ARGS.web)
    os.makedirs(ARGS.data, exist_ok=True)
    CFG = Settings(os.path.join(ARGS.data, "settings.json"))
    DB = db_open(os.path.join(ARGS.data, "history.sqlite"))
    load_recent()
    if not ARGS.no_serial:
        threading.Thread(target=LINK.loop, daemon=True).start()
    threading.Thread(target=ticker, daemon=True).start()
    threading.Thread(target=wx_loop, daemon=True).start()
    srv = ThreadingHTTPServer((ARGS.bind, ARGS.port), H)
    srv.daemon_threads = True
    print("Sedgefield Wind (Raspberry Pi) %s: http://%s:%d  data=%s web=%s" % (VERSION, ARGS.bind, ARGS.port, ARGS.data, WEB), flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        with LOCK:
            if S.cur_min:
                store_minute(S.cur_min * 60, S.acc, 1)

if __name__ == "__main__":
    main()
