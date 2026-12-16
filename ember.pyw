"""
Ember - a home-made f.lux replacement for Windows (built with Claude, Dec 2026).

What it does
  * Warms the screen colour after sunset (sunrise/sunset for the place set in Settings), warmer again late at night,
    back to daylight at wake-up / sunrise - via the display gamma ramp (like f.lux).
  * Also dims the monitors' REAL backlight (DDC/CI) on the same schedule - f.lux can't do that.
  * Game mode: true colours while a game is in the foreground (brightness is left alone).
  * Hotkeys (Ctrl+Alt+...): PgUp/PgDn brightness, Home/End cooler/warmer, Pause = off for 1 h, Insert = show window.
  * Tray icon + Homepage-style window, single instance, starts with Windows (--tray).
  * Desk link (optional): reports what the screen is doing to the govee-monitor app on the Pi, so the desk
    LEDs can follow the screen ("Screen" mode), the desk/climate pages and Homepage can show it, and
    Ember shows the room temperature + desk LED colour. The desk password is read from Homelab Suite's
    DPAPI-encrypted config - nothing typed, nothing stored in plain text.

Files: settings ~\\.ember\\config.json, log ~\\.ember\\ember.log
Self-test: python ember.pyw --selftest
"""
import base64, ctypes, ctypes.wintypes as W, datetime as dt, json, math, os, queue, socket, struct, subprocess, sys
import threading, time, traceback, urllib.parse, urllib.request
import tkinter as tk

APP, VERSION = "Ember", "v1"
# Settings live in C:\Users\<you>\.ember, not AppData: AppData writes from apps started inside a sandboxed app
# (e.g. the Claude desktop app) are redirected to a private copy that the login-started Ember never sees.
_OLD = os.path.join(os.environ.get("APPDATA", os.path.expanduser("~")), APP)
APPDATA = os.path.join(os.path.expanduser("~"), ".ember")
if not os.path.isdir(APPDATA) and os.path.isdir(_OLD):
    try:
        import shutil
        shutil.copytree(_OLD, APPDATA)
    except Exception:
        pass
os.makedirs(APPDATA, exist_ok=True)
CFG_PATH, LOG_PATH, ICO_PATH = (os.path.join(APPDATA, n) for n in ("config.json", "ember.log", "ember.ico"))
SUITE_CFG = os.path.join(os.path.expanduser("~"), "homelab_suite.config.json")
SINGLE_PORT = 47813
NO_WINDOW = 0x08000000

user32, gdi32, kernel32, shell32, dxva2 = (ctypes.windll.user32, ctypes.windll.gdi32, ctypes.windll.kernel32,
                                           ctypes.windll.shell32, ctypes.windll.dxva2)
LRESULT = ctypes.c_ssize_t

# Homepage palette (same as Homelab Suite / the desk pages)
C = {"bg": "#0b1120", "panel": "#0f172a", "card": "#131c2e", "tile": "#0d1526", "chip": "#1e293b", "chip_hi": "#27354d",
     "border": "#1f2b40", "border_hi": "#334155", "text": "#e2e8f0", "strong": "#f1f5f9", "muted": "#94a3b8", "dim": "#64748b",
     "accent": "#38bdf8", "green": "#4ade80", "amber": "#fcd34d", "rose": "#fb7185", "purple": "#c084fc", "orange": "#fb923c"}
F = "Segoe UI"

DEFAULTS = {
    "place": "London", "lat": 51.51, "lon": -0.13,                # change to your own town in Settings
    "day_k": 6500, "evening_k": 2700, "late_k": 2300,             # f.lux had 6500 / 2700 / 2700
    "late_time": "00:30", "wake_time": "07:00", "fade_min": 45,
    "brightness_enabled": True, "day_bri": 100, "evening_bri": 80, "late_bri": 55,
    "game_mode": True,
    "game_exes": ["GTA5.exe", "GTA5_Enhanced.exe", "GTA6.exe", "cs2.exe", "FortniteClient-Win64-Shipping.exe",
                  "RocketLeague.exe", "Overwatch.exe", "VALORANT-Win64-Shipping.exe", "javaw.exe"],
    "game_folders": ["\\steamapps\\common\\", "\\Epic Games\\", "\\Rockstar Games\\", "\\Ubisoft Game Launcher\\games\\"],
    "not_games": ["steam.exe", "steamwebhelper.exe", "EpicGamesLauncher.exe", "EpicWebHelper.exe", "wallpaper32.exe",
                  "wallpaper64.exe", "ui32.exe", "Launcher.exe", "LauncherPatcher.exe", "SocialClubHelper.exe"],
    "hotkeys": True, "osd": True,
    "desk_link": False, "desk_url": "",                          # optional: your own govee-monitor address
    "win_pos": None,
}


def log(msg):
    try:
        if os.path.exists(LOG_PATH) and os.path.getsize(LOG_PATH) > 512_000:
            os.replace(LOG_PATH, LOG_PATH + ".old")
        with open(LOG_PATH, "a", encoding="utf-8") as f:
            f.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')} {msg}\n")
    except Exception:
        pass


def load_cfg():
    cfg = json.loads(json.dumps(DEFAULTS))
    try:
        with open(CFG_PATH, encoding="utf-8") as f:
            cfg.update(json.load(f))
    except FileNotFoundError:
        pass
    except Exception as e:
        log(f"config unreadable, using defaults: {e}")
    return cfg


def save_cfg(cfg):
    tmp = CFG_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(cfg, f, indent=2)
    os.replace(tmp, CFG_PATH)


def hm(s):
    h, m = (int(x) for x in str(s).strip().split(":"))
    if not (0 <= h < 24 and 0 <= m < 60):
        raise ValueError(s)
    return h * 60 + m


def fmt_min(m):
    m = int(round(m)) % 1440
    return f"{m // 60:02d}:{m % 60:02d}"


# ================================================================ colour maths
def kelvin_rgb(k):
    """Black-body colour (Tanner Helland fit), 0..1 per channel, normalised so 6500 K = pure white."""
    def raw(k):
        t = k / 100.0
        if t <= 66:
            r = 255.0
            g = 99.4708025861 * math.log(t) - 161.1195681661
            b = 0.0 if t <= 19 else 138.5177312231 * math.log(t - 10) - 305.0447927307
        else:
            r = 329.698727446 * (t - 60) ** -0.1332047592
            g = 288.1221695283 * (t - 60) ** -0.0755148492
            b = 255.0
        return [max(0.0, min(255.0, v)) for v in (r, g, b)]
    ref = raw(6500)
    return tuple(max(0.0, min(1.0, v / rv)) for v, rv in zip(raw(max(1000, min(10000, k))), ref))


def kelvin_hex(k, lift=0.0):
    r, g, b = kelvin_rgb(k)
    r, g, b = (v + (1 - v) * lift for v in (r, g, b))
    return "#%02x%02x%02x" % tuple(int(v * 255) for v in (r, g, b))


def mix(c1, c2, t):
    a = [int(c1[i:i + 2], 16) for i in (1, 3, 5)]
    b = [int(c2[i:i + 2], 16) for i in (1, 3, 5)]
    return "#%02x%02x%02x" % tuple(int(x + (y - x) * t) for x, y in zip(a, b))


