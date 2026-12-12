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

VERSION = "2.2.2"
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
    """Returns list of (text, (x1, y1, x2, y2)) per line, coords in *img* pixels."""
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
        xs, ys, xe, ye = [], [], [], []
        for word in line.words:
            r = word.bounding_rect
            xs.append(r.x); ys.append(r.y); xe.append(r.x + r.width); ye.append(r.y + r.height)
        if xs:
            out.append((line.text, (min(xs) / scale, min(ys) / scale, max(xe) / scale, max(ye) / scale)))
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
        L = lines.setdefault(key, [[], x, y, x + w, y + h])
        L[0].append(word)
        L[1], L[2] = min(L[1], x), min(L[2], y)
        L[3], L[4] = max(L[3], x + w), max(L[4], y + h)
    return [(" ".join(wd), (x1 / 2, y1 / 2, x2 / 2, y2 / 2)) for wd, x1, y1, x2, y2 in lines.values()]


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


def ocr_lines(img, dark_text=False, psm=11):
    """OCR -> list of (text, (cx, cy)) line centers in *img* pixel coords."""
    if OCR_ENGINE["name"] == "tesseract":
        raw = _tess_raw(img, dark_text, psm)
    else:
        raw = _win_ocr_raw(img, 2.0)
    return [(t, (int((x1 + x2) / 2), int((y1 + y2) / 2))) for t, (x1, y1, x2, y2) in raw]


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
        if self.method == "template":
            thr = self.cfg["detection"]["template_threshold"]
            for ore, tpl in self.templates.items():
                n = len(find_all(img, tpl, thr))
                if n:
                    found[ore] += n
        else:
            for line, _ in ocr_lines(img, self.cfg["detection"].get("dark_text", False), psm=6):
                line = line.strip()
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

    def run(self):
        if not self.region:
            log("Ore popup region not set (Setup tab) - pickup detection idle.")
            return
        while not self.stop_evt.is_set():
            t = time.monotonic()
            try:
                for ore, n in self.diff(t, self.read_frame(grab(self.region))).items():
                    self.on_ore(ore, n)
            except Exception as e:
                log(f"Detector error: {e}")
            self.stop_evt.wait(max(0.0, self.interval - (time.monotonic() - t)))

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
                    body = json.dumps({"content": f"Rare ore: **{ore}** x{n}"}).encode()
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

    # --- selective selling
    def locate_sell_ores(self, wanted):
        """Find wanted ores in the seller's item list -> [(ore, x, y)] screen coords."""
        s = self.cfg["sell"]
        region = s["list_region"]
        img = grab(region)
        ox, oy = screen_origin(region)
        hits = []
        if s["find_by"] == "template":
            for ore in wanted:
                f = BASE / "templates" / "sell_ores" / f"{ore}.png"
                if f.exists():
                    pos = find_on_screen(f, s["template_threshold"], region, img)
                    if pos:
                        hits.append((ore, *pos))
        else:
            seen = set()
            for text, (cx, cy) in ocr_lines(img, s.get("dark_text", False)):
                ore = self.matcher.match(text)
                if ore in wanted and ore not in seen:  # exact known-ore match only
                    seen.add(ore)
                    hits.append((ore, ox + cx, oy + cy))
        return hits

    def click_sell_button(self):
        s = self.cfg["sell"]
        ok = self.click_template({"file": s["sell_button"], "timeout": 4, "after": 0.6})
        if s.get("confirm_button"):
            self.click_template({"file": s["confirm_button"], "timeout": 2,
                                 "optional": True, "after": 0.6})
        return ok

    def sell(self):
        s = self.cfg["sell"]
        wanted = set(self.sell_ores)
        log(f"Selling ({len(wanted)} ore types eligible)...")
        self.release_all()
        if not self.run_steps(s["open_steps"]):
            log("Couldn't reach/open the seller - skipping this sell.")
            return False
        if not s.get("list_region"):
            log("Sell list region not set (Setup tab) - can't pick ores. Closing.")
            self.run_steps(s["close_steps"])
            return False

        clicked = []
        for page in range(s["scroll_pages"] + 1):
            if not self.running.is_set():
                return False
            for ore, x, y in self.locate_sell_ores(wanted - set(clicked)):
                roblox_click(x, y)
                clicked.append(ore)
                if not self.wait(s["click_delay"]):
                    return False
                if s["mode"] == "per_ore":  # game sells one selected stack at a time
                    self.click_sell_button()
            if set(clicked) >= wanted:
                break
            r = s["list_region"]
            pdi.moveTo(r[0] + r[2] // 2, r[1] + r[3] // 2)
            mouse.Controller().scroll(0, s["scroll_amount"])
            if not self.wait(0.5):
                return False

        if clicked and s["mode"] == "select_then_sell":
            self.click_sell_button()
        log("Sold: " + (", ".join(clicked) if clicked else "nothing matching was in the list"))
        for o in clicked:
            self.stats.sold[o] += 1
        return self.run_steps(s["close_steps"])

    def equip(self):
        k = self.cfg["mining"].get("equip_key")
        if k:
            pdi.press(k)
            self.wait(0.3)

    # --- main loop
    def loop(self):
        m, s = self.cfg["mining"], self.cfg["sell"]
        self.next_sell = time.monotonic() + s["every_minutes"] * 60
        last_summary = time.monotonic()
        self.stats.last_ore_time = time.monotonic()
        self.equip()
        while self.running.is_set() and not self.dead.is_set():
            pdi.mouseDown(); self.mouse_down = True
            ok = self.wait(m["hold_seconds"])
            pdi.mouseUp(); self.mouse_down = False
            if not ok or not self.wait(m["release_seconds"]):
                break

            if s["enabled"] and self.sell_ores and time.monotonic() >= self.next_sell:
                self.sell()
                self.equip()
                self.next_sell = time.monotonic() + s["every_minutes"] * 60
                self.stats.last_ore_time = time.monotonic()

            if time.monotonic() - self.stats.last_ore_time > m["no_ore_timeout_seconds"]:
                log("No ore for a while - repositioning.")
                self.run_steps(m["reposition_steps"])
                self.stats.last_ore_time = time.monotonic()

            if time.monotonic() - last_summary > 60:
                log("STATS " + self.stats.summary())
                last_summary = time.monotonic()
        self.release_all()

    def start(self):
        self.running.set()
        self.detector.start()

        def body():
            try:
                self.loop()
            except Exception as e:
                log(f"Macro crashed: {e}")
            finally:
                self.release_all()
                self.detector.stop()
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
        bat = exe.with_name("_update.bat")
        bat.write_text(
            "@echo off\r\n"
            f":wait\r\ntasklist /FI \"PID eq {os.getpid()}\" | find \"{os.getpid()}\" >nul && "
            "(timeout /t 1 /nobreak >nul & goto wait)\r\n"
            f"move /Y \"{new}\" \"{exe}\" >nul\r\n"
            f"start \"\" \"{exe}\"\r\n"
            "del \"%~f0\"\r\n")
        return lambda: subprocess.Popen(["cmd", "/c", str(bat)], creationflags=0x08000000)

    for fname in UPDATE_FILES:
        if fname in names and fname != "rocks.json":
            (BASE / fname).write_bytes(z.read(names[fname]))
    return lambda: subprocess.Popen([sys.executable, str(BASE / "forge_macro.py")], cwd=str(BASE))


# ================================================================ GUI
class App:
    def __init__(self):
        self.cfg = load_config()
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
        if self.cfg.setdefault("update", {}).get("check_on_startup", True):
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
        ("Sell every (minutes)", ("sell", "every_minutes"), float),
        ("Auto-sell enabled", ("sell", "enabled"), bool),
        ("Sell UI mode (select_then_sell / per_ore)", ("sell", "mode"), str),
        ("Find ores in sell list by (ocr / template)", ("sell", "find_by"), str),
        ("Sell list scroll pages", ("sell", "scroll_pages"), int),
        ("Swing hold (s)", ("mining", "hold_seconds"), float),
        ("Swing release (s)", ("mining", "release_seconds"), float),
        ("Reposition after no ore for (s)", ("mining", "no_ore_timeout_seconds"), float),
        ("Pickaxe hotbar key", ("mining", "equip_key"), str),
        ("Pause when Roblox unfocused", ("general", "pause_when_unfocused"), bool),
        ("Pickup detection (ocr / template)", ("detection", "method"), str),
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
        mk = self.cfg["hotkeys"]["mark"].upper()
        rows = [
            ("1. Set ore pickup popup region",
             lambda: tool_region(("detection", "region"), "ore popup region", "region_preview.png"),
             f"Hover corners + {mk}. Mine a few ores first so you know where popups show."),
            ("2. Record walk: mine -> seller", lambda: tool_record("to_seller"),
             "Stand at your mining spot, walk to Greedy Cey, press F7."),
            ("3. Record walk: seller -> mine", lambda: tool_record("back_to_mine"),
             "Walk back to the mining spot, press F7."),
            ("4. Set seller item-list region",
             lambda: tool_region(("sell", "list_region"), "sell list region", "sell_list_preview.png"),
             f"Open the sell menu, then mark the area where ores are listed ({mk})."),
            ("5. Capture Sell button", lambda: tool_snip("sell_button"), "Snip the Sell button."),
            ("6. Capture Confirm button (optional)", lambda: tool_snip("confirm"),
             "Only if selling asks 'Are you sure?'."),
            ("7. Capture Close button (optional)", lambda: tool_snip("close"), "The X on the sell menu."),
            ("Capture ore image for sell list (template mode)", self.snip_sell_ore,
             "Only needed if 'Find ores in sell list by' = template."),
            ("Test pickup detection (toggle)", self.toggle_test, "Mine by hand and watch the Log tab."),
        ]
        for i, (label, fn, hint) in enumerate(rows):
            ttk.Button(f, text=label, width=42,
                       command=lambda fn=fn: threading.Thread(target=fn, daemon=True).start()
                       ).grid(row=i, column=0, sticky="w", pady=4)
            ttk.Label(f, text=hint, foreground="#555").grid(row=i, column=1, sticky="w", padx=8)

    def snip_sell_ore(self):
        UI_Q.put("ask_sell_ore")

    def toggle_test(self):
        if self.test_detector:
            self.test_detector.stop()
            self.test_detector = None
            log("Detection test stopped.")
            return
        cfg = load_config()
        self.stats.cfg = cfg
        det = OreDetector(cfg, self.db.all_ores() + cfg.get("extra_ores", []), self.stats.add)
        if det.region:
            img = grab(det.region)
            cv2.imwrite(str(LOG_DIR / "debug_region.png"), img)
            cv2.imwrite(str(LOG_DIR / "debug_ocr_input.png"), preprocess_text(img, cfg["detection"]["dark_text"]))
            log("Detection test running (logs/debug_*.png show what it sees). Click again to stop.")
        det.start()
        self.test_detector = det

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
        s = cfg["sell"]
        if s["enabled"]:
            if not sell_list(cfg, self.db):
                warns.append("Every ore is unticked - auto-sell will have nothing to sell.")
            for st in s["open_steps"] + s["close_steps"]:
                if st["do"] == "path" and not p(st["file"]).exists():
                    warns.append(f"Missing walk recording: {st['file']} (Setup tab)")
            if not s.get("list_region"):
                warns.append("Sell list region not set (Setup tab, step 4).")
            if not p(s["sell_button"]).exists():
                warns.append("Sell button image not captured (Setup tab, step 5).")
            if s["find_by"] == "ocr" and not ocr_status()[0]:
                warns.append(ocr_status()[1] + " - can't read the sell list.")
        if not cfg["detection"].get("region"):
            warns.append("Ore popup region not set - pickups won't be counted.")
        elif cfg["detection"]["method"] == "ocr" and not ocr_status()[0]:
            warns.append(ocr_status()[1] + " - pickups won't be counted.")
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
        sell_txt = (f"Every {cfg['sell']['every_minutes']:g} min — {len(ores)} ore type(s):\n" + ", ".join(ores)
                    if cfg["sell"]["enabled"] else "Auto-sell OFF")
        section("Auto-sell", sell_txt)
        if cfg.get("keep_ores"):
            kept = [o for o in cfg["keep_ores"] if o in self.db.ores_for(cfg["rocks_selected"])]
            if kept:
                section("Keeping (never sold)", ", ".join(kept))
        m = cfg["mining"]
        section("Mining settings",
                f"Swing {m['hold_seconds']:g}s / release {m['release_seconds']:g}s • pickaxe key "
                f"'{m['equip_key']}' • reposition after {m['no_ore_timeout_seconds']:g}s with no ore\n"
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
                self.cfg["sell"]["list_region"] = fresh["sell"]["list_region"]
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
        self.status.set(f" {state}{extra} | {self.stats.summary()}")
        self.root.after(100, self.poll)

    def quit(self):
        if self.macro:
            self.macro.stop()
        self.hotkeys.stop()
        self.root.destroy()

    def run(self):
        self.root.mainloop()


if __name__ == "__main__":
    App().run()
