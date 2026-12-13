"""
The Forge (Roblox) Macro - v2
  * Settings window: pick the rock(s) you're mining; the ores they drop become the sell list
  * F1: shows a confirmation popup -> click Start (or press F1 again) to begin; F1 while running pauses
  * F8: emergency stop (pauses and releases all keys)
  * Auto mine, timed auto sell (only ores from the selected rocks), ore pickup detection + logging
"""
import ctypes
import csv
import datetime as dt
import difflib
import json
import queue
import re
import sys
import threading
import time
import tkinter as tk
import urllib.request
from collections import Counter, deque
from pathlib import Path
from tkinter import messagebox, scrolledtext, simpledialog, ttk

import cv2
import mss
import numpy as np
import pydirectinput as pdi
from pynput import keyboard, mouse

try:
    import pytesseract  # optional fallback OCR engine
except ImportError:
    pytesseract = None

VERSION = "2.3.3"
DEFAULT_REPO = "MeriuEquinox/forge-macro"

# ================================================================ setup
if sys.platform == "win32":
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(2)  # mouse coords == screenshot pixels
    except Exception:
        try:
            ctypes.windll.user32.SetProcessDPIAware()
        except Exception:
            pass

pdi.PAUSE = 0
pdi.FAILSAFE = False

BASE = Path(sys.executable).parent if getattr(sys, "frozen", False) else Path(__file__).parent
CONFIG_PATH = BASE / "config.json"
ROCKS_PATH = BASE / "rocks.json"
LOG_DIR = BASE / "logs"
for d in (LOG_DIR, BASE / "templates" / "sell_ores", BASE / "templates" / "ores",
          BASE / "paths", BASE / "images" / "rocks"):
    d.mkdir(parents=True, exist_ok=True)

LOG_Q = queue.Queue()   # log lines -> GUI
UI_Q = queue.Queue()    # hotkey events -> GUI thread


def log(msg):
    line = f"[{dt.datetime.now():%H:%M:%S}] {msg}"
    print(line, flush=True)
    LOG_Q.put(line)
    with open(LOG_DIR / "session.log", "a", encoding="utf-8") as f:
        f.write(line + "\n")


def load_config():
    with open(CONFIG_PATH, encoding="utf-8") as f:
        return json.load(f)


def save_config(cfg):
    with open(CONFIG_PATH, "w", encoding="utf-8") as f:
        json.dump(cfg, f, indent=2)


def p(rel):
    return BASE / rel


# ================================================================ rock / ore data
class RockDB:
    def __init__(self):
        data = json.loads(ROCKS_PATH.read_text(encoding="utf-8"))
        self.areas = data["areas"]                       # {area: {rock: [ores]}}
        self.drops = {r: o for rocks in self.areas.values() for r, o in rocks.items()}

    def ores_for(self, rocks):
        out = []
        for r in rocks:
            for o in self.drops.get(r, []):
                if o not in out:
                    out.append(o)
        return out

    def all_ores(self):
        return self.ores_for(self.drops.keys())


def sell_list(cfg, db):
    """Ores the auto-sell will sell: drops of selected rocks minus ores the user chose to keep."""
    keep = set(cfg.get("keep_ores", []))
    return [o for o in db.ores_for(cfg.get("rocks_selected", [])) if o not in keep]


class OreMatcher:
    """Maps a line of OCR text to a known ore name (exact substring first, then fuzzy)."""

    def __init__(self, names):
        self.lower = {n.lower(): n for n in names}
        self.by_len = sorted(self.lower, key=len, reverse=True)

    def match(self, line):
        low = line.lower()
        for name in self.by_len:  # longest first: "Sand Stone" beats "Stone"
            if name in low:
                return self.lower[name]
        words = re.findall(r"[a-z]+", low)
        cands = [" ".join(words[i:i + n]) for n in (1, 2, 3) for i in range(len(words) - n + 1)]
        best = None
        for c in cands:
            m = difflib.get_close_matches(c, self.lower.keys(), n=1, cutoff=0.82)
            if m and (best is None or len(m[0]) > len(best)):
                best = m[0]
        return self.lower[best] if best else None


# ================================================================ screen helpers
def grab(region=None):
    with mss.mss() as sct:
        mon = sct.monitors[1] if region is None else {
            "left": region[0], "top": region[1], "width": region[2], "height": region[3]}
        img = np.array(sct.grab(mon))
    return cv2.cvtColor(img, cv2.COLOR_BGRA2BGR)


def screen_origin(region):
    if region:
        return region[0], region[1]
    with mss.mss() as sct:
        return sct.monitors[1]["left"], sct.monitors[1]["top"]


_tpl_cache = {}


def load_template(path):
    path = Path(path)
    if path not in _tpl_cache:
        img = cv2.imread(str(path), cv2.IMREAD_COLOR)
        if img is None:
            raise FileNotFoundError(f"Template not found: {path.relative_to(BASE) if BASE in path.parents else path}")
        _tpl_cache[path] = img
    return _tpl_cache[path]