# ================================================================ sun
def sun_times(day, lat, lon):
    """(sunrise, sunset) in minutes after LOCAL midnight of `day` (classic almanac algorithm, ~1 min accuracy)."""
    def ut(rising):
        n = day.timetuple().tm_yday
        lng_h = lon / 15.0
        t = n + ((6 if rising else 18) - lng_h) / 24.0
        M = 0.9856 * t - 3.289
        L = (M + 1.916 * math.sin(math.radians(M)) + 0.020 * math.sin(math.radians(2 * M)) + 282.634) % 360
        RA = math.degrees(math.atan(0.91764 * math.tan(math.radians(L)))) % 360
        RA = (RA + (math.floor(L / 90) * 90 - math.floor(RA / 90) * 90)) / 15.0
        sin_dec = 0.39782 * math.sin(math.radians(L))
        cos_dec = math.cos(math.asin(sin_dec))
        cos_h = (math.cos(math.radians(90.833)) - sin_dec * math.sin(math.radians(lat))) / (cos_dec * math.cos(math.radians(lat)))
        if cos_h > 1 or cos_h < -1:
            return None
        H = (360 - math.degrees(math.acos(cos_h)) if rising else math.degrees(math.acos(cos_h))) / 15.0
        T = H + RA - 0.06571 * t - 6.622
        return (T - lng_h) % 24
    out = []
    for rising in (True, False):
        u = ut(rising)
        if u is None:
            out.append(6 * 60 if rising else 18 * 60)
            continue
        utc = dt.datetime.combine(day, dt.time(0), tzinfo=dt.timezone.utc) + dt.timedelta(hours=u)
        local = utc.astimezone()
        out.append((local.date() - day).days * 1440 + local.hour * 60 + local.minute + local.second / 60)
    return out[0], out[1]


# ================================================================ schedule
class Schedule:
    def __init__(self, cfg):
        self.cfg = cfg
        self._day = None

    def refresh(self, today=None):
        today = today or dt.date.today()
        if self._day != today:
            self.sunrise, self.sunset = sun_times(today, self.cfg["lat"], self.cfg["lon"])
            self._day = today
        self.late, self.wake = hm(self.cfg["late_time"]), hm(self.cfg["wake_time"])

    def base(self, m):
        """Un-faded phase at minute-of-day m -> (name, kelvin, brightness)."""
        c = self.cfg
        m %= 1440
        late, wake = self.late, self.wake
        in_late = (late <= m < wake) if late < wake else (m >= late or m < wake)
        if in_late:
            return "Late night", c["late_k"], c["late_bri"]
        if self.sunrise <= m < self.sunset:
            return "Daytime", c["day_k"], c["day_bri"]
        return "Evening", c["evening_k"], c["evening_bri"]

    def at(self, m):
        """Faded value: the average of the phase over the last `fade_min` minutes = a straight-line ramp
        after every change, and it works across midnight with no special cases."""
        fade = max(1, int(self.cfg["fade_min"]))
        n = 30
        ks, bs = 0.0, 0.0
        for i in range(n):
            _, k, b = self.base(m - fade * i / (n - 1))
            ks += k
            bs += b
        return self.base(m)[0], ks / n, bs / n

    def next_change(self, m):
        """(minutes until, label) of the next moment the phase changes."""
        cur = self.base(m)[0]
        for step in range(1, 1441):
            if self.base(m + step)[0] != cur:
                return step, self.base(m + step)[0]
        return None, None


# ================================================================ screen colour (gamma ramp)
class Gamma:
    def __init__(self):
        gdi32.CreateDCW.restype = W.HDC
        gdi32.CreateDCW.argtypes = [W.LPCWSTR, W.LPCWSTR, W.LPCWSTR, ctypes.c_void_p]
        gdi32.SetDeviceGammaRamp.argtypes = [W.HDC, ctypes.c_void_p]
        gdi32.DeleteDC.argtypes = [W.HDC]
        self.ok = {}

    @staticmethod
    def displays():
        class DISPLAY_DEVICEW(ctypes.Structure):
            _fields_ = [("cb", W.DWORD), ("DeviceName", W.WCHAR * 32), ("DeviceString", W.WCHAR * 128),
                        ("StateFlags", W.DWORD), ("DeviceID", W.WCHAR * 128), ("DeviceKey", W.WCHAR * 128)]
        out, i = [], 0
        while True:
            d = DISPLAY_DEVICEW()
            d.cb = ctypes.sizeof(d)
            if not user32.EnumDisplayDevicesW(None, i, ctypes.byref(d), 0):
                break
            if d.StateFlags & 0x1:                       # attached to the desktop
                out.append(d.DeviceName)
            i += 1
        return out

    def apply(self, kelvin):
        r, g, b = kelvin_rgb(kelvin)
        ramp = (W.WORD * 768)()
        for i in range(256):
            v = i * 257
            ramp[i], ramp[256 + i], ramp[512 + i] = int(v * r), int(v * g), int(v * b)
        for name in self.displays():
            hdc = gdi32.CreateDCW(name, None, None, None)
            if not hdc:
                continue
            try:
                self.ok[name] = bool(gdi32.SetDeviceGammaRamp(hdc, ctypes.byref(ramp)))
            finally:
                gdi32.DeleteDC(hdc)
        return all(self.ok.values()) if self.ok else False

    def reset(self):
        self.apply(6500)


# ================================================================ real brightness (DDC/CI)
class _PM(ctypes.Structure):
    _fields_ = [("h", W.HANDLE), ("d", W.WCHAR * 128)]


class _MIX(ctypes.Structure):
    _fields_ = [("cbSize", W.DWORD), ("rcMonitor", W.RECT), ("rcWork", W.RECT), ("dwFlags", W.DWORD), ("szDevice", W.WCHAR * 32)]


MONENUM = ctypes.WINFUNCTYPE(W.BOOL, W.HMONITOR, W.HDC, ctypes.POINTER(W.RECT), W.LPARAM)


def monitor_names():
    """Friendly names (EDID) per display, best effort, via WMI in PowerShell (done once at start)."""
    try:
        ps = ("Get-CimInstance -Namespace root\\wmi -ClassName WmiMonitorID | ForEach-Object { "
              "(($_.UserFriendlyName | Where-Object {$_ -ne 0} | ForEach-Object {[char]$_}) -join '') }")
        out = subprocess.run(["powershell", "-NoProfile", "-Command", ps], capture_output=True, text=True,
                             timeout=15, creationflags=NO_WINDOW).stdout
        return [l.strip() for l in out.splitlines() if l.strip()]
    except Exception:
        return []


class Brightness(threading.Thread):
    """Owns the physical-monitor handles; applies only the latest wanted value (DDC calls are slow)."""
    def __init__(self):
        super().__init__(daemon=True)
        self.want, self.cur, self.mons, self.lock = None, {}, [], threading.Lock()
        self.event = threading.Event()
        self.names = []
        dxva2.GetMonitorBrightness.argtypes = [W.HANDLE, ctypes.POINTER(W.DWORD)] * 1 + [ctypes.POINTER(W.DWORD)] * 2
        dxva2.SetMonitorBrightness.argtypes = [W.HANDLE, W.DWORD]

    def enumerate(self):
        found = []

        def cb(hmon, hdc, rect, data):
            n = W.DWORD()
            if dxva2.GetNumberOfPhysicalMonitorsFromHMONITOR(hmon, ctypes.byref(n)) and n.value:
                arr = (_PM * n.value)()
                if dxva2.GetPhysicalMonitorsFromHMONITOR(hmon, n.value, arr):
                    mi = _MIX()
                    mi.cbSize = ctypes.sizeof(mi)
                    user32.GetMonitorInfoW(hmon, ctypes.byref(mi))
                    for pm in arr:
                        found.append({"h": pm.h, "display": mi.szDevice, "primary": bool(mi.dwFlags & 1), "ddc": None})
            return True
        user32.EnumDisplayMonitors(None, None, MONENUM(cb), 0)
        for i, m in enumerate(found):
            lo, cur, hi = W.DWORD(), W.DWORD(), W.DWORD()
            if dxva2.GetMonitorBrightness(m["h"], ctypes.byref(lo), ctypes.byref(cur), ctypes.byref(hi)):
                m.update(ddc=True, lo=lo.value, hi=hi.value, value=cur.value)
            else:
                m.update(ddc=False, value=None)
            m["name"] = self.names[i] if i < len(self.names) else f"Monitor {i + 1}"
        with self.lock:
            old, self.mons = self.mons, found
        for m in old:
            try:
                dxva2.DestroyPhysicalMonitor(m["h"])
            except Exception:
                pass

    def set(self, pct):
        self.want = int(round(max(0, min(100, pct))))
        self.event.set()

    def run(self):
        self.names = monitor_names()
        self.enumerate()
        applied, last_enum = None, time.time()
        while True:
            self.event.wait(5)
            self.event.clear()
            if time.time() - last_enum > 300:            # monitors replugged / woke up
                self.enumerate()
                last_enum, applied = time.time(), None
            want = self.want
            if want is None or want == applied:
                continue
            fails = 0
            with self.lock:
                for m in self.mons:
                    if not m["ddc"]:
                        continue
                    v = int(m["lo"] + (m["hi"] - m["lo"]) * want / 100)
                    if dxva2.SetMonitorBrightness(m["h"], v):
                        m["value"] = v
                    else:
                        fails += 1
            if fails:
                log(f"DDC brightness failed on {fails} monitor(s); re-enumerating")
                self.enumerate()
                applied = None
            else:
                applied = want


# ================================================================ foreground game detection
def foreground_exe():
    user32.GetForegroundWindow.restype = W.HWND
    hwnd = user32.GetForegroundWindow()
    if not hwnd:
        return None, None
    pid = W.DWORD()
    user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
    kernel32.OpenProcess.restype = W.HANDLE
    h = kernel32.OpenProcess(0x1000, False, pid.value)
    if not h:
        return None, None
    try:
        buf, n = ctypes.create_unicode_buffer(1024), W.DWORD(1024)
        if kernel32.QueryFullProcessImageNameW(h, 0, buf, ctypes.byref(n)):
            return buf.value, os.path.basename(buf.value)
    finally:
        kernel32.CloseHandle(h)
    return None, None


def is_game(cfg, path, exe):
    if not exe:
        return False
    low = exe.lower()
    if low in (x.lower() for x in cfg["not_games"]):
        return False
    if low in (x.lower() for x in cfg["game_exes"]):
        return True
    p = path.lower()
    if "\\epic games\\launcher\\" in p:
        return False
    return any(f.lower() in p for f in cfg["game_folders"])


# ================================================================ desk link (govee-monitor on the Pi)
def suite_desk_password():
    """Reads the desk password Homelab Suite already stores (DPAPI - only this Windows user can decrypt)."""
    class BLOB(ctypes.Structure):
        _fields_ = [("cbData", W.DWORD), ("pbData", ctypes.POINTER(ctypes.c_char))]
    try:
        with open(SUITE_CFG, encoding="utf-8") as f:
            enc = (json.load(f).get("secrets") or {}).get("desk_password")
        if not enc:
            return ""
        data = base64.b64decode(enc)
        buf = ctypes.create_string_buffer(data, len(data))
        bin_, bout = BLOB(len(data), ctypes.cast(buf, ctypes.POINTER(ctypes.c_char))), BLOB()
        if not ctypes.windll.crypt32.CryptUnprotectData(ctypes.byref(bin_), None, None, None, None, 0x1, ctypes.byref(bout)):
            return ""
        try:
            return ctypes.string_at(bout.pbData, bout.cbData).decode()
        finally:
            kernel32.LocalFree.argtypes = [ctypes.c_void_p]
            kernel32.LocalFree(ctypes.cast(bout.pbData, ctypes.c_void_p))
    except Exception as e:
        log(f"desk password not readable: {e}")
        return ""


class DeskLink(threading.Thread):
    """Every 20 s (or straight away on a change): push Ember's state, read lights + climate back."""
    def __init__(self, app):
        super().__init__(daemon=True)
        self.app, self.kick = app, threading.Event()
        self.token = suite_desk_password()
        self.lights = self.climate = None
        self.ok, self.error, self.mode_wanted = False, "", None

    def _get(self, path, params=None, auth=False):
        url = self.app.cfg["desk_url"].rstrip("/") + path + ("?" + urllib.parse.urlencode(params) if params else "")
        h = {"User-Agent": f"Ember/{VERSION}", "Accept": "application/json"}
        if auth:
            h.update({"X-Auth-Token": self.token, "X-Actor": "james"})
        with urllib.request.urlopen(urllib.request.Request(url, headers=h), timeout=5) as r:
            return json.loads(r.read().decode() or "{}")

    def set_mode(self, mode):
        self.mode_wanted = mode
        self.kick.set()

    def run(self):
        while True:
            self.kick.wait(20)
            self.kick.clear()
            if not self.app.cfg["desk_link"]:
                self.ok, self.error = False, "off"
                continue
            try:
                if not self.token:
                    self.token = suite_desk_password()
                st = self.app.state_for_desk()
                if self.token:
                    self._get("/api/ember", st, auth=True)
                    if self.mode_wanted:
                        self._get("/api/mode", {"mode": self.mode_wanted}, auth=True)
                        self.mode_wanted = None
                self.lights = self._get("/api/lights")
                self.climate = self._get("/api/climate")
                self.ok, self.error = True, "" if self.token else "no desk password (Homelab Suite)"
            except Exception as e:
                self.ok, self.error = False, str(e)[:80]
            self.app.post(("desk",))


# ================================================================ tray icon + hotkeys (pure Win32, own thread)
class NOTIFYICONDATAW(ctypes.Structure):
    _fields_ = [("cbSize", W.DWORD), ("hWnd", W.HWND), ("uID", W.UINT), ("uFlags", W.UINT), ("uCallbackMessage", W.UINT),
                ("hIcon", W.HICON), ("szTip", W.WCHAR * 128), ("dwState", W.DWORD), ("dwStateMask", W.DWORD),
                ("szInfo", W.WCHAR * 256), ("uVersion", W.UINT), ("szInfoTitle", W.WCHAR * 64), ("dwInfoFlags", W.DWORD),
                ("guidItem", ctypes.c_byte * 16), ("hBalloonIcon", W.HICON)]


WNDPROC = ctypes.WINFUNCTYPE(LRESULT, W.HWND, W.UINT, W.WPARAM, W.LPARAM)


class WNDCLASSW(ctypes.Structure):
    _fields_ = [("style", W.UINT), ("lpfnWndProc", WNDPROC), ("cbClsExtra", ctypes.c_int), ("cbWndExtra", ctypes.c_int),
                ("hInstance", W.HINSTANCE), ("hIcon", W.HICON), ("hCursor", W.HANDLE), ("hbrBackground", W.HBRUSH),
                ("lpszMenuName", W.LPCWSTR), ("lpszClassName", W.LPCWSTR)]


def make_icon(path):
    """A small glowing ember (amber-to-orange disc) as a 32x32 .ico - no image libraries needed."""
    size = 32
    px = bytearray()
    for y in range(size - 1, -1, -1):                     # bottom-up rows
        for x in range(size):
            dx, dy = x - 15.5, y - 15.5
            d = math.hypot(dx, dy) / 15.0
            if d <= 1.0:
                t = min(1.0, d * 1.1)
                r, g, b = 255, int(214 - 120 * t), int(90 - 80 * t)
                a = 255 if d < 0.93 else int(255 * (1 - (d - 0.93) / 0.07))
                hl = max(0.0, 1 - math.hypot(dx + 4, dy - 5) / 7.0)  # highlight
                r, g, b = (min(255, int(c + (255 - c) * hl * 0.7)) for c in (r, g, b))
                px += bytes((b, g, r, a))
            else:
                px += b"\0\0\0\0"
    mask = b"\0" * (size * 4)
    bmp = struct.pack("<IiiHHIIiiII", 40, size, size * 2, 1, 32, 0, len(px) + len(mask), 0, 0, 0, 0) + bytes(px) + mask
    ico = struct.pack("<HHH", 0, 1, 1) + struct.pack("<BBBBHHII", size, size, 0, 0, 1, 32, len(bmp), 22) + bmp
    with open(path, "wb") as f:
        f.write(ico)