def find_all(img, tpl, threshold):
    if img.shape[0] < tpl.shape[0] or img.shape[1] < tpl.shape[1]:
        return []
    res = cv2.matchTemplate(img, tpl, cv2.TM_CCOEFF_NORMED)
    ys, xs = np.where(res >= threshold)
    pts = sorted(zip(xs, ys), key=lambda pt: -res[pt[1], pt[0]])
    h, w = tpl.shape[:2]
    kept = []
    for x, y in pts:
        if all(abs(x - kx) > w // 2 or abs(y - ky) > h // 2 for kx, ky in kept):
            kept.append((int(x), int(y)))
    return kept


def find_on_screen(template_path, threshold=0.8, region=None, img=None):
    tpl = load_template(p(template_path))
    img = grab(region) if img is None else img
    if img.shape[0] < tpl.shape[0] or img.shape[1] < tpl.shape[1]:
        return None
    res = cv2.matchTemplate(img, tpl, cv2.TM_CCOEFF_NORMED)
    _, score, _, loc = cv2.minMaxLoc(res)
    if score < threshold:
        return None
    ox, oy = screen_origin(region)
    h, w = tpl.shape[:2]
    return ox + loc[0] + w // 2, oy + loc[1] + h // 2


def preprocess_text(img, dark_text=False):
    """Binarized, 2x-upscaled image (used by Tesseract and saved for debugging)."""
    gray = cv2.cvtColor(img, cv2.COLOR_BGR2GRAY)
    gray = cv2.resize(gray, None, fx=2, fy=2, interpolation=cv2.INTER_CUBIC)
    if dark_text:
        gray = 255 - gray
    _, th = cv2.threshold(gray, 0, 255, cv2.THRESH_BINARY + cv2.THRESH_OTSU)
    return 255 - th


# ---- Windows built-in OCR (Windows.Media.Ocr via pywinrt) ------------------------------
_win_ocr = {"engine": None, "error": None}


def _win_ocr_engine():
    if _win_ocr["engine"] is None and _win_ocr["error"] is None:
        try:
            from winrt.windows.media.ocr import OcrEngine
            eng = OcrEngine.try_create_from_user_profile_languages()
            if eng is None:
                raise RuntimeError("no OCR language installed (add English in Windows Settings > Language)")
            _win_ocr["engine"] = eng
        except Exception as e:
            _win_ocr["error"] = str(e)
    return _win_ocr["engine"]


def win_ocr_available():
    return sys.platform == "win32" and _win_ocr_engine() is not None


def _win_ocr_raw(img, scale):
    """[(line_text, (x1, y1, x2, y2), [(word, box), ...])] with coords in *img* pixels."""
    import asyncio
    from winrt.windows.graphics.imaging import BitmapPixelFormat, SoftwareBitmap
    from winrt.windows.storage.streams import DataWriter
    eng = _win_ocr_engine()
    if eng is None:
        return []
    big = cv2.resize(img, None, fx=scale, fy=scale, interpolation=cv2.INTER_CUBIC) if scale != 1 else img
    from winrt.windows.media.ocr import OcrEngine
    limit = getattr(OcrEngine, "max_image_dimension", None) or 2600  # static property
    if max(big.shape[:2]) > limit:  # Windows OCR rejects oversized images
        f = limit / max(big.shape[:2])
        big = cv2.resize(big, None, fx=f, fy=f, interpolation=cv2.INTER_AREA)
        scale *= f
    rgba = cv2.cvtColor(big, cv2.COLOR_BGR2RGBA)
    h, w = rgba.shape[:2]
    writer = DataWriter()
    writer.write_bytes(rgba.tobytes())
    bmp = SoftwareBitmap.create_copy_from_buffer(writer.detach_buffer(), BitmapPixelFormat.RGBA8, w, h)

    async def run():
        return await eng.recognize_async(bmp)
    result = asyncio.run(run())
    out = []
    for line in result.lines:
        words = []
        for word in line.words:
            r = word.bounding_rect
            words.append((word.text, (r.x / scale, r.y / scale, (r.x + r.width) / scale, (r.y + r.height) / scale)))
        if words:
            box = (min(b[0] for _, b in words), min(b[1] for _, b in words),
                   max(b[2] for _, b in words), max(b[3] for _, b in words))
            out.append((line.text, box, words))
    return out


# ---- Tesseract fallback -----------------------------------------------------------------
def _tess_raw(img, dark_text, psm):
    if pytesseract is None:
        return []
    pre = preprocess_text(img, dark_text)
    d = pytesseract.image_to_data(pre, config=f"--psm {psm}", output_type=pytesseract.Output.DICT)
    lines = {}
    for i, word in enumerate(d["text"]):
        if not word.strip():
            continue
        key = (d["block_num"][i], d["par_num"][i], d["line_num"][i])
        x, y, w, h = d["left"][i], d["top"][i], d["width"][i], d["height"][i]
        lines.setdefault(key, []).append((word, (x / 2, y / 2, (x + w) / 2, (y + h) / 2)))
    out = []
    for words in lines.values():
        box = (min(b[0] for _, b in words), min(b[1] for _, b in words),
               max(b[2] for _, b in words), max(b[3] for _, b in words))
        out.append((" ".join(w for w, _ in words), box, words))
    return out


OCR_ENGINE = {"name": "windows"}  # set from config at startup


def ocr_status():
    """(ok, message) describing the active OCR engine."""
    if OCR_ENGINE["name"] == "tesseract":
        return (pytesseract is not None, "Tesseract" if pytesseract else "Tesseract selected but pytesseract isn't installed")
    if sys.platform != "win32":
        return False, "Windows OCR only works on Windows"
    if win_ocr_available():
        return True, "Windows OCR"
    return False, f"Windows OCR unavailable: {_win_ocr['error']}"


def ocr_full(img, scale=1.0, dark_text=False, psm=11):
    """[(line_text, box, words)] in *img* pixel coords (box = x1, y1, x2, y2)."""
    if OCR_ENGINE["name"] == "tesseract":
        return _tess_raw(img, dark_text, psm)
    return _win_ocr_raw(img, scale)


def ocr_lines(img, dark_text=False, psm=11, scale=2.0):
    """OCR -> list of (text, (cx, cy)) line centers in *img* pixel coords."""
    return [(t, (int((b[0] + b[2]) / 2), int((b[1] + b[3]) / 2))) for t, b, _ in ocr_full(img, scale, dark_text, psm)]


def norm_name(s):
    return re.sub(r"[^a-z0-9]", "", s.lower())


def same_name(text, name, cutoff=0.86):
    a, b = norm_name(text), norm_name(name)
    if not a or not b:
        return False
    if a == b or (b in a and len(a) - len(b) <= 3):  # stray OCR characters around the name
        return True
    return difflib.SequenceMatcher(None, a, b).ratio() >= cutoff


def roblox_rect():
    """[x, y, w, h] of Roblox's game area on screen (falls back to the primary monitor)."""
    if sys.platform == "win32":
        u = ctypes.windll.user32
        hwnd = u.FindWindowW(None, "Roblox")
        if hwnd:
            from ctypes import wintypes
            rc, pt = wintypes.RECT(), wintypes.POINT(0, 0)
            u.GetClientRect(hwnd, ctypes.byref(rc))
            u.ClientToScreen(hwnd, ctypes.byref(pt))
            if rc.right > 100 and rc.bottom > 100:
                return [pt.x, pt.y, rc.right, rc.bottom]
    with mss.mss() as sct:
        m = sct.monitors[1]
        return [m["left"], m["top"], m["width"], m["height"]]


def frac_region(frac):
    """Region given as fractions [fx, fy, fw, fh] of the Roblox window -> screen pixels."""
    x, y, w, h = roblox_rect()
    return [int(x + frac[0] * w), int(y + frac[1] * h), max(10, int(frac[2] * w)), max(10, int(frac[3] * h))]


class Screen:
    """One OCR snapshot of a screen region; every box is in screen coordinates."""

    def __init__(self, region=None, scale=1.0):
        self.region = region or roblox_rect()
        self.img = grab(self.region)
        ox, oy = self.region[0], self.region[1]
        sh = lambda b: (b[0] + ox, b[1] + oy, b[2] + ox, b[3] + oy)
        self.lines = [(t, sh(b), [(w, sh(wb)) for w, wb in ws]) for t, b, ws in ocr_full(self.img, scale)]

    def words(self):
        return [w for _, _, ws in self.lines for w in ws]

    def has(self, phrase):
        p_ = phrase.lower()
        return any(p_ in t.lower() for t, _, _ in self.lines)

    def find_words(self, text, case=True):
        """Words equal to *text* -> list of boxes (case-sensitive by default)."""
        f = (lambda w: w == text) if case else (lambda w: w.lower() == text.lower())
        return [b for w, b in self.words() if f(w.strip(".,:;!|"))]

    def find_line(self, phrase):
        return [(t, b) for t, b, _ in self.lines if phrase.lower() in t.lower()]

    def dump(self):
        return [t for t, _, _ in self.lines]


SELL_SIGNS = ("Sell Items", "ell Items", "Select matching", "Hover over", "Picked items", "SELECTED")
STASH_SIGNS = ("Personal Stash", "CRAFT", "Equipments", "Mastery", "Sells For", "Forge Power")


def sell_open(sc):
    return any(sc.has(s) for s in SELL_SIGNS)


def stash_open(sc):
    return not sell_open(sc) and any(sc.has(s) for s in STASH_SIGNS)


def center(b):
    return (int((b[0] + b[2]) / 2), int((b[1] + b[3]) / 2))


def roblox_focused():
    if sys.platform != "win32":
        return True
    hwnd = ctypes.windll.user32.GetForegroundWindow()
    buf = ctypes.create_unicode_buffer(256)
    ctypes.windll.user32.GetWindowTextW(hwnd, buf, 256)
    return "roblox" in buf.value.lower()


def focus_roblox():
    if sys.platform != "win32":
        return False
    u = ctypes.windll.user32
    hwnd = u.FindWindowW(None, "Roblox")
    if not hwnd:
        return False
    u.ShowWindow(hwnd, 9)  # SW_RESTORE
    u.SetForegroundWindow(hwnd)
    return True


def roblox_click(x, y):
    """Roblox often ignores a click unless the cursor 'arrives' first."""
    pdi.moveTo(int(x), int(y))
    time.sleep(0.05)
    pdi.moveRel(2, 0)
    time.sleep(0.05)
    pdi.moveRel(-2, 0)
    pdi.click()


# ================================================================ ore pickup detection
class OreDetector:
    """
    Watches the popup region. Each frame -> Counter {ore: visible_count}. A pickup is new when
    the count rises above the highest count seen within the dedupe window (rides out OCR flicker
    and popups that linger on screen).
    """

    def __init__(self, cfg, names, on_ore):
        d = cfg["detection"]
        self.cfg, self.region, self.method = cfg, d["region"], d["method"]
        self.interval, self.window = d["interval_seconds"], d["dedupe_window_seconds"]
        self.matcher = OreMatcher(names)
        OCR_ENGINE["name"] = d.get("ocr_engine", "windows")
        self.on_ore = on_ore
        self.on_full = None
        self.history = deque()
        self.stop_evt = threading.Event()
        self.templates = {}
        if self.method == "template":
            for f in sorted((BASE / "templates" / "ores").glob("*.png")):
                self.templates[f.stem.replace("_", " ")] = load_template(f)
            if not self.templates:
                log("WARNING: detection uses templates but templates/ores/ is empty.")
        else:
            ok, msg = ocr_status()
            if not ok:
                log(f"WARNING: {msg} - OCR ore detection disabled.")

    def read_frame(self, img):
        found = Counter()
        self.last_lines = []
        if self.method == "template":
            thr = self.cfg["detection"]["template_threshold"]
            for ore, tpl in self.templates.items():
                n = len(find_all(img, tpl, thr))
                if n:
                    found[ore] += n
        else:
            for line, _ in ocr_lines(img, self.cfg["detection"].get("dark_text", False), psm=6):
                line = line.strip()
                self.last_lines.append(line)
                if "available slots" in line.lower() or "filled all" in line.lower():
                    if self.on_full:
                        self.on_full()
                    continue
                if len(line) < 3:
                    continue
                ore = self.matcher.match(line)
                if ore:
                    q = re.search(r"[x×+]\s*(\d{1,3})", line, re.I)
                    found[ore] += int(q.group(1)) if q else 1
        return found

    def diff(self, now_t, frame):
        while self.history and now_t - self.history[0][0] > self.window:
            self.history.popleft()
        new = Counter()
        for ore, n in frame.items():
            recent_max = max((c[ore] for _, c in self.history), default=0)
            if n > recent_max:
                new[ore] = n - recent_max
        self.history.append((now_t, frame))
        return new

    def current_region(self):
        return self.region or frac_region(self.cfg["detection"]["popup_region_frac"])

    def run(self):
        while not self.stop_evt.is_set():
            t = time.monotonic()
            try:
                for ore, n in self.diff(t, self.read_frame(grab(self.current_region()))).items():
                    self.on_ore(ore, n)
            except Exception as e:
                log(f"Detector error: {e}")
            self.stop_evt.wait(max(0.0, self.interval - (time.monotonic() - t)))

    def start(self):
        threading.Thread(target=self.run, daemon=True).start()

    def stop(self):
        self.stop_evt.set()


def parse_hp(word):
    """'12,600' / '12.6OO' / '12600' -> 12600; anything mostly non-numeric -> None."""
    w = word.strip(".,:;|")
    if not w:
        return None
    fixed = w.translate(str.maketrans({"O": "0", "o": "0", "I": "1", "l": "1", "|": "1", "S": "5"}))
    digits = re.sub(r"[^0-9]", "", fixed)
    if len(digits) < 2 or len(digits) < 0.6 * len(re.sub(r"[,\.\s']", "", w)):
        return None
    return int(digits)


class RockWatcher:
    """
    Reads the rock name + HP label above rocks ("Hana Pebble  12,600 HP") near the screen
    center, so the macro knows what it's mining and whether the rock is still taking damage.
    """

    def __init__(self, cfg, db, stats):
        self.cfg, self.stats = cfg, stats
        self.matcher = OreMatcher(list(db.drops))
        self.stop_evt = threading.Event()

    def scan(self):
        frac = self.cfg["mining"]["rock_label_region_frac"]
        region = frac_region(frac)
        sc = Screen(region, scale=2.0)
        cx, cy = region[0] + region[2] / 2, region[1] + region[3] / 2
        words = sc.words()
        best = None
        for w, b in words:
            if w.strip(".,:").upper() != "HP" and not re.fullmatch(r"[\dOoIl,\.]{2,}HP", w.strip(".,:"), re.I):
                continue
            glued = parse_hp(w.strip(".,:")[:-2]) if len(w.strip(".,:")) > 2 else None
            h = b[3] - b[1]
            row = sorted([(ww, bb) for ww, bb in words
                          if abs((bb[1] + bb[3]) / 2 - (b[1] + b[3]) / 2) < 0.7 * h and bb[2] <= b[0] + 2
                          and b[0] - bb[2] < 40 * h], key=lambda t: t[1][0])
            hp, name_words = None, []
            for ww, bb in row:
                v = parse_hp(ww)
                if v is not None:
                    hp = v
                elif hp is None:  # name words come before the number
                    name_words.append(ww)
            hp = glued if glued is not None else hp
            name = " ".join(name_words).strip()
            if not name:
                continue
            rock = self.matcher.match(name) or name
            d = (b[0] - cx) ** 2 + (b[1] - cy) ** 2
            if best is None or d < best[0]:
                best = (d, rock, hp)
        return (best[1], best[2]) if best else (None, None)

    def run(self):
        while not self.stop_evt.is_set():
            t = time.monotonic()
            try:
                rock, hp = self.scan()
                self.stats.see_rock(rock, hp)
            except Exception as e:
                log(f"Rock label error: {e}")
            self.stop_evt.wait(max(0.0, self.cfg["mining"]["rock_scan_seconds"] - (time.monotonic() - t)))

    def start(self):
        threading.Thread(target=self.run, daemon=True).start()

    def stop(self):
        self.stop_evt.set()


# ================================================================ stats / alerts
class Stats:
    def __init__(self):
        self.cfg = None
        self.counts = Counter()
        self.sold = Counter()
        self.start = time.monotonic()
        self.last_ore_time = time.monotonic()
        self.lock = threading.Lock()
        self.rock, self.rock_hp = None, None
        self.rock_seen = time.monotonic()
        self.hp_changed = time.monotonic()
        self.stash_full_at = 0.0
        self.csv_path = LOG_DIR / "ores.csv"
        if not self.csv_path.exists():
            with open(self.csv_path, "w", newline="") as f:
                csv.writer(f).writerow(["timestamp", "ore", "amount"])

    def add(self, ore, n):
        with self.lock:
            self.counts[ore] += n
            self.last_ore_time = time.monotonic()
        with open(self.csv_path, "a", newline="") as f:
            csv.writer(f).writerow([dt.datetime.now().isoformat(timespec="seconds"), ore, n])
        rare = self.cfg and ore in self.cfg["detection"]["rare_ores"]
        log(f"{'*** RARE *** ' if rare else ''}+{n} {ore}  (session: {self.counts[ore]})")
        if rare:
            self.alert(ore, n)

    def see_rock(self, rock, hp):
        now = time.monotonic()
        if rock is None:
            return
        if rock != self.rock or hp is None or self.rock_hp is None or hp < self.rock_hp:
            self.hp_changed = now  # new rock, or HP went down = we're hitting it
        if rock != self.rock:
            log(f"Mining: {rock}" + (f" ({hp:,} HP)" if hp else ""))
        self.rock, self.rock_hp, self.rock_seen = rock, hp, now

    def stash_full(self):
        if time.monotonic() - self.stash_full_at > 10:
            log("Stash is full.")
        self.stash_full_at = time.monotonic()

    def alert(self, ore, n):
        if sys.platform == "win32":
            try:
                import winsound
                winsound.Beep(1200, 250)
            except Exception:
                pass
        url = self.cfg["detection"].get("discord_webhook_url")
        if url:
            def send():
                try:
                    body = json.dumps({"content": f"Rare ore: **{ore}** x{n}" if n else f"Forge Macro: {ore}"}).encode()
                    req = urllib.request.Request(url, data=body, headers={
                        "Content-Type": "application/json", "User-Agent": "ForgeMacro"})
                    urllib.request.urlopen(req, timeout=8)
                except Exception as e:
                    log(f"Webhook failed: {e}")
            threading.Thread(target=send, daemon=True).start()

    def summary(self):
        mins = (time.monotonic() - self.start) / 60
        total = sum(self.counts.values())
        rate = total / mins * 60 if mins > 0 else 0
        top = ", ".join(f"{o} {n}" for o, n in self.counts.most_common(5)) or "none yet"
        return f"{total} ores ({rate:.0f}/hr) | {top}"


# ================================================================ key mapping for recordings
SPECIAL = {
    keyboard.Key.space: "space", keyboard.Key.shift: "shift", keyboard.Key.shift_l: "shift",
    keyboard.Key.shift_r: "shiftright", keyboard.Key.ctrl_l: "ctrl", keyboard.Key.ctrl: "ctrl",
    keyboard.Key.alt_l: "alt", keyboard.Key.tab: "tab", keyboard.Key.up: "up",
    keyboard.Key.down: "down", keyboard.Key.left: "left", keyboard.Key.right: "right",
    keyboard.Key.enter: "enter", keyboard.Key.esc: "esc",
}


def key_name(k):
    if isinstance(k, keyboard.KeyCode) and k.char:
        return k.char.lower()
    if k in SPECIAL:
        return SPECIAL[k]
    return getattr(k, "name", None)


# ================================================================ the macro
class Macro:
    def __init__(self, cfg, db, stats):
        self.cfg, self.db, self.stats = cfg, db, stats
        stats.cfg = cfg
        self.sell_ores = sell_list(cfg, db)
        self.matcher = OreMatcher(db.all_ores() + cfg.get("extra_ores", []))
        self.running = threading.Event()
        self.dead = threading.Event()
        self.detector = OreDetector(cfg, db.all_ores() + cfg.get("extra_ores", []), stats.add)
        self.detector.on_full = stats.stash_full
        self.rocks = RockWatcher(cfg, db, stats)
        self.dry_run = False
        self.held_keys = set()
        self.mouse_down = False
        self.next_sell = None

    # --- interruptible wait; pauses while Roblox isn't focused
    def wait(self, secs):
        end = time.monotonic() + secs
        while time.monotonic() < end:
            if self.dead.is_set() or not self.running.is_set():
                return False
            if self.cfg["general"]["pause_when_unfocused"] and not roblox_focused():
                self.release_all()
                t0 = time.monotonic()
                while not roblox_focused():
                    if self.dead.is_set() or not self.running.is_set():
                        return False
                    time.sleep(0.2)
                paused = time.monotonic() - t0
                end += paused + 0.3
                if self.next_sell:
                    self.next_sell += paused  # don't burn the sell timer while tabbed out
            time.sleep(0.02)
        return True

    def release_all(self):
        if self.mouse_down:
            pdi.mouseUp()
            self.mouse_down = False
        for k in list(self.held_keys):
            pdi.keyUp(k)
        self.held_keys.clear()

    # --- generic steps (used for walking to/from the seller and repositioning)
    def run_steps(self, steps):
        for s in steps:
            if not self.running.is_set():
                return False
            kind = s["do"]
            if kind == "wait":
                ok = self.wait(s["s"])
            elif kind == "key":
                pdi.press(s["key"])
                ok = self.wait(s.get("after", 0.2))
            elif kind == "hold":
                pdi.keyDown(s["key"]); self.held_keys.add(s["key"])
                ok = self.wait(s["s"])
                pdi.keyUp(s["key"]); self.held_keys.discard(s["key"])
            elif kind == "path":
                ok = self.play_path(p(s["file"]))
            elif kind == "click_template":
                ok = self.click_template(s)
            elif kind == "click_xy":
                roblox_click(*s["xy"])
                ok = self.wait(s.get("after", 0.3))
            else:
                log(f"Unknown step type: {kind}")
                ok = True
            if not ok:
                return False
        return True

    def click_template(self, s):
        end = time.monotonic() + s.get("timeout", 5)
        while time.monotonic() < end:
            try:
                pos = find_on_screen(s["file"], s.get("threshold", 0.8))
            except FileNotFoundError as e:
                log(str(e))
                return s.get("optional", False)
            if pos:
                roblox_click(*pos)
                return self.wait(s.get("after", 0.5))
            if not self.wait(0.25):
                return False
        if s.get("optional"):
            return True
        log(f"Couldn't find {s['file']} on screen.")
        return False

    def play_path(self, path):
        if not path.exists():
            log(f"Path recording missing: {path.name} (record it in the Setup tab)")
            return False
        events = json.loads(path.read_text())
        t0 = time.monotonic()
        for ev in events:
            delay = ev["t"] - (time.monotonic() - t0)
            if delay > 0 and not self.wait(delay):
                self.release_all()
                return False
            if ev["type"] == "down":
                pdi.keyDown(ev["key"]); self.held_keys.add(ev["key"])
            else:
                pdi.keyUp(ev["key"]); self.held_keys.discard(ev["key"])
        self.release_all()
        return True

    # --- selling through the inventory: T -> SELL -> Ores tab -> search each ore -> Sell
    def ui_wait_for(self, pred, timeout=4.0):
        """Poll OCR of the Roblox window until pred(screen) is true. Returns the Screen or None."""
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            sc = Screen()
            if pred(sc):
                return sc
            if not self.wait(0.3):
                return None
        return None

    def type_text(self, text):
        pdi.keyDown("ctrl"); pdi.press("a"); pdi.keyUp("ctrl")
        pdi.press("backspace")
        pdi.typewrite(text.lower(), interval=self.cfg["sell"].get("type_interval", 0.03))

    def close_menus(self):
        key = self.cfg["sell"]["inventory_key"]
        for _ in range(4):
            sc = Screen()
            if sell_open(sc):
                rx, ry, rw, rh = sc.region
                xs = [b for b in sc.find_words("X", case=False) if b[1] < ry + rh * 0.25 and b[0] > rx + rw * 0.5]
                if xs:
                    roblox_click(*center(max(xs, key=lambda b: b[0])))
                else:
                    pdi.press(key)
            elif stash_open(sc):
                pdi.press(key)
            else:
                return True
            if not self.wait(0.6):
                return False
        return False

    def sell(self):
        s = self.cfg["sell"]
        wanted = list(self.sell_ores)
        log(f"Selling ({len(wanted)} ore types eligible){' [DRY RUN]' if self.dry_run else ''}...")
        self.release_all()
        if not self.wait(0.3):
            return 0

        # 1) open the inventory
        sc = Screen()
        if not (stash_open(sc) or sell_open(sc)):
            pdi.press(s["inventory_key"])
            sc = self.ui_wait_for(lambda x: stash_open(x) or sell_open(x))
            if not sc:
                log(f"Inventory didn't open (pressed '{s['inventory_key']}'). Skipping this sell.")
                return 0

        # 2) SELL button -> Sell Items window
        if not sell_open(sc):
            btn = sorted(sc.find_words("SELL"), key=lambda b: b[1])
            craft = sorted(sc.find_words("CRAFT"), key=lambda b: b[1])
            if btn:
                target = center(btn[0])
            elif craft:  # SELL sits just left of CRAFT
                b = craft[0]
                target = (int(center(b)[0] - 2.0 * (b[2] - b[0])), center(b)[1])
            else:
                log("Couldn't find the SELL button in the inventory. Visible text: " + " | ".join(sc.dump()[:12]))
                self.close_menus()
                return 0
            roblox_click(*target)
            sc = self.ui_wait_for(sell_open)
            if not sc:
                log("Sell window didn't open.")
                self.close_menus()
                return 0

        # 3) Ores tab
        ores_tab = [b for w, b in sc.words() if w.upper().startswith("ORES") and w.isupper()]
        if ores_tab:
            roblox_click(*center(min(ores_tab, key=lambda b: b[1])))
            if not self.wait(s["step_delay"]):
                return 0
        else:
            log("Couldn't find the ORES tab - continuing on the current tab.")
        sc = Screen()
        search = sc.find_words("Search")
        if not search:
            log("Couldn't find the Search box in the sell window.")
            self.close_menus()
            return 0
        search = min(search, key=lambda b: b[1])
        sx, sy = center(search)
        search_x = sx + int((search[3] - search[1]) * 3)  # click inside the box, right of the placeholder

        # 4) search each ore and click its exact tile
        picked = []
        for ore in wanted:
            if not self.running.is_set():
                return 0
            roblox_click(search_x, sy)
            self.type_text(ore)
            if not self.wait(s["step_delay"]):
                return 0
            sc = Screen()
            hover = sc.find_line("Hover over")
            bottom = hover[0][1][1] if hover else sc.region[1] + sc.region[3] * 0.85
            tiles = [(t, b) for t, b, _ in sc.lines
                     if search[3] < b[1] < bottom and same_name(t, ore)
                     and not any(same_name(t, o) and len(norm_name(o)) > len(norm_name(ore))
                                 for o in self.matcher.lower.values())]
            if not tiles:
                continue  # none of this ore in the stash
            t, b = min(tiles, key=lambda tb: (tb[1][1], tb[1][0]))
            h = b[3] - b[1]
            roblox_click(center(b)[0], int(b[3] + 2.0 * h))  # tile icon sits just under its name
            picked.append(ore)
            if not self.wait(s["click_delay"]):
                return 0

        roblox_click(search_x, sy)
        self.type_text("")
        self.wait(s["step_delay"])
        sc = Screen()
        sel = re.search(r"S?ELECTED\s*(\d+)", " ".join(sc.dump()), re.I)
        log(f"Picked {len(picked)}: {', '.join(picked) or 'nothing'}"
            + (f" (game shows SELECTED {sel.group(1)})" if sel else ""))

        # 5) Sell (+ confirm if the game asks)
        if picked and not self.dry_run:
            sell_btn = [b for w, b in sc.words() if w == "Sell"]
            if sell_btn:
                roblox_click(*center(max(sell_btn, key=lambda b: b[1])))
                self.wait(0.8)
                conf = Screen()
                for word in ("Confirm", "Yes", "CONFIRM", "YES"):
                    hits = conf.find_words(word)
                    if hits:
                        roblox_click(*center(hits[0]))
                        self.wait(0.6)
                        break
                log("Sold.")
                for o in picked:
                    self.stats.sold[o] += 1
            else:
                log("Couldn't find the Sell button.")
        self.close_menus()
        return len(picked)

    def equip(self):
        k = self.cfg["mining"].get("equip_key")
        if k:
            pdi.press(k)
            self.wait(0.3)

    # --- main loop
    def reposition(self, why):
        log(f"{why} - repositioning.")
        self.release_all()
        self.run_steps(self.cfg["mining"]["reposition_steps"])
        now = time.monotonic()
        self.stats.last_ore_time = self.stats.rock_seen = self.stats.hp_changed = now

    def loop(self):
        m, s = self.cfg["mining"], self.cfg["sell"]
        self.next_sell = time.monotonic() + s["every_minutes"] * 60
        last_sell_end, empty_full_sells = 0.0, 0
        last_summary = time.monotonic()
        now = time.monotonic()
        self.stats.last_ore_time = self.stats.rock_seen = self.stats.hp_changed = now
        selected = set(self.cfg.get("rocks_selected", []))
        warned_rock, label_warned = None, False
        loop_start = time.monotonic()
        self.stats.rock, self.stats.rock_hp = None, None  # label checks start once a label is read
        self.equip()
        while self.running.is_set() and not self.dead.is_set():
            pdi.mouseDown(); self.mouse_down = True
            ok = self.wait(m["hold_seconds"])
            pdi.mouseUp(); self.mouse_down = False
            if not ok or not self.wait(m["release_seconds"]):
                break
            now = time.monotonic()

            # --- selling: on the timer, or right away when the stash fills up
            full = (s.get("when_stash_full", True) and self.stats.stash_full_at > last_sell_end
                    and now - last_sell_end > 45)
            if s["enabled"] and self.sell_ores and (now >= self.next_sell or full):
                if full:
                    log("Stash full - selling now.")
                n = self.sell()
                self.equip()
                last_sell_end = time.monotonic()
                self.next_sell = last_sell_end + s["every_minutes"] * 60
                self.stats.last_ore_time = self.stats.rock_seen = self.stats.hp_changed = last_sell_end
                empty_full_sells = empty_full_sells + 1 if (full and n == 0) else 0
                if empty_full_sells >= 2:
                    log("Stash is full and nothing in it is on your sell list - stopping the macro.")
                    self.stats.alert("Stash full (nothing sellable)", 0)
                    break
                continue

            # --- is there still a rock, and is it taking damage?
            if self.stats.rock and self.stats.rock != warned_rock and selected and self.stats.rock not in selected:
                log(f"Note: you're mining {self.stats.rock}, which isn't in your selected rocks - "
                    "its ores won't be sold unless you tick it.")
                warned_rock = self.stats.rock
            if m.get("rock_label_check", True) and self.stats.rock is None and not label_warned \
                    and now - loop_start > 40:
                log("Haven't been able to read a rock name/HP label yet - using the no-ore timer instead.")
                label_warned = True
            if m.get("rock_label_check", True) and self.stats.rock is not None:
                if now - self.stats.rock_seen > m["no_rock_seconds"]:
                    self.reposition("No rock in front of you")
                    continue
                if now - self.stats.hp_changed > m["hp_stall_seconds"]:
                    self.reposition(f"{self.stats.rock or 'Rock'} HP isn't dropping")
                    continue
            if now - self.stats.last_ore_time > m["no_ore_timeout_seconds"]:
                self.reposition("No ore for a while")

            if now - last_summary > 60:
                log("STATS " + self.stats.summary())
                last_summary = now
        self.release_all()

    def start(self, body_fn=None):
        self.running.set()
        self.detector.start()
        self.rocks.start()

        def body():
            try:
                (body_fn or self.loop)()
            except Exception as e:
                log(f"Macro crashed: {e}")
            finally:
                self.release_all()
                self.detector.stop()
                self.rocks.stop()
                self.running.clear()
                UI_Q.put("stopped")
        threading.Thread(target=body, daemon=True).start()

    def stop(self):
        self.running.clear()
        self.dead.set()


# ================================================================ setup tools (run in threads)
def wait_for_key(target):
    def on_press(k):
        if key_name(k) == target:
            return False
    with keyboard.Listener(on_press=on_press) as l:
        l.join()


def pick_rect(cfg, label):
    hk = cfg["hotkeys"]["mark"]
    m = mouse.Controller()
    log(f"[{label}] Hover the TOP-LEFT corner and press {hk.upper()}")
    wait_for_key(hk)
    x1, y1 = m.position
    log(f"  top-left = {x1},{y1}. Now hover the BOTTOM-RIGHT corner and press {hk.upper()}")
    wait_for_key(hk)
    x2, y2 = m.position
    return [int(min(x1, x2)), int(min(y1, y2)), int(abs(x2 - x1)), int(abs(y2 - y1))]


def tool_region(key_path, label, preview):
    cfg = load_config()
    r = pick_rect(cfg, label)
    if r[2] < 10 or r[3] < 10:
        log("Region too small - try again.")
        return
    cfg[key_path[0]][key_path[1]] = r
    save_config(cfg)
    cv2.imwrite(str(LOG_DIR / preview), grab(r))
    log(f"Saved {label} {r}. Preview: logs/{preview}")
    UI_Q.put("reload")


def tool_snip(rel_name):
    cfg = load_config()
    r = pick_rect(cfg, f"image '{rel_name}'")
    out = BASE / "templates" / f"{rel_name}.png"
    out.parent.mkdir(parents=True, exist_ok=True)
    cv2.imwrite(str(out), grab(r))
    _tpl_cache.pop(out, None)
    log(f"Saved templates/{rel_name}.png")


def tool_record(name):
    cfg = load_config()
    hk = cfg["hotkeys"]
    stop_key = hk["record_stop"]
    ignore = set(hk.values())
    log(f"Recording '{name}' starts in 3s - switch to Roblox. Press {stop_key.upper()} to stop.")
    time.sleep(3)
    log("RECORDING...")
    events, down = [], set()
    t0 = time.monotonic()

    def on_press(k):
        n = key_name(k)
        if n == stop_key:
            return False
        if n and n not in ignore and n not in down:
            down.add(n)
            events.append({"t": round(time.monotonic() - t0, 3), "type": "down", "key": n})

    def on_release(k):
        n = key_name(k)
        if n in down:
            down.discard(n)
            events.append({"t": round(time.monotonic() - t0, 3), "type": "up", "key": n})

    with keyboard.Listener(on_press=on_press, on_release=on_release) as l:
        l.join()
    t_end = round(time.monotonic() - t0, 3)
    events += [{"t": t_end, "type": "up", "key": k} for k in down]
    (BASE / "paths" / f"{name}.json").write_text(json.dumps(events, indent=1))
    log(f"Saved paths/{name}.json ({len(events)} key events, {t_end:.1f}s)")


# ================================================================ updater (GitHub releases)
# Release layout (made by .github/workflows/release.yml when a tag like v2.1.0 is pushed):
#   ForgeMacro.exe            - built exe
#   ForgeMacro-source.zip     - forge_macro.py, rocks.json, config.json (defaults), docs
# User files (config.json, paths/, templates/, images/, logs/) are never overwritten;
# new config keys from the release are merged in.
import io
import os
import subprocess
import zipfile

UPDATE_FILES = ("forge_macro.py", "rocks.json", "requirements.txt", "README.md", "build_exe.bat")


def parse_version(v):
    return tuple(int(x) for x in re.findall(r"\d+", v)[:3]) or (0,)


def http_get(url, binary=False, timeout=20):
    req = urllib.request.Request(url, headers={"User-Agent": f"ForgeMacro/{VERSION}",
                                               "Accept": "application/vnd.github+json"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        data = r.read()
    return data if binary else json.loads(data)


def check_for_update(repo):
    """Returns dict(tag, version, notes, assets, newer) for the latest release."""
    rel = http_get(f"https://api.github.com/repos/{repo}/releases/latest")
    tag = rel["tag_name"]
    return {"tag": tag, "notes": rel.get("body") or "", "url": rel.get("html_url"),
            "assets": {a["name"]: a["browser_download_url"] for a in rel.get("assets", [])},
            "newer": parse_version(tag) > parse_version(VERSION)}


def merge_defaults(user, defaults):
    """Add keys that exist in defaults but not in user (recursively). Never changes user values."""
    for k, v in defaults.items():
        if k not in user:
            user[k] = v
        elif isinstance(v, dict) and isinstance(user[k], dict):
            merge_defaults(user[k], v)
    return user


def swap_exe_and_restart(new):
    """Replace the running exe with *new* once it's unlocked, then start it (runs a hidden .bat)."""
    exe = Path(sys.executable)
    bat = exe.with_name("_update.bat")
    bat.write_text(
        "@echo off\r\n"
        "set tries=0\r\n"
        ":retry\r\n"
        "ping -n 2 127.0.0.1 >nul\r\n"
        f"move /Y \"{new}\" \"{exe}\" >nul 2>&1 && goto ok\r\n"
        "set /a tries+=1\r\n"
        "if %tries% lss 60 goto retry\r\n"
        "goto end\r\n"
        ":ok\r\n"
        f"start \"\" \"{exe}\"\r\n"
        ":end\r\n"
        "(goto) 2>nul & del \"%~f0\"\r\n")
    subprocess.Popen(["cmd", "/c", str(bat)], creationflags=0x08000000, cwd=str(exe.parent))


def pending_exe_update():
    """A ForgeMacro.new.exe left by an interrupted update, or None."""
    if not getattr(sys, "frozen", False):
        return None
    new = Path(sys.executable).with_name(Path(sys.executable).stem + ".new.exe")
    return new if new.exists() and new.stat().st_size > 10_000_000 else None


def apply_update(info):
    """Downloads and installs the release. Returns a callable that restarts the app."""
    assets = info["assets"]
    if "ForgeMacro-source.zip" not in assets:
        raise RuntimeError("Release has no ForgeMacro-source.zip asset.")
    z = zipfile.ZipFile(io.BytesIO(http_get(assets["ForgeMacro-source.zip"], binary=True)))
    names = {Path(n).name: n for n in z.namelist() if not n.endswith("/")}

    # data + new default settings apply to both exe and script installs
    (BASE / "rocks.json").write_bytes(z.read(names["rocks.json"]))
    if "config.json" in names:
        merged = merge_defaults(load_config(), json.loads(z.read(names["config.json"])))
        save_config(merged)

    if getattr(sys, "frozen", False):
        if "ForgeMacro.exe" not in assets:
            raise RuntimeError("Release has no ForgeMacro.exe asset.")
        exe = Path(sys.executable)
        new = exe.with_name(exe.stem + ".new.exe")
        new.write_bytes(http_get(assets["ForgeMacro.exe"], binary=True, timeout=120))
        return lambda: swap_exe_and_restart(new)

    for fname in UPDATE_FILES:
        if fname in names and fname != "rocks.json":
            (BASE / fname).write_bytes(z.read(names[fname]))
    return lambda: subprocess.Popen([sys.executable, str(BASE / "forge_macro.py")], cwd=str(BASE))


# ================================================================ GUI
class App:
    def __init__(self):
        self.cfg = load_config()
        if not self.cfg.get("migrated_230"):  # 2.3.0: pickaxe is hotbar 2, popup region auto-detected
            if self.cfg["mining"].get("equip_key") == "1":
                self.cfg["mining"]["equip_key"] = "2"
            self.cfg["detection"]["region"] = None
            self.cfg["migrated_230"] = True
            save_config(self.cfg)
        OCR_ENGINE["name"] = self.cfg["detection"].get("ocr_engine", "windows")
        self.db = RockDB()
        self.stats = Stats()
        self.macro = None
        self.confirm_win = None
        self.test_detector = None

        self.root = tk.Tk()
        self.root.title(f"The Forge Macro v{VERSION}")
        self.update_info = None
        self.root.geometry("880x640")
        self.root.protocol("WM_DELETE_WINDOW", self.quit)

        nb = ttk.Notebook(self.root)
        nb.pack(fill="both", expand=True, padx=6, pady=6)
        self.tab_rocks = ttk.Frame(nb)
        self.tab_settings = ttk.Frame(nb)
        self.tab_setup = ttk.Frame(nb)
        self.tab_log = ttk.Frame(nb)
        nb.add(self.tab_rocks, text="Rocks & Selling")
        nb.add(self.tab_settings, text="Settings")
        nb.add(self.tab_setup, text="Setup")
        nb.add(self.tab_log, text="Log")
        self.tab_update = ttk.Frame(nb)
        nb.add(self.tab_update, text="Updates")

        self.build_rocks_tab()
        self.build_settings_tab()
        self.build_setup_tab()
        self.build_log_tab()
        self.build_update_tab()
        pending = pending_exe_update()
        if pending and messagebox.askyesno(
                "Finish update", "A downloaded update wasn't installed last time.\nInstall it now and restart?"):
            self.root.after(200, lambda: (self.quit(), swap_exe_and_restart(pending)))
        elif self.cfg.setdefault("update", {}).get("check_on_startup", True):
            self.check_updates(silent=True)

        self.status = tk.StringVar()
        ttk.Label(self.root, textvariable=self.status, anchor="w", relief="sunken").pack(fill="x", side="bottom")

        hk = self.cfg["hotkeys"]
        self.hotkeys = keyboard.Listener(on_press=self.on_hotkey)
        self.hotkeys.start()
        log(f"Ready. Pick your rocks, then press {hk['start'].upper()} (in Roblox or here) to start. "
            f"{hk['stop'].upper()} = emergency stop.")
        self.root.after(100, self.poll)

    # ------------------------------------------------ Rocks tab
    def build_rocks_tab(self):
        self.sell_summary = tk.StringVar()
        ttk.Label(self.tab_rocks, textvariable=self.sell_summary,
                  font=("Segoe UI", 10, "bold")).pack(side="bottom", anchor="w", padx=6, pady=4)
        left = ttk.LabelFrame(self.tab_rocks, text="Rocks you're mining")
        left.pack(side="left", fill="both", expand=True, padx=4, pady=4)
        right = ttk.LabelFrame(self.tab_rocks, text="Ores auto-sell will sell (untick to keep)")
        right.pack(side="left", fill="both", expand=True, padx=4, pady=4)

        rocks_inner = self.scrollable(left)
        self.rock_vars, self.rock_imgs = {}, []
        sel = set(self.cfg.get("rocks_selected", []))
        for area, rocks in self.db.areas.items():
            box = ttk.LabelFrame(rocks_inner, text=area)
            box.pack(fill="x", padx=4, pady=3)
            for rock, ores in rocks.items():
                v = tk.BooleanVar(value=rock in sel)
                self.rock_vars[rock] = v
                img = self.rock_icon(rock)
                ttk.Checkbutton(box, text=f"{rock}  ({len(ores)} ores)", variable=v, image=img,
                                compound="left" if img else "none",
                                command=self.refresh_ore_list).pack(anchor="w")

        self.ores_inner = self.scrollable(right)
        self.ore_vars = {}
        self.refresh_ore_list()

    def rock_icon(self, rock):
        f = BASE / "images" / "rocks" / f"{rock}.png"
        if not f.exists():
            return None
        try:
            img = tk.PhotoImage(file=str(f))
            k = max(1, img.width() // 28)
            img = img.subsample(k, k)
            self.rock_imgs.append(img)
            return img
        except tk.TclError:
            return None

    def scrollable(self, parent):
        canvas = tk.Canvas(parent, highlightthickness=0)
        sb = ttk.Scrollbar(parent, orient="vertical", command=canvas.yview)
        inner = ttk.Frame(canvas)
        inner.bind("<Configure>", lambda e: canvas.configure(scrollregion=canvas.bbox("all")))
        canvas.create_window((0, 0), window=inner, anchor="nw")
        canvas.configure(yscrollcommand=sb.set)
        canvas.pack(side="left", fill="both", expand=True)
        sb.pack(side="right", fill="y")
        canvas.bind("<Enter>", lambda e: canvas.bind_all(
            "<MouseWheel>", lambda ev: canvas.yview_scroll(-ev.delta // 120, "units")))
        canvas.bind("<Leave>", lambda e: canvas.unbind_all("<MouseWheel>"))
        return inner

    def selected_rocks(self):
        return [r for r, v in self.rock_vars.items() if v.get()]

    def refresh_ore_list(self):
        keep = set(self.cfg.get("keep_ores", []))
        for o, v in self.ore_vars.items():  # remember ticks across refreshes
            (keep.discard if v.get() else keep.add)(o)
        self.cfg["keep_ores"] = sorted(keep)
        for w in self.ores_inner.winfo_children():
            w.destroy()
        self.ore_vars = {}
        rocks = self.selected_rocks()
        ores = self.db.ores_for(rocks)
        if not ores:
            ttk.Label(self.ores_inner, text="Tick at least one rock on the left.").pack(anchor="w")
        for o in ores:
            v = tk.BooleanVar(value=o not in keep)
            self.ore_vars[o] = v
            src = [r for r in rocks if o in self.db.drops[r]]
            ttk.Checkbutton(self.ores_inner, text=f"{o}   — {', '.join(src)}", variable=v,
                            command=self.update_sell_summary).pack(anchor="w")
        self.cfg["rocks_selected"] = rocks
        self.update_sell_summary()
        save_config(self.cfg)

    def update_sell_summary(self):
        keep = set(self.cfg.get("keep_ores", []))
        for o, v in self.ore_vars.items():
            (keep.discard if v.get() else keep.add)(o)
        self.cfg["keep_ores"] = sorted(keep)
        save_config(self.cfg)
        n = len(sell_list(self.cfg, self.db))
        self.sell_summary.set(f"{len(self.selected_rocks())} rock(s) selected  •  {n} ore type(s) will be sold")

    # ------------------------------------------------ Settings tab
    FIELDS = [
        ("Auto-sell enabled", ("sell", "enabled"), bool),
        ("Sell every (minutes)", ("sell", "every_minutes"), float),
        ("Also sell when the stash is full", ("sell", "when_stash_full"), bool),
        ("Inventory key", ("sell", "inventory_key"), str),
        ("Pickaxe hotbar key", ("mining", "equip_key"), str),
        ("Swing hold (s)", ("mining", "hold_seconds"), float),
        ("Swing release (s)", ("mining", "release_seconds"), float),
        ("Use rock name/HP label to find rocks", ("mining", "rock_label_check"), bool),
        ("Reposition when no rock seen for (s)", ("mining", "no_rock_seconds"), float),
        ("Reposition when rock HP stops dropping for (s)", ("mining", "hp_stall_seconds"), float),
        ("Reposition after no ore for (s)", ("mining", "no_ore_timeout_seconds"), float),
        ("Pause when Roblox unfocused", ("general", "pause_when_unfocused"), bool),
        ("OCR engine (windows / tesseract)", ("detection", "ocr_engine"), str),
        ("Discord webhook URL (optional)", ("detection", "discord_webhook_url"), str),
        ("Rare ores (comma separated)", ("detection", "rare_ores"), list),
    ]

    def build_settings_tab(self):
        f = ttk.Frame(self.tab_settings)
        f.pack(fill="both", expand=True, padx=10, pady=10)
        self.setting_vars = {}
        for i, (label, (a, b), typ) in enumerate(self.FIELDS):
            ttk.Label(f, text=label).grid(row=i, column=0, sticky="w", pady=3)
            val = self.cfg[a][b]
            if typ is bool:
                v = tk.BooleanVar(value=val)
                ttk.Checkbutton(f, variable=v).grid(row=i, column=1, sticky="w")
            else:
                v = tk.StringVar(value=", ".join(val) if typ is list else str(val))
                ttk.Entry(f, textvariable=v, width=60).grid(row=i, column=1, sticky="w")
            self.setting_vars[(a, b)] = (v, typ)
        ttk.Button(f, text="Save settings", command=self.save_settings).grid(
            row=len(self.FIELDS), column=1, sticky="w", pady=10)

    def save_settings(self):
        try:
            for (a, b), (v, typ) in self.setting_vars.items():
                raw = v.get()
                if typ is list:
                    self.cfg[a][b] = [x.strip() for x in raw.split(",") if x.strip()]
                elif typ is bool:
                    self.cfg[a][b] = bool(raw)
                else:
                    self.cfg[a][b] = typ(raw)
        except ValueError as e:
            messagebox.showerror("Invalid value", str(e))
            return False
        save_config(self.cfg)
        OCR_ENGINE["name"] = self.cfg["detection"].get("ocr_engine", "windows")
        log("Settings saved.")
        return True

    # ------------------------------------------------ Setup tab
    def build_setup_tab(self):
        f = ttk.Frame(self.tab_setup)
        f.pack(fill="both", expand=True, padx=10, pady=10)
        ttk.Label(f, text="Nothing here is required: the macro finds the inventory, Sell window, ore tiles and "
                          "rock labels by reading the screen. Use these to check it works before a long run.",
                  wraplength=760, justify="left").grid(row=0, column=0, columnspan=2, sticky="w", pady=(0, 10))
        mk = self.cfg["hotkeys"]["mark"].upper()
        rows = [
            ("Test sell (dry run)", self.test_sell,
             "Switches to Roblox, opens the inventory, picks your sell-list ores, then closes WITHOUT selling."),
            ("Test rock + pickup detection (toggle)", self.toggle_test,
             "Mine by hand; the Log shows the rock you're on, its HP, and each ore you pick up."),
            ("Read screen text (debug)", self.debug_screen,
             "Logs everything OCR can read in the Roblox window and saves logs/debug_screen.png."),
            ("Set ore pickup popup region (optional)",
             lambda: tool_region(("detection", "region"), "ore popup region", "region_preview.png"),
             f"Default is the bottom-left feed. Hover corners + {mk} to override."),
            ("Reset popup region to default", self.reset_popup_region, "Back to the bottom-left feed."),
        ]
        for i, (label, fn, hint) in enumerate(rows, start=1):
            ttk.Button(f, text=label, width=38,
                       command=lambda fn=fn: threading.Thread(target=fn, daemon=True).start()
                       ).grid(row=i, column=0, sticky="w", pady=4)
            ttk.Label(f, text=hint, foreground="#555").grid(row=i, column=1, sticky="w", padx=8)

    def reset_popup_region(self):
        cfg = load_config()
        cfg["detection"]["region"] = None
        save_config(cfg)
        UI_Q.put("reload")
        log("Ore popup region reset to the default bottom-left feed.")

    def test_sell(self):
        if self.running():
            log("Stop the macro first (F8).")
            return
        cfg = load_config()
        if not sell_list(cfg, self.db):
            log("Your sell list is empty - tick rocks on the Rocks & Selling tab first.")
            return
        m = Macro(cfg, self.db, self.stats)
        m.dry_run = True
        if not focus_roblox():
            log("Click into Roblox within 3 seconds...")
            time.sleep(3)
        time.sleep(0.5)
        m.running.set()
        try:
            m.sell()
        finally:
            m.release_all()
            m.running.clear()
        log("Dry run finished.")

    def debug_screen(self):
        if not focus_roblox():
            log("Click into Roblox within 3 seconds...")
            time.sleep(3)
        time.sleep(0.5)
        ok, msg = ocr_status()
        if not ok:
            log(msg)
            return
        sc = Screen()
        cv2.imwrite(str(LOG_DIR / "debug_screen.png"), sc.img)
        log(f"Roblox window {sc.region}; OCR read {len(sc.lines)} lines:")
        for t, b, _ in sc.lines:
            log(f"   {t!r} @ {center(b)}")

    def toggle_test(self):
        if self.test_detector:
            for d in self.test_detector:
                d.stop()
            self.test_detector = None
            log("Detection test stopped.")
            return
        cfg = load_config()
        self.stats.cfg = cfg
        det = OreDetector(cfg, self.db.all_ores() + cfg.get("extra_ores", []), self.stats.add)
        det.on_full = self.stats.stash_full
        rocks = RockWatcher(cfg, self.db, self.stats)
        region = det.current_region()
        cv2.imwrite(str(LOG_DIR / "debug_popup_region.png"), grab(region))
        cv2.imwrite(str(LOG_DIR / "debug_rock_region.png"), grab(frac_region(cfg["mining"]["rock_label_region_frac"])))
        log(f"Detection test running ({ocr_status()[1]}). logs/debug_*_region.png show what it watches. "
            "Click again to stop.")
        self.stats.rock = None
        det.start()
        rocks.start()
        self.test_detector = (det, rocks)

    # ------------------------------------------------ Log tab
    def build_log_tab(self):
        self.log_box = scrolledtext.ScrolledText(self.tab_log, state="disabled", font=("Consolas", 9))
        self.log_box.pack(fill="both", expand=True)

    # ------------------------------------------------ Updates tab
    def build_update_tab(self):
        f = ttk.Frame(self.tab_update, padding=14)
        f.pack(fill="both", expand=True)
        u = self.cfg.setdefault("update", {})
        ttk.Label(f, text=f"Installed version: v{VERSION}", font=("Segoe UI", 11, "bold")).grid(
            row=0, column=0, columnspan=3, sticky="w")
        ttk.Label(f, text="GitHub repo (owner/name):").grid(row=1, column=0, sticky="w", pady=6)
        self.repo_var = tk.StringVar(value=u.get("repo", DEFAULT_REPO))
        ttk.Entry(f, textvariable=self.repo_var, width=40).grid(row=1, column=1, sticky="w")
        self.auto_check_var = tk.BooleanVar(value=u.get("check_on_startup", True))
        ttk.Checkbutton(f, text="Check for updates on startup", variable=self.auto_check_var,
                        command=self.save_update_settings).grid(row=2, column=0, columnspan=2, sticky="w")
        btns = ttk.Frame(f)
        btns.grid(row=3, column=0, columnspan=3, sticky="w", pady=10)
        ttk.Button(btns, text="Check for updates", command=lambda: self.check_updates(False)).pack(side="left")
        self.update_btn = ttk.Button(btns, text="Update now", command=self.do_update, state="disabled")
        self.update_btn.pack(side="left", padx=8)
        self.update_status = tk.StringVar(value="Not checked yet.")
        ttk.Label(f, textvariable=self.update_status).grid(row=4, column=0, columnspan=3, sticky="w")
        self.notes_box = scrolledtext.ScrolledText(f, height=14, width=90, state="disabled")
        self.notes_box.grid(row=5, column=0, columnspan=3, sticky="nsew", pady=6)
        f.rowconfigure(5, weight=1)
        f.columnconfigure(2, weight=1)

    def save_update_settings(self):
        self.cfg["update"] = {"repo": self.repo_var.get().strip() or DEFAULT_REPO,
                              "check_on_startup": self.auto_check_var.get()}
        save_config(self.cfg)

    def check_updates(self, silent):
        self.save_update_settings()
        repo = self.cfg["update"]["repo"]
        self.update_status.set(f"Checking {repo}...")

        def work():
            try:
                UI_Q.put(("update_result", check_for_update(repo), silent))
            except Exception as e:
                UI_Q.put(("update_error", str(e), silent))
        threading.Thread(target=work, daemon=True).start()

    def show_update_result(self, info, silent):
        self.update_info = info
        self.notes_box.configure(state="normal")
        self.notes_box.delete("1.0", "end")
        self.notes_box.insert("end", f"{info['tag']} release notes:\n\n{info['notes'] or '(none)'}")
        self.notes_box.configure(state="disabled")
        if info["newer"]:
            self.update_status.set(f"Update available: {info['tag']} (you have v{VERSION})")
            self.update_btn.state(["!disabled"])
            log(f"Update available: {info['tag']} - see the Updates tab.")
            if silent and messagebox.askyesno(
                    "Update available", f"{info['tag']} is available (you have v{VERSION}).\nUpdate now?"):
                self.do_update()
        else:
            self.update_status.set(f"You're up to date (latest is {info['tag']}).")
            self.update_btn.state(["disabled"])

    def do_update(self):
        if not self.update_info or not self.update_info["newer"]:
            return
        if self.running():
            messagebox.showinfo("Update", "Stop the macro (F8) before updating.")
            return
        self.update_status.set(f"Downloading {self.update_info['tag']}...")
        self.update_btn.state(["disabled"])
        info = self.update_info

        def work():
            try:
                UI_Q.put(("update_ready", apply_update(info)))
            except Exception as e:
                UI_Q.put(("update_error", f"Update failed: {e}", False))
        threading.Thread(target=work, daemon=True).start()

    # ------------------------------------------------ hotkeys / state
    def on_hotkey(self, k):
        n = key_name(k)
        hk = self.cfg["hotkeys"]
        if n == hk["start"]:
            UI_Q.put("f_start")
        elif n == hk["stop"]:
            UI_Q.put("f_stop")

    def running(self):
        return self.macro is not None and self.macro.running.is_set()

    def handle_start_key(self):
        if self.confirm_win is not None:
            self.do_start()
        elif self.running():
            self.pause()
        else:
            self.show_confirm()

    def pause(self):
        if self.macro:
            self.macro.stop()
            log("Paused. " + self.stats.summary())

    def check_setup(self, cfg):
        """Returns (errors, warnings) for the confirmation popup."""
        errs, warns = [], []
        if not cfg.get("rocks_selected"):
            errs.append("No rocks selected (Rocks & Selling tab).")
        ok, msg = ocr_status()
        if not ok:
            warns.append(msg + " - selling, rock labels and pickup counting need it.")
        if cfg["sell"]["enabled"] and not sell_list(cfg, self.db):
            warns.append("Every ore is unticked - auto-sell will have nothing to sell.")
        return errs, warns

    def show_confirm(self):
        if not self.save_settings():
            return
        self.refresh_ore_list()
        cfg = self.cfg
        errs, warns = self.check_setup(cfg)
        ores = sell_list(cfg, self.db)
        hk = cfg["hotkeys"]["start"].upper()

        w = tk.Toplevel(self.root)
        self.confirm_win = w
        w.title("Start macro?")
        w.attributes("-topmost", True)
        w.resizable(False, False)
        w.protocol("WM_DELETE_WINDOW", self.cancel_confirm)
        w.bind("<Escape>", lambda e: self.cancel_confirm())
        body = ttk.Frame(w, padding=14)
        body.pack(fill="both")

        def section(title, text, color=None):
            ttk.Label(body, text=title, font=("Segoe UI", 10, "bold")).pack(anchor="w", pady=(8, 0))
            lbl = tk.Label(body, text=text, justify="left", wraplength=460, anchor="w")
            if color:
                lbl.configure(fg=color)
            lbl.pack(anchor="w")

        section("Mining", ", ".join(cfg["rocks_selected"]) or "(none)")
        when = f"every {cfg['sell']['every_minutes']:g} min" + (" + when the stash is full"
                                                                 if cfg["sell"].get("when_stash_full", True) else "")
        sell_txt = (f"Through the inventory ('{cfg['sell']['inventory_key'].upper()}'), {when} — "
                    f"{len(ores)} ore type(s):\n" + ", ".join(ores)
                    if cfg["sell"]["enabled"] else "Auto-sell OFF")
        section("Auto-sell", sell_txt)
        if cfg.get("keep_ores"):
            kept = [o for o in cfg["keep_ores"] if o in self.db.ores_for(cfg["rocks_selected"])]
            if kept:
                section("Keeping (never sold)", ", ".join(kept))
        m = cfg["mining"]
        section("Mining settings",
                f"Swing {m['hold_seconds']:g}s / release {m['release_seconds']:g}s • pickaxe key "
                f"'{m['equip_key']}' • reposition when no rock for {m['no_rock_seconds']:g}s / HP stalls "
                f"{m['hp_stall_seconds']:g}s / no ore {m['no_ore_timeout_seconds']:g}s\n"
                f"Rare-ore alerts: {', '.join(cfg['detection']['rare_ores']) or 'none'}")
        if warns:
            section("Warnings", "\n".join("• " + x for x in warns), "#b36b00")
        if errs:
            section("Can't start", "\n".join("• " + x for x in errs), "#c00000")

        btns = ttk.Frame(body)
        btns.pack(fill="x", pady=(14, 0))
        start = ttk.Button(btns, text=f"Start  ({hk})", command=self.do_start)
        start.pack(side="right")
        ttk.Button(btns, text="Cancel  (Esc)", command=self.cancel_confirm).pack(side="right", padx=6)
        if errs:
            start.state(["disabled"])
        self.confirm_errors = bool(errs)
        w.update_idletasks()
        x = self.root.winfo_screenwidth() // 2 - w.winfo_width() // 2
        y = self.root.winfo_screenheight() // 3 - w.winfo_height() // 2
        w.geometry(f"+{x}+{y}")
        w.lift()
        w.focus_force()

    def cancel_confirm(self):
        if self.confirm_win:
            self.confirm_win.destroy()
        self.confirm_win = None

    def do_start(self):
        if self.confirm_win is None or self.confirm_errors:
            return
        self.cancel_confirm()
        if self.macro:
            self.macro.stop()
        if self.test_detector:
            self.toggle_test()
        self.macro = Macro(load_config(), self.db, self.stats)
        focused = self.cfg["general"].get("focus_roblox_on_start", True) and focus_roblox()
        log("Started." + ("" if focused else " Click into Roblox - the macro waits until it's focused."))
        self.root.after(400, self.macro.start)

    def poll(self):
        while not UI_Q.empty():
            ev = UI_Q.get()
            if isinstance(ev, tuple):
                kind = ev[0]
                if kind == "update_result":
                    self.show_update_result(ev[1], ev[2])
                elif kind == "update_error":
                    self.update_status.set(ev[1] if not ev[1].startswith("HTTP Error 404")
                                           else "No releases found in that repo yet.")
                    if not ev[2]:
                        log(f"Update check: {ev[1]}")
                elif kind == "update_ready":
                    log("Update installed - restarting...")
                    restart = ev[1]
                    self.quit()
                    restart()
                continue
            if ev == "f_start":
                self.handle_start_key()
            elif ev == "f_stop":
                self.cancel_confirm()
                self.pause()
            elif ev == "reload":
                fresh = load_config()
                self.cfg["detection"]["region"] = fresh["detection"]["region"]
            elif ev == "ask_sell_ore":
                ore = simpledialog.askstring("Ore image", "Exact ore name (as in the rock lists):",
                                             parent=self.root)
                if ore:
                    threading.Thread(target=tool_snip, args=(f"sell_ores/{ore.strip()}",), daemon=True).start()
            elif ev == "stopped":
                pass
        lines = []
        while not LOG_Q.empty():
            lines.append(LOG_Q.get())
        if lines:
            self.log_box.configure(state="normal")
            self.log_box.insert("end", "\n".join(lines) + "\n")
            self.log_box.see("end")
            self.log_box.configure(state="disabled")
        state = "RUNNING" if self.running() else "STOPPED"
        extra = ""
        if self.running() and self.macro.next_sell and self.cfg["sell"]["enabled"]:
            secs = max(0, int(self.macro.next_sell - time.monotonic()))
            extra = f" | next sell {secs // 60}:{secs % 60:02d}"
        if (self.running() or self.test_detector) and self.stats.rock:
            extra += f" | {self.stats.rock}" + (f" {self.stats.rock_hp:,} HP" if self.stats.rock_hp else "")
        self.status.set(f" {state}{extra} | {self.stats.summary()}")
        self.root.after(100, self.poll)

    def quit(self):
        if self.macro:
            self.macro.stop()
        self.hotkeys.stop()
        self.root.destroy()

    def run(self):
        self.root.mainloop()


def selftest():
    """Used by the release build to prove the packaged exe starts: writes logs/selftest.txt and exits."""
    ok, msg = ocr_status()
    info = {"version": VERSION, "cv2": cv2.__version__, "numpy": np.__version__, "ocr": msg,
            "rocks": len(RockDB().drops), "frozen": bool(getattr(sys, "frozen", False))}
    (LOG_DIR / "selftest.txt").write_text(json.dumps(info))
    print(json.dumps(info))


if __name__ == "__main__":
    if "--selftest" in sys.argv:
        selftest()
        sys.exit(0)
    App().run()