class Tray(threading.Thread):
    HOTKEYS = {1: (0x21, "bri+"), 2: (0x22, "bri-"), 3: (0x24, "cooler"), 4: (0x23, "warmer"), 5: (0x13, "off1h"), 6: (0x2D, "show")}
    MENU = [(10, "Show Ember"), (11, "Off for 1 hour"), (12, "Movie mode (2 h)"), (13, "Resume schedule"), None, (19, "Quit Ember")]

    def __init__(self, app):
        super().__init__(daemon=True)
        self.app, self.hwnd, self.tip = app, None, "Ember"
        self.hotkeys_ok = []

    def _nid(self):
        n = NOTIFYICONDATAW()
        n.cbSize, n.hWnd, n.uID = ctypes.sizeof(n), self.hwnd, 1
        n.uFlags = 0x1 | 0x2 | 0x4                       # MESSAGE | ICON | TIP
        n.uCallbackMessage, n.hIcon, n.szTip = 0x8001, self.hicon, self.tip[:127]
        return n

    def set_tip(self, text):
        self.tip = text
        if self.hwnd:
            shell32.Shell_NotifyIconW(0x1, ctypes.byref(self._nid()))   # NIM_MODIFY

    def stop(self):
        if self.hwnd:
            user32.PostMessageW(self.hwnd, 0x0010, 0, 0)               # WM_CLOSE

    def run(self):
        user32.DefWindowProcW.argtypes = [W.HWND, W.UINT, W.WPARAM, W.LPARAM]
        user32.DefWindowProcW.restype = LRESULT
        user32.CreateWindowExW.restype = W.HWND
        user32.CreateWindowExW.argtypes = [W.DWORD, W.LPCWSTR, W.LPCWSTR, W.DWORD, ctypes.c_int, ctypes.c_int, ctypes.c_int,
                                           ctypes.c_int, W.HWND, W.HMENU, W.HINSTANCE, ctypes.c_void_p]
        user32.LoadImageW.restype = W.HANDLE
        user32.CreatePopupMenu.restype = W.HMENU
        user32.TrackPopupMenu.argtypes = [W.HMENU, W.UINT, ctypes.c_int, ctypes.c_int, ctypes.c_int, W.HWND, ctypes.c_void_p]
        user32.AppendMenuW.argtypes = [W.HMENU, W.UINT, ctypes.c_size_t, W.LPCWSTR]
        taskbar_created = user32.RegisterWindowMessageW("TaskbarCreated")
        self.hicon = user32.LoadImageW(None, ICO_PATH, 1, 0, 0, 0x10 | 0x40)   # IMAGE_ICON, LOADFROMFILE|DEFAULTSIZE

        def wndproc(hwnd, msg, wp, lp):
            try:
                if msg == 0x8001:
                    if lp in (0x202, 0x203):                                  # left click / double click
                        self.app.post(("toggle",))
                    elif lp == 0x205:                                          # right click
                        self.menu(hwnd)
                    return 0
                if msg == 0x0312:                                              # WM_HOTKEY
                    self.app.post(("hotkey", self.HOTKEYS.get(wp, (0, ""))[1]))
                    return 0
                if msg == taskbar_created:                                     # Explorer restarted
                    shell32.Shell_NotifyIconW(0x0, ctypes.byref(self._nid()))
                    return 0
                if msg == 0x0010:                                              # WM_CLOSE
                    user32.DestroyWindow(hwnd)
                    return 0
                if msg == 0x0002:                                              # WM_DESTROY
                    shell32.Shell_NotifyIconW(0x2, ctypes.byref(self._nid()))
                    user32.PostQuitMessage(0)
                    return 0
            except Exception:
                log(traceback.format_exc())
            return user32.DefWindowProcW(hwnd, msg, wp, lp)

        self._proc = WNDPROC(wndproc)
        wc = WNDCLASSW()
        wc.lpfnWndProc, wc.lpszClassName = self._proc, "EmberTray"
        wc.hInstance = kernel32.GetModuleHandleW(None)
        user32.RegisterClassW(ctypes.byref(wc))
        self.hwnd = user32.CreateWindowExW(0, "EmberTray", "Ember", 0, 0, 0, 0, 0, None, None, wc.hInstance, None)
        shell32.Shell_NotifyIconW(0x0, ctypes.byref(self._nid()))              # NIM_ADD
        if self.app.cfg["hotkeys"]:
            for hid, (vk, name) in self.HOTKEYS.items():
                if user32.RegisterHotKey(self.hwnd, hid, 0x0001 | 0x0002 | 0x4000, vk):   # ALT|CTRL|NOREPEAT
                    self.hotkeys_ok.append(name)
                else:
                    log(f"hotkey {name} already taken by another app")
        msg = W.MSG()
        while user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
            user32.TranslateMessage(ctypes.byref(msg))
            user32.DispatchMessageW(ctypes.byref(msg))
        for hid in self.HOTKEYS:
            user32.UnregisterHotKey(self.hwnd, hid)

    def menu(self, hwnd):
        m = user32.CreatePopupMenu()
        for item in self.MENU:
            if item is None:
                user32.AppendMenuW(m, 0x800, 0, None)
            else:
                user32.AppendMenuW(m, 0, item[0], item[1])
        pt = W.POINT()
        user32.GetCursorPos(ctypes.byref(pt))
        user32.SetForegroundWindow(hwnd)
        cmd = user32.TrackPopupMenu(m, 0x0100 | 0x0002, pt.x, pt.y, 0, hwnd, None)   # RETURNCMD | RIGHTBUTTON
        user32.PostMessageW(hwnd, 0, 0, 0)
        user32.DestroyMenu(m)
        if cmd:
            self.app.post(("menu", cmd))


# ================================================================ UI widgets
class Slider(tk.Canvas):
    def __init__(self, parent, lo, hi, step, on_change, gradient=None, width=400):
        super().__init__(parent, width=width, height=30, bg=C["card"], highlightthickness=0, cursor="hand2")
        self.lo, self.hi, self.step, self.on_change, self.gradient = lo, hi, step, on_change, gradient
        self.value, self.dragging, self.w = lo, False, width
        self.bind("<Button-1>", self._press)
        self.bind("<B1-Motion>", self._drag)
        self.bind("<ButtonRelease-1>", self._release)
        self.bind("<MouseWheel>", lambda e: self._set(self.value + (self.step if e.delta > 0 else -self.step), True))
        self.draw()

    def _x(self, v):
        return 12 + (self.w - 24) * (v - self.lo) / (self.hi - self.lo)

    def _v(self, x):
        v = self.lo + (x - 12) / (self.w - 24) * (self.hi - self.lo)
        return max(self.lo, min(self.hi, round(v / self.step) * self.step))

    def _press(self, e):
        self.dragging = True
        self._set(self._v(e.x), True)

    def _drag(self, e):
        self._set(self._v(e.x), True)

    def _release(self, e):
        self.dragging = False

    def _set(self, v, user):
        v = max(self.lo, min(self.hi, v))
        if v != self.value:
            self.value = v
            self.draw()
            if user:
                self.on_change(v)

    def set(self, v):
        if not self.dragging:
            self._set(round(v / self.step) * self.step, False)

    def draw(self):
        self.delete("all")
        y, x0, x1, xv = 15, 12, self.w - 12, self._x(self.value)
        if self.gradient:
            seg = 48
            for i in range(seg):
                a, b = x0 + (x1 - x0) * i / seg, x0 + (x1 - x0) * (i + 1) / seg
                self.create_line(a, y, b + 1, y, fill=self.gradient(self.lo + (self.hi - self.lo) * (i + 0.5) / seg), width=6)
        else:
            self.create_line(x0, y, x1, y, fill=C["chip"], width=6, capstyle="round")
            self.create_line(x0, y, xv, y, fill=C["accent"], width=6, capstyle="round")
        self.create_oval(xv - 9, y - 9, xv + 9, y + 9, fill=C["strong"], outline=C["bg"], width=2)


def card(parent, title, right=None):
    outer = tk.Frame(parent, bg=C["card"], highlightbackground=C["border"], highlightthickness=1)
    outer.pack(fill="x", padx=14, pady=(0, 10))
    head = tk.Frame(outer, bg=C["card"])
    head.pack(fill="x", padx=14, pady=(10, 2))
    tk.Frame(head, bg=C["accent"], width=3, height=14).pack(side="left", padx=(0, 8))
    tk.Label(head, text=title.upper(), bg=C["card"], fg="#cbd5e1", font=(F, 9, "bold")).pack(side="left")
    r = tk.Label(head, text=right or "", bg=C["card"], fg=C["dim"], font=(F, 9))
    r.pack(side="right")
    body = tk.Frame(outer, bg=C["card"])
    body.pack(fill="x", padx=14, pady=(4, 12))
    return body, r


class Chip(tk.Label):
    def __init__(self, parent, text, cmd, **kw):
        super().__init__(parent, text=text, bg=C["chip"], fg=C["text"], font=(F, 9, "bold"), padx=10, pady=5, cursor="hand2", **kw)
        self.cmd, self.active = cmd, False
        self.bind("<Button-1>", lambda e: self.cmd())
        self.bind("<Enter>", lambda e: self.configure(bg=C["chip_hi"] if not self.active else self["bg"]))
        self.bind("<Leave>", lambda e: self.paint())

    def set_active(self, on, colour=None):
        self.active = on
        self.paint(colour)

    def paint(self, colour=None):
        if self.active:
            self.configure(bg=colour or C["accent"], fg=C["bg"])
        else:
            self.configure(bg=C["chip"], fg=C["text"])


# ================================================================ the app
class Ember:
    def __init__(self, start_hidden):
        self.cfg = load_cfg()
        self.q = queue.Queue()
        self.sched = Schedule(self.cfg)
        self.gamma = Gamma()
        self.bri = Brightness()
        self.override = None          # {"k":…, "b":…, "until": epoch, "label": str}
        self.cur_k, self.cur_b, self.target = 6500.0, None, (6500, 100)
        self.game_exe, self.last_gamma_write, self.last_desk_push = None, 0.0, (None, None, None)
        self.phase = "Daytime"
        self.flux_seen = False

        try:
            ctypes.windll.shcore.SetProcessDpiAwareness(2)
        except Exception:
            pass
        make_icon(ICO_PATH)
        self.root = tk.Tk()
        self.root.withdraw()
        self.root.title("Ember")
        self.root.configure(bg=C["bg"])
        self.root.resizable(False, False)
        try:
            self.root.iconbitmap(ICO_PATH)
        except Exception:
            pass
        self.root.protocol("WM_DELETE_WINDOW", self.hide)
        self.build()
        self.bri.start()
        self.tray = Tray(self)
        self.tray.start()
        self.desk = DeskLink(self)
        self.desk.start()
        threading.Thread(target=self.single_instance_server, daemon=True).start()
        self.root.after(200, self.tick)
        self.root.after(150, self.pump)
        self.root.after(3000, self.check_flux)
        if not start_hidden:
            self.root.after(100, self.show)

    # ---------- plumbing
    def post(self, item):
        self.q.put(item)

    def pump(self):
        try:
            while True:
                item = self.q.get_nowait()
                kind = item[0]
                if kind == "toggle":
                    self.hide() if self.root.state() == "normal" else self.show()
                elif kind == "show":
                    self.show()
                elif kind == "hotkey":
                    self.hotkey(item[1])
                elif kind == "menu":
                    {10: self.show, 11: lambda: self.preset("off"), 12: lambda: self.preset("movie"),
                     13: lambda: self.preset("resume"), 19: self.quit}.get(item[1], lambda: None)()
                elif kind == "desk":
                    self.render_desk()
        except queue.Empty:
            pass
        self.root.after(150, self.pump)

    def single_instance_server(self):
        s = socket.socket()
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        s.bind(("127.0.0.1", SINGLE_PORT))
        s.listen(2)
        while True:
            c, _ = s.accept()
            try:
                if c.recv(16).startswith(b"show"):
                    self.post(("show",))
            finally:
                c.close()

    # ---------- engine
    def now_min(self):
        n = dt.datetime.now()
        return n.hour * 60 + n.minute + n.second / 60

    def compute(self):
        self.sched.refresh()
        m = self.now_min()
        phase, k, b = self.sched.at(m)
        self.phase, label = phase, phase
        if self.override and time.time() > self.override["until"]:
            self.override = None
        if self.override:
            k = self.override["k"] if self.override["k"] is not None else k
            b = self.override["b"] if self.override["b"] is not None else b
            label = self.override["label"]
        path, exe = foreground_exe()
        self.game_exe = exe if (self.cfg["game_mode"] and is_game(self.cfg, path or "", exe)) else None
        if self.game_exe and not (self.override and self.override["label"].startswith("Off")):
            k, label = 6500, "Game mode"
        return k, b, label

    def tick(self):
        try:
            k, b, label = self.compute()
            self.target, self.label = (k, b), label
            # glide the colour (fast for manual changes, the schedule itself is already smooth)
            diff = k - self.cur_k
            self.cur_k = k if abs(diff) < 15 else self.cur_k + diff * 0.35
            now = time.time()
            moving = abs(diff) >= 15
            if moving or now - self.last_gamma_write > 5:          # re-assert: games/drivers can reset gamma
                self.gamma.apply(self.cur_k)
                self.last_gamma_write = now
            if self.cfg["brightness_enabled"]:
                self.cur_b = b
                self.bri.set(b)
            self.render()
            sig = (int(k // 50), int(b) if b is not None else None, label)
            if sig != self.last_desk_push:
                self.last_desk_push = sig
                self.desk.kick.set()
            self.root.after(120 if moving else 1000, self.tick)
        except Exception:
            log(traceback.format_exc())
            self.root.after(2000, self.tick)

    def state_for_desk(self):
        k, b = self.target
        return {"k": int(self.cur_k), "target_k": int(k), "bri": int(b) if b is not None else "",
                "phase": self.label, "game": self.game_exe or "", "src": "Ember"}

    def until_next_change(self):
        mins, _ = self.sched.next_change(self.now_min())
        return time.time() + (mins or 120) * 60

    def preset(self, name):
        if name == "off":
            self.override = {"k": 6500, "b": None, "until": time.time() + 3600, "label": "Off for 1 hour"}
        elif name == "movie":
            self.override = {"k": max(self.target[0], 4200), "b": None, "until": time.time() + 7200, "label": "Movie mode"}
        elif name == "dim":
            self.override = {"k": None, "b": 10, "until": self.until_next_change(), "label": "Dimmed to 10%"}
        elif name == "full":
            self.override = {"k": None, "b": 100, "until": self.until_next_change(), "label": "Full brightness"}
        elif name == "resume":
            self.override = None
        self.tick_soon()
        self.osd({"off": "⏸  Off for 1 hour", "movie": "🎬  Movie mode · 2 h", "dim": "🌙  Brightness 10%",
                  "full": "☀  Brightness 100%", "resume": "↺  Back on schedule"}[name])

    def manual(self, k=None, b=None, show=True):
        o = self.override or {"k": None, "b": None, "until": self.until_next_change(), "label": "Manual"}
        if k is not None:
            o["k"] = int(max(1900, min(6500, k)))
        if b is not None:
            o["b"] = int(max(0, min(100, b)))
        o["label"], o["until"] = "Manual until next change", self.until_next_change()
        self.override = o
        self.tick_soon()
        if show:
            self.osd(f"{'🔆' if b is not None else '🌡'}  " + (f"Brightness {o['b']}%" if b is not None else f"{o['k']} K"))

    def hotkey(self, name):
        k, b = self.target
        if name == "bri+":
            self.manual(b=(b if b is not None else 100) + 10)
        elif name == "bri-":
            self.manual(b=(b if b is not None else 100) - 10)
        elif name == "cooler":
            self.manual(k=k + 250)
        elif name == "warmer":
            self.manual(k=k - 250)
        elif name == "off1h":
            self.preset("resume" if self.override and self.override["label"].startswith("Off") else "off")
        elif name == "show":
            self.hide() if self.root.state() == "normal" else self.show()

    def tick_soon(self):
        self.root.after(10, self.render)

    # ---------- UI
    def build(self):
        r = self.root
        top = tk.Frame(r, bg=C["bg"])
        top.pack(fill="x", padx=14, pady=(14, 10))
        self.swatch = tk.Canvas(top, width=40, height=40, bg=C["bg"], highlightthickness=0)
        self.swatch.pack(side="left")
        t = tk.Frame(top, bg=C["bg"])
        t.pack(side="left", padx=10)
        tk.Label(t, text="Ember", bg=C["bg"], fg=C["strong"], font=(F, 15, "bold")).pack(anchor="w")
        self.sub = tk.Label(t, text="", bg=C["bg"], fg=C["muted"], font=(F, 9))
        self.sub.pack(anchor="w")
        self.pill = tk.Label(top, text="", bg=C["chip"], fg=C["text"], font=(F, 9, "bold"), padx=10, pady=4)
        self.pill.pack(side="right")

        self.flux_bar = tk.Frame(r, bg="#3b2a12", highlightbackground=C["amber"], highlightthickness=1)
        fl = tk.Frame(self.flux_bar, bg="#3b2a12")
        fl.pack(fill="x", padx=10, pady=8)
        tk.Label(fl, text="f.lux is also running - the two will fight over the screen colour.", bg="#3b2a12", fg=C["amber"],
                 font=(F, 9)).pack(side="left")
        Chip(fl, "Close f.lux", self.close_flux).pack(side="right")

        # --- now
        body, _ = card(r, "Right now")
        row = tk.Frame(body, bg=C["card"])
        row.pack(fill="x")
        self.big_k = tk.Label(row, text="", bg=C["card"], fg=C["strong"], font=(F, 30, "bold"))
        self.big_k.pack(side="left")
        rt = tk.Frame(row, bg=C["card"])
        rt.pack(side="left", padx=14)
        self.now_phase = tk.Label(rt, text="", bg=C["card"], fg=C["text"], font=(F, 11, "bold"))
        self.now_phase.pack(anchor="w")
        self.now_next = tk.Label(rt, text="", bg=C["card"], fg=C["muted"], font=(F, 9))
        self.now_next.pack(anchor="w")
        self.big_b = tk.Label(row, text="", bg=C["card"], fg=C["text"], font=(F, 18, "bold"))
        self.big_b.pack(side="right")
        self.timeline = tk.Canvas(body, width=430, height=52, bg=C["card"], highlightthickness=0)
        self.timeline.pack(fill="x", pady=(10, 0))
        self._tl_drawn = None

        # --- controls
        body, _ = card(r, "Adjust", "Ctrl+Alt + PgUp/PgDn · Home/End")
        h = tk.Frame(body, bg=C["card"])
        h.pack(fill="x")
        tk.Label(h, text="🌡  Colour", bg=C["card"], fg=C["muted"], font=(F, 9)).pack(side="left")
        self.k_val = tk.Label(h, text="", bg=C["card"], fg=C["text"], font=(F, 9, "bold"))
        self.k_val.pack(side="right")
        self.k_slider = Slider(body, 1900, 6500, 50, lambda v: self.manual(k=v, show=False),
                               gradient=lambda k: mix(C["card"], kelvin_hex(k), 0.85), width=430)
        self.k_slider.pack(fill="x", pady=(2, 8))
        h = tk.Frame(body, bg=C["card"])
        h.pack(fill="x")
        tk.Label(h, text="🔆  Monitor brightness", bg=C["card"], fg=C["muted"], font=(F, 9)).pack(side="left")
        self.b_val = tk.Label(h, text="", bg=C["card"], fg=C["text"], font=(F, 9, "bold"))
        self.b_val.pack(side="right")
        self.b_slider = Slider(body, 0, 100, 5, lambda v: self.manual(b=v, show=False), width=430)
        self.b_slider.pack(fill="x", pady=(2, 10))
        chips = tk.Frame(body, bg=C["card"])
        chips.pack(fill="x")
        self.chips = {}
        for key, text in (("off", "⏸ Off 1 h"), ("movie", "🎬 Movie"), ("dim", "🌙 Dim 10%"), ("full", "☀ 100%"), ("resume", "↺ Schedule")):
            c = Chip(chips, text, lambda k=key: self.preset(k))
            c.pack(side="left", padx=(0, 6))
            self.chips[key] = c

        # --- desk link
        body, self.desk_state = card(r, "Desk & room", "")
        self.desk_body = body
        dr = tk.Frame(body, bg=C["card"])
        dr.pack(fill="x")
        self.desk_sw = tk.Canvas(dr, width=26, height=26, bg=C["card"], highlightthickness=0)
        self.desk_sw.pack(side="left")
        self.desk_txt = tk.Label(dr, text="Connecting to the desk…", bg=C["card"], fg=C["text"], font=(F, 10, "bold"), justify="left")
        self.desk_txt.pack(side="left", padx=8)
        self.room_txt = tk.Label(dr, text="", bg=C["card"], fg=C["muted"], font=(F, 10), justify="right")
        self.room_txt.pack(side="right")
        dc = tk.Frame(body, bg=C["card"])
        dc.pack(fill="x", pady=(10, 0))
        tk.Label(dc, text="Desk LEDs:", bg=C["card"], fg=C["muted"], font=(F, 9)).pack(side="left", padx=(0, 8))
        self.mode_chips = {}
        for mode, text in (("screen", "🖥 Follow screen"), ("sun", "🌅 Sun sync"), ("off", "⏻ Off")):
            c = Chip(dc, text, lambda m=mode: self.desk_mode(m))
            c.pack(side="left", padx=(0, 6))
            self.mode_chips[mode] = c

        # --- schedule
        body, _ = card(r, "Schedule", self.cfg["place"])
        self.fields = {}
        grid = tk.Frame(body, bg=C["card"])
        grid.pack(fill="x")
        rows = [("☀ Daytime", "day_k", "day_bri", None), ("🌇 Evening", "evening_k", "evening_bri", None),
                ("🌙 Late night", "late_k", "late_bri", "late_time"), ("⏰ Wake up", None, None, "wake_time")]
        for i, txt in enumerate(("", "Colour K", "Bright %", "From")):
            tk.Label(grid, text=txt, bg=C["card"], fg=C["dim"], font=(F, 8)).grid(row=0, column=i, sticky="w", padx=(0, 8))
        for r_i, (label, kk, bk, tkey) in enumerate(rows, start=1):
            tk.Label(grid, text=label, bg=C["card"], fg=C["text"], font=(F, 9)).grid(row=r_i, column=0, sticky="w", pady=2)
            for c_i, key in enumerate((kk, bk, tkey), start=1):
                if key:
                    e = tk.Entry(grid, width=7, bg=C["tile"], fg=C["strong"], insertbackground=C["strong"], relief="flat",
                                 font=(F, 9), highlightthickness=1, highlightbackground=C["border"], highlightcolor=C["accent"])
                    e.insert(0, str(self.cfg[key]))
                    e.grid(row=r_i, column=c_i, sticky="w", padx=(0, 8), pady=2)
                    self.fields[key] = e
        opts = tk.Frame(body, bg=C["card"])
        opts.pack(fill="x", pady=(8, 0))
        self.v_bri = tk.BooleanVar(value=self.cfg["brightness_enabled"])
        self.v_game = tk.BooleanVar(value=self.cfg["game_mode"])
        self.v_desk = tk.BooleanVar(value=self.cfg["desk_link"])
        for text, var in (("Dim monitors too", self.v_bri), ("Game mode", self.v_game), ("Desk link", self.v_desk)):
            tk.Checkbutton(opts, text=text, variable=var, bg=C["card"], fg=C["text"], selectcolor=C["tile"], activebackground=C["card"],
                           activeforeground=C["strong"], font=(F, 9), command=self.save_opts).pack(side="left", padx=(0, 10))
        sv = tk.Frame(body, bg=C["card"])
        sv.pack(fill="x", pady=(8, 0))
        self.save_msg = tk.Label(sv, text="", bg=C["card"], fg=C["dim"], font=(F, 9))
        self.save_msg.pack(side="left")
        Chip(sv, "Save schedule", self.save_schedule).pack(side="right")

        foot = tk.Label(r, text="", bg=C["bg"], fg=C["dim"], font=(F, 8))
        foot.pack(fill="x", padx=14, pady=(0, 12))
        self.foot = foot

    def save_opts(self):
        self.cfg["brightness_enabled"] = self.v_bri.get()
        self.cfg["game_mode"] = self.v_game.get()
        self.cfg["desk_link"] = self.v_desk.get()
        save_cfg(self.cfg)
        self.desk.kick.set()

    def save_schedule(self):
        new = dict(self.cfg)
        try:
            for key, e in self.fields.items():
                v = e.get().strip()
                if key.endswith("_k"):
                    v = int(v)
                    assert 1900 <= v <= 6500, "colour must be 1900-6500 K"
                elif key.endswith("_bri"):
                    v = int(v)
                    assert 0 <= v <= 100, "brightness must be 0-100"
                else:
                    hm(v)
                new[key] = v
        except Exception as ex:
            self.save_msg.configure(text=f"Not saved: {ex}", fg=C["rose"])
            return
        self.cfg.update(new)
        save_cfg(self.cfg)
        self.sched._day = None
        self._tl_drawn = None
        self.save_msg.configure(text="Saved ✓", fg=C["green"])
        self.root.after(3000, lambda: self.save_msg.configure(text=""))

    def desk_mode(self, mode):
        self.desk.set_mode(mode)
        for m, c in self.mode_chips.items():
            c.set_active(m == mode)
        self.osd({"screen": "🖥  Desk LEDs follow the screen", "sun": "🌅  Desk LEDs on sun sync", "off": "⏻  Desk LEDs off"}[mode])

    def render(self):
        if self.root.state() != "normal":
            self.tray.set_tip(f"Ember · {int(self.cur_k)} K · {self.label}")
            return
        k, b = self.target
        col = kelvin_hex(self.cur_k)
        self.swatch.delete("all")
        self.swatch.create_oval(4, 4, 36, 36, fill=col, outline=mix(col, C["bg"], 0.5), width=3)
        self.big_k.configure(text=f"{int(round(self.cur_k / 10) * 10)} K", fg=mix(col, "#ffffff", 0.35))
        self.big_b.configure(text=f"🔆 {int(b)}%" if (b is not None and self.cfg["brightness_enabled"]) else "")
        m = self.now_min()
        mins, nxt = self.sched.next_change(m)
        self.now_phase.configure(text=self.label)
        if self.game_exe:
            self.now_next.configure(text=f"True colours while {self.game_exe} is in front")
        elif self.override:
            left = int((self.override["until"] - time.time()) / 60)
            self.now_next.configure(text=f"Back to the schedule in {left // 60} h {left % 60:02d} m" if left >= 60 else f"Back to the schedule in {left} min")
        elif mins:
            self.now_next.configure(text=f"{nxt} at {fmt_min(m + mins)}")
        self.sub.configure(text=f"{self.cfg['place']} · sunrise {fmt_min(self.sched.sunrise)} · sunset {fmt_min(self.sched.sunset)}")
        pill_col = C["purple"] if self.game_exe else (C["amber"] if self.override else C["green"])
        self.pill.configure(text="GAME" if self.game_exe else ("OVERRIDE" if self.override else "SCHEDULE"), bg=pill_col, fg=C["bg"])
        self.k_val.configure(text=f"{int(k)} K")
        self.b_val.configure(text=f"{int(b)}%" if b is not None else "-")
        self.k_slider.set(k)
        if b is not None:
            self.b_slider.set(b)
        for key, c in self.chips.items():
            active = (key == "off" and self.override and self.override["label"].startswith("Off")) or \
                     (key == "movie" and self.override and self.override["label"] == "Movie mode") or \
                     (key == "resume" and not self.override)
            c.set_active(bool(active), C["green"] if key == "resume" else None)
        self.draw_timeline(m)
        self.tray.set_tip(f"Ember · {int(self.cur_k)} K · {self.label}")
        hk = len(self.tray.hotkeys_ok)
        self.foot.configure(text=f"{APP} {VERSION} · {len(self.gamma.ok)} screens · {sum(1 for x in self.bri.mons if x['ddc'])} with real "
                                 f"brightness · {hk}/6 hotkeys · close = tray")

    def draw_timeline(self, m):
        key = (self.sched._day, self.cfg["late_time"], self.cfg["wake_time"], self.cfg["day_k"], self.cfg["evening_k"],
               self.cfg["late_k"], self.cfg["fade_min"])
        cv, w = self.timeline, 430
        x0, x1, y0, y1 = 4, w - 4, 8, 26
        if self._tl_drawn != key:
            cv.delete("all")
            n = 144
            for i in range(n):
                _, k, _ = self.sched.at(i * 10 + 5)
                a, b = x0 + (x1 - x0) * i / n, x0 + (x1 - x0) * (i + 1) / n
                cv.create_rectangle(a, y0, b + 1, y1, fill=mix(C["card"], kelvin_hex(k), 0.8), width=0)
            for hr in range(0, 25, 6):
                x = x0 + (x1 - x0) * hr / 24
                cv.create_text(x, 40, text=f"{hr:02d}", fill=C["dim"], font=(F, 8), anchor="n" if 0 < hr < 24 else ("nw" if hr == 0 else "ne"))
            for mm, sym in ((self.sched.sunrise, "☀"), (self.sched.sunset, "☾")):
                x = x0 + (x1 - x0) * mm / 1440
                cv.create_text(x, 33, text=sym, fill=C["amber"], font=(F, 8))
            cv.create_line(0, 0, 0, 0, tags="now")
            self._tl_drawn = key
        cv.delete("now")
        x = x0 + (x1 - x0) * m / 1440
        cv.create_line(x, y0 - 5, x, y1 + 3, fill=C["strong"], width=2, tags="now")
        cv.create_polygon(x - 5, y0 - 8, x + 5, y0 - 8, x, y0 - 2, fill=C["strong"], tags="now")

    def render_desk(self):
        d = self.desk
        if not self.cfg["desk_link"]:
            self.desk_state.configure(text="off", fg=C["dim"])
            self.desk_txt.configure(text="Desk link is off")
            self.room_txt.configure(text="")
            return
        self.desk_state.configure(text="● linked" if d.ok and not d.error else ("● " + (d.error or "offline")),
                                  fg=C["green"] if d.ok and not d.error else C["rose"])
        if d.lights:
            desk = d.lights.get("desk", {})
            mode = d.lights.get("mode", "?")
            names = {"screen": "following the screen", "sun": "sun sync", "temp": "room-temp colours", "manual": "manual colour", "off": "off"}
            self.desk_sw.delete("all")
            self.desk_sw.create_oval(3, 3, 23, 23, fill=desk.get("hex", "#333") if desk.get("on") else C["chip"], outline=C["border_hi"])
            self.desk_txt.configure(text=f"Desk LEDs · {names.get(mode, mode)}" + (f" · {desk.get('brightness')}%" if desk.get("on") else ""))
            for m, c in self.mode_chips.items():
                c.set_active(m == mode)
        if d.climate:
            t, hmd, w = d.climate.get("temp"), d.climate.get("hum"), d.climate.get("pc_watts")
            self.room_txt.configure(text=(f"🌡 {t}°C" if t is not None else "") + (f"   💧 {hmd}%" if hmd is not None else "")
                                    + (f"\n⚡ PC {round(w)} W" if w else ""))

    # ---------- OSD (little Homepage-style pill above the taskbar)
    def osd(self, text):
        if not self.cfg["osd"]:
            return
        try:
            if getattr(self, "_osd", None):
                self._osd.destroy()
            o = tk.Toplevel(self.root)
            o.overrideredirect(True)
            o.attributes("-topmost", True)
            o.attributes("-alpha", 0.94)
            o.configure(bg=C["border_hi"])
            tk.Label(o, text=text, bg=C["card"], fg=C["strong"], font=(F, 12, "bold"), padx=22, pady=10).pack(padx=1, pady=1)
            o.update_idletasks()
            sw, sh = user32.GetSystemMetrics(0), user32.GetSystemMetrics(1)
            o.geometry(f"+{(sw - o.winfo_width()) // 2}+{sh - o.winfo_height() - 110}")
            self._osd = o
            self.root.after(1400, lambda w=o: w.destroy() if w.winfo_exists() else None)
        except Exception:
            pass

    # ---------- window
    def show(self):
        self.root.deiconify()
        if self.cfg.get("win_pos"):
            self.root.geometry(self.cfg["win_pos"])
        self.root.update_idletasks()
        try:
            hwnd = user32.GetParent(self.root.winfo_id())
            ctypes.windll.dwmapi.DwmSetWindowAttribute(hwnd, 20, ctypes.byref(ctypes.c_int(1)), 4)   # dark title bar
        except Exception:
            pass
        self.root.lift()
        self.root.focus_force()
        self._tl_drawn = None
        self.render()
        self.render_desk()

    def hide(self):
        if self.root.state() == "normal":
            self.cfg["win_pos"] = f"+{self.root.winfo_x()}+{self.root.winfo_y()}"
            save_cfg(self.cfg)
        self.root.withdraw()

    def check_flux(self):
        try:
            out = subprocess.run(["tasklist", "/FI", "IMAGENAME eq flux.exe", "/NH"], capture_output=True, text=True,
                                 creationflags=NO_WINDOW).stdout
            running = "flux.exe" in out.lower()
            if running and not self.flux_bar.winfo_ismapped():
                self.flux_bar.pack(fill="x", padx=14, pady=(0, 10), after=self.root.pack_slaves()[0])
            elif not running and self.flux_bar.winfo_ismapped():
                self.flux_bar.pack_forget()
        except Exception:
            pass
        self.root.after(10000, self.check_flux)

    def close_flux(self):
        subprocess.run(["taskkill", "/IM", "flux.exe", "/F"], capture_output=True, creationflags=NO_WINDOW)
        self.root.after(500, self.check_flux)

    def quit(self):
        try:
            self.gamma.reset()
        finally:
            self.tray.stop()
            self.root.after(200, self.root.destroy)

    def run(self):
        try:
            self.root.mainloop()
        finally:
            self.gamma.reset()


# ================================================================ entry
def selftest():
    ok = True

    def check(name, cond, extra=""):
        nonlocal ok
        ok &= bool(cond)
        print(("PASS " if cond else "FAIL ") + name + (f"  ({extra})" if extra else ""))
    cfg = load_cfg()
    check("6500 K is white", kelvin_rgb(6500) == (1.0, 1.0, 1.0), kelvin_rgb(6500))
    r, g, b = kelvin_rgb(2700)
    check("2700 K is warm", r == 1.0 and g < 0.8 and b < 0.5, f"{r:.2f} {g:.2f} {b:.2f}")
    sr, ss = sun_times(dt.date(2026, 12, 21), 51.51, -0.13)
    check("London midwinter sunrise ~08:04", 476 < sr < 492, fmt_min(sr))
    check("London midwinter sunset ~15:53", 945 < ss < 961, fmt_min(ss))
    sr2, ss2 = sun_times(dt.date(2026, 6, 21), 51.51, -0.13)
    check("London midsummer sunset ~21:21 BST", 1272 < ss2 < 1290, fmt_min(ss2))
    s = Schedule(cfg)
    s.refresh(dt.date(2026, 12, 21))
    check("noon = daytime", s.base(12 * 60)[0] == "Daytime")
    check("20:00 = evening", s.base(20 * 60)[0] == "Evening")
    check("02:00 = late night", s.base(2 * 60)[0] == "Late night")
    check("07:30 dark winter morning = evening colours", s.base(7 * 60 + 30)[0] == "Evening")
    mid = s.at(ss + cfg["fade_min"] / 2)[1]
    check("sunset fade is gradual", cfg["evening_k"] < mid < cfg["day_k"], int(mid))
    check("next change found", s.next_change(12 * 60)[1] == "Evening")
    make_icon(ICO_PATH)
    check("tray icon written", os.path.getsize(ICO_PATH) > 4000)
    g = Gamma()
    check("gamma ramp accepted on every screen (6500 K)", g.apply(6500), g.ok)
    br = Brightness()
    br.names = monitor_names()
    br.enumerate()
    check("monitors found", len(br.mons) >= 1, ", ".join(f"{m['name']}: ddc={m['ddc']} {m.get('value')}" for m in br.mons))
    check("desk password readable from Homelab Suite", bool(suite_desk_password()))
    path, exe = foreground_exe()
    check("foreground process readable", bool(exe), exe)
    check("GTA counts as a game", is_game(cfg, r"C:\Program Files\Rockstar Games\GTA V\GTA5.exe", "GTA5.exe"))
    check("Steam itself is not a game", not is_game(cfg, r"C:\Program Files (x86)\Steam\steam.exe", "steam.exe"))
    check("Chrome is not a game", not is_game(cfg, r"C:\Program Files\Google\Chrome\Application\chrome.exe", "chrome.exe"))
    print("ALL PASS" if ok else "SOME CHECKS FAILED")
    return ok


def main():
    if "--selftest" in sys.argv:
        sys.exit(0 if selftest() else 1)
    try:                                   # already running? just show that one
        with socket.create_connection(("127.0.0.1", SINGLE_PORT), timeout=1) as s:
            s.sendall(b"show")
        return
    except OSError:
        pass
    app = None
    try:
        app = Ember(start_hidden="--tray" in sys.argv)
        log(f"started {VERSION}")
        app.run()
    except Exception:
        log(traceback.format_exc())
        try:
            Gamma().reset()
        except Exception:
            pass
        raise
    finally:
        log("stopped")


if __name__ == "__main__":
    main()
