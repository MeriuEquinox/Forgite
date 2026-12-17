"""
The Forge (Roblox) Macro - v2
  * Settings window: pick the rock(s) you're mining; the ores they drop become the sell list
  * F1: shows a confirmation popup -> click Start (or press F1 again) to begin; F1 while running pauses
  * F8: emergency stop (pauses and releases all keys)
  * Auto mine, timed auto sell (only ores from the selected rocks), ore pickup detection + logging
"""
import ctypes
import ctypes.wintypes
import csv
import datetime as dt
import difflib
import json
import math
import queue
import random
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

VERSION = "2.13.3"
DEFAULT_REPO = "MeriuEquinox/Forgite"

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


def ocr_skeleton(s):
    """Fold characters OCR commonly mixes up, so 'Aquiade', 'Aqujade' and 'Aqu1ade' compare equal."""
    s = s.replace("rn", "m").replace("vv", "w")
    return s.translate(str.maketrans({"j": "i", "l": "i", "1": "i", "|": "i", "0": "o", "5": "s", "8": "b"}))


class OreMatcher:
    """Maps a line of OCR text to a known ore name (exact substring first, then fuzzy)."""

    def __init__(self, names):
        self.lower = {n.lower(): n for n in names}
        self.by_len = sorted(self.lower, key=len, reverse=True)
        self.norm = {re.sub(r"[^a-z0-9]", "", n.lower()): n for n in names}
        self.skel = {}
        for k, n in self.norm.items():
            self.skel.setdefault(ocr_skeleton(k), n)

    def best(self, text, cutoff=0.86, margin=0.04):
        """The one ore a tile label most likely is: exact (ignoring spaces/punctuation) or a clear
        fuzzy winner. Close calls between two similar names (Orange vs Arcane Crystal) return None."""
        a = re.sub(r"[^a-z0-9]", "", text.lower())
        if not a:
            return None
        if a in self.norm:
            return self.norm[a]
        if ocr_skeleton(a) in self.skel:  # same word once OCR lookalikes (i/j/l/1, 0/o, rn/m) are folded
            return self.skel[ocr_skeleton(a)]
        sa = ocr_skeleton(a)
        scored = sorted(((difflib.SequenceMatcher(None, sa, ocr_skeleton(k)).ratio(), n)
                         for k, n in self.norm.items()), reverse=True)
        top, runner = scored[0], (scored[1] if len(scored) > 1 else (0, None))
        if top[0] >= cutoff and top[0] - runner[0] >= margin:
            return top[1]
        # stray characters around an exact name ("f Sealed Curse", "Wraith x25")
        hits = [n for k, n in self.norm.items() if k in a and len(a) - len(k) <= 4]
        return max(hits, key=len) if hits else None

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
            "left": int(region[0]), "top": int(region[1]), "width": int(region[2]), "height": int(region[3])}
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
_OCR_LOCK = threading.Lock()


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
    for attempt in range(4):
        try:
            with _OCR_LOCK:  # Windows OCR handles one recognition at a time per engine
                result = asyncio.run(run())
            break
        except OSError as e:
            if "already running" not in str(e) or attempt == 3:
                raise
            time.sleep(0.15)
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


def gold_underline(img):
    """(x0, x1, y) of the longest gold horizontal line in *img* (the selected tab's underline), or None."""
    if img is None or img.size == 0:
        return None
    f = img.astype(np.int16)
    b, g, r = f[..., 0], f[..., 1], f[..., 2]
    m = (r > 170) & (g > 120) & (b < 110) & (r - b > 90)
    best = None
    for y in range(m.shape[0]):
        xs = np.nonzero(m[y])[0]
        if len(xs) < max(20, 0.04 * m.shape[1]):
            continue
        if xs.max() - xs.min() > 1.3 * len(xs):   # not one solid line
            continue
        if not best or len(xs) > best[3]:
            best = (int(xs.min()), int(xs.max()), y, len(xs))
    return best[:3] if best else None


def ores_tab_point(sc):
    """Where to click for the Ores tab of the Sell window, or None.
    Newer UI: icon tabs with counts ("276" all items, "55" ores) in the row between the
    "Sell Items" title and the RARITY row - the ores tab is the 2nd count from the left.
    Older UI: a tab labelled ORES."""
    named = [b for w, b in sc.words() if w.upper().startswith("ORES") and w.isupper()]
    if named:
        return center(min(named, key=lambda b: b[1]))
    title = [(t, b) for t, b, _ in sc.lines if "ellitem" in re.sub(r"[^a-z]", "", t.lower())]
    rarity = sc.find_line("RARITY") or sc.find_line("Common") or sc.find_line("Uncommon")
    if not title:
        return None
    t_bottom = max(b[3] for _, b in title)
    t_h = max(b[3] - b[1] for _, b in title)
    r_top = min(b[1] for _, b in rarity) if rarity else t_bottom + 4 * t_h
    isnum = lambda w: re.fullmatch(r"[\d,.]{1,6}", w.strip())
    counts = [b for w, b in sc.words() if isnum(w) and t_bottom < b[1] and b[3] < r_top]
    if len(counts) < 2:
        # the unselected tab's count is dim grey - read the tab row again with the contrast boosted
        x0, y0 = sc.region[0], sc.region[1]
        ya, yb = int(t_bottom - y0 + 2), int(r_top - y0 - 2)
        if yb - ya > 8:
            g = cv2.cvtColor(sc.img[ya:yb], cv2.COLOR_BGR2GRAY)
            g = cv2.normalize(g, None, 0, 255, cv2.NORM_MINMAX)
            g = np.clip((g.astype(np.int16) - 40) * 2, 0, 255).astype(np.uint8)
            try:
                lines = ocr_full(cv2.cvtColor(g, cv2.COLOR_GRAY2BGR), 2.0)
            except Exception:
                lines = []
            extra = [(b[0] + x0, b[1] + y0 + ya, b[2] + x0, b[3] + y0 + ya)
                     for _, _, ws in lines for w, b in ws if isnum(w)]
            for b in extra:
                if not any(b[0] < c[2] and c[0] < b[2] for c in counts):   # skip ones already found
                    counts.append(b)
    if len(counts) < 2:
        # last resort: the selected tab has a gold underline; the Ores tab is the next one to its right
        x0, y0 = sc.region[0], sc.region[1]
        ya, yb = int(t_bottom - y0), int(r_top - y0)
        u = gold_underline(sc.img[max(0, ya):max(ya + 1, yb)])
        if not u:
            return None
        ux0, ux1, uy = u
        w = ux1 - ux0
        if counts and not (ux0 + x0 <= center(counts[0])[0] <= ux1 + x0):
            return None   # the one count we read isn't the selected tab - unclear layout
        return (int(x0 + (ux0 + ux1) / 2 + 1.25 * w), int(y0 + ya + uy - 0.45 * w))
    # keep the row (same height band) that has the most counts
    counts.sort(key=lambda b: b[1])
    rows = []
    for b in counts:
        for row in rows:
            if abs(row[0][1] - b[1]) < (b[3] - b[1]) * 1.2:
                row.append(b)
                break
        else:
            rows.append([b])
    row = sorted(max(rows, key=len), key=lambda b: b[0])
    if len(row) < 2:
        return None
    b = row[1]
    h = b[3] - b[1]
    return (int(b[0] - 1.2 * h), int((b[1] + b[3]) / 2))   # the crystal icon just left of the count


def scroll_shift(prev, cur, page_h):
    """How far the grid content moved up between two reads (px). Matches the same tile names in both
    reads and takes the most common vertical shift; a full page if nothing matches."""
    votes = []
    for t, b in cur:
        n = norm_name(t)
        for pt, pb in prev:
            if norm_name(pt) == n and abs(pb[0] - b[0]) < 0.5 * max(8, b[3] - b[1]) * 4:
                d = pb[1] - b[1]
                if d > -4:
                    votes.append(max(0.0, d))
    if not votes:
        return float(page_h)
    votes.sort()
    best = max(votes, key=lambda v: sum(1 for u in votes if abs(u - v) <= 6))
    return float(np.median([u for u in votes if abs(u - best) <= 6]))


def grid_labels(sc):
    """Tile name labels in a Screen: OCR lines are split wherever there's a wide gap between words,
    because a whole row of tile names can come back as one line."""
    out = []
    for _, _, words in sc.lines:
        group = []
        for w, b in sorted(words, key=lambda wb: wb[1][0]):
            if group:
                gap = b[0] - group[-1][1][2]
                h = max(group[-1][1][3] - group[-1][1][1], b[3] - b[1])
                if gap > 1.2 * h:
                    out.append(group)
                    group = []
            group.append((w, b))
        if group:
            out.append(group)
    labels = []
    for g in out:
        box = (min(b[0] for _, b in g), min(b[1] for _, b in g), max(b[2] for _, b in g), max(b[3] for _, b in g))
        labels.append((" ".join(w for w, _ in g), box))
    return labels


def confirm_yes(sc):
    """Center of the YES button on the 'HEY! Do you want to sell these items for ...?' dialog, or None."""
    x, y, w, h = sc.region
    yes = [b for b in sc.find_words("YES", case=False)
           if x + w * 0.25 < center(b)[0] < x + w * 0.75 and y + h * 0.25 < center(b)[1] < y + h * 0.80]
    if not yes:
        return None
    if not (sc.has("want to sell") or sc.find_words("NO", case=False) or sc.has("HEY")):
        return None
    return center(yes[0])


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


def wheel_over(x, y, ticks):
    """Scroll the mouse wheel over (x, y): + up, - down. Uses Windows' own wheel events (Roblox can
    ignore wheel input from some libraries) after a small hover wiggle so the list knows it's hovered."""
    pdi.moveTo(int(x), int(y))
    time.sleep(0.05)
    pdi.moveRel(3, 0)
    time.sleep(0.03)
    pdi.moveRel(-3, 0)
    time.sleep(0.05)
    step = 1 if ticks > 0 else -1
    for _ in range(abs(int(ticks))):
        if sys.platform == "win32":
            ctypes.windll.user32.mouse_event(0x0800, 0, 0, 120 * step, 0)  # MOUSEEVENTF_WHEEL
        else:
            mouse.Controller().scroll(0, step)
        time.sleep(0.03)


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
        self.paused = threading.Event()  # set while the macro drives the inventory/sell UI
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
            if self.paused.is_set():
                self.stop_evt.wait(0.3)
                continue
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
        self.paused = threading.Event()

    def labels(self, frac, scale=2.0):
        """Every rock label ("<name> <hp> HP") in a region given as window fractions.
        Returns dicts: name (resolved), raw, hp (int or None), box (screen coords)."""
        region = frac_region(frac)
        scale = min(scale, 2600 / max(1, region[2]))  # Windows OCR image size limit
        words = Screen(region, scale=scale).words()
        out = []
        for w, b in words:
            if w.strip(".,:").upper() != "HP" and not re.fullmatch(r"[\dOoIl,\.]{2,}HP", w.strip(".,:"), re.I):
                continue
            glued = parse_hp(w.strip(".,:")[:-2]) if len(w.strip(".,:")) > 2 else None
            h = b[3] - b[1]
            row = sorted([(ww, bb) for ww, bb in words
                          if abs((bb[1] + bb[3]) / 2 - (b[1] + b[3]) / 2) < 0.7 * h and bb[2] <= b[0] + 2
                          and b[0] - bb[2] < 40 * h], key=lambda t: t[1][0])
            hp, name_words, xs = None, [], [b]
            for ww, bb in row:
                v = parse_hp(ww)
                if v is not None:
                    hp = v
                elif hp is None:  # name words come before the number
                    name_words.append(ww)
                xs.append(bb)
            hp = glued if glued is not None else hp
            name = " ".join(name_words).strip()
            if not name:
                continue
            box = (min(x[0] for x in xs), min(x[1] for x in xs), max(x[2] for x in xs), max(x[3] for x in xs))
            out.append({"name": self.resolve(name), "raw": name, "hp": hp, "box": box})
        return out

    def scan(self):
        frac = self.cfg["mining"]["rock_label_region_frac"]
        region = frac_region(frac)
        cx, cy = region[0] + region[2] / 2, region[1] + region[3] / 2
        labs = self.labels(frac)
        if not labs:
            return None, None
        best = min(labs, key=lambda l: (l["box"][0] - cx) ** 2 + (l["box"][1] - cy) ** 2)
        return best["name"], best["hp"]

    def resolve(self, name):
        """Rock name from (possibly partial) OCR text. 'Crystal' alone becomes 'Floating Crystal' when
        that's the selected vein ending in 'Crystal'; unknown text is returned as-is."""
        exact = self.matcher.best(name)
        if exact:
            return exact
        a = norm_name(name)
        if len(a) >= 4:
            cands = [r for r in self.matcher.lower.values() if a in norm_name(r)]
            selected = [r for r in cands if r in self.cfg.get("rocks_selected", [])]
            if len(selected) == 1:
                return selected[0]
            if len(cands) == 1:
                return cands[0]
        return name  # unknown rock (events like Comet Rock): show what was read, don't guess

    def run(self):
        while not self.stop_evt.is_set():
            t = time.monotonic()
            if self.paused.is_set():
                self.stop_evt.wait(0.3)
                continue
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


# ================================================================ Discord notifications
ECLIPSE_RARE = ["Merfarukite", "Invertite", "Umutite", "Eclipse Stone", "Fireatacckite", "Aidaite", "Ewalkerite"]

RUN = {"resets": 0, "errors": 0, "sells": 0, "tiles_sold": 0, "rare_log": [], "last_reset": "",
       "started": None}


def _fmt_dur(sec):
    sec = int(sec)
    h, m = divmod(sec // 60, 60)
    return f"{h}h {m:02d}m" if h else f"{m}m"


class Notifier:
    """Discord webhook: batched rare-ore pings, hourly summaries, and errors with a screenshot."""
    AMBER, RED, GREEN = 0xF59E0B, 0xEF4444, 0x22C55E

    def __init__(self):
        self.cfg = None
        self.pending = Counter()
        self.lock = threading.Lock()
        self.last_error = {}
        threading.Thread(target=self._flusher, daemon=True).start()

    def opt(self, key, default=True):
        return bool(self.cfg and self.cfg.get("webhook", {}).get(key, default))

    @property
    def url(self):
        return (self.cfg or {}).get("detection", {}).get("discord_webhook_url", "").strip()

    def post(self, embed, png=None, content=None):
        """Send one message (in the background). png: encoded PNG bytes attached and shown in the embed."""
        url = self.url
        if not url:
            return
        embed = dict(embed, footer={"text": f"Forgite v{VERSION}"},
                     timestamp=dt.datetime.now(dt.timezone.utc).isoformat())
        payload = {"username": "Forgite", "embeds": [embed]}
        if content:
            payload["content"] = content
            payload["allowed_mentions"] = {"parse": ["everyone", "users", "roles"]}
        else:
            # silent: shows up in the channel but doesn't buzz anyone (Discord "suppress notifications")
            payload["flags"] = 4096
            payload["allowed_mentions"] = {"parse": []}

        def send():
            try:
                if png is None:
                    body, ctype = json.dumps(payload).encode(), "application/json"
                else:
                    payload["embeds"][0]["image"] = {"url": "attachment://screenshot.png"}
                    boundary = "----forgite" + str(int(time.time() * 1000))
                    parts = [
                        f"--{boundary}\r\nContent-Disposition: form-data; name=\"payload_json\"\r\n"
                        f"Content-Type: application/json\r\n\r\n".encode() + json.dumps(payload).encode() + b"\r\n",
                        f"--{boundary}\r\nContent-Disposition: form-data; name=\"files[0]\"; "
                        f"filename=\"screenshot.png\"\r\nContent-Type: image/png\r\n\r\n".encode() + png + b"\r\n",
                        f"--{boundary}--\r\n".encode()]
                    body, ctype = b"".join(parts), f"multipart/form-data; boundary={boundary}"
                req = urllib.request.Request(url, data=body, headers={"Content-Type": ctype,
                                                                      "User-Agent": f"Forgite/{VERSION}"})
                urllib.request.urlopen(req, timeout=15)
            except Exception as e:
                log(f"Webhook failed: {e}")
        threading.Thread(target=send, daemon=True).start()

    # --- rare ores: collected for a few seconds so a burst becomes one message
    def rare(self, ore, n):
        RUN["rare_log"].append((dt.datetime.now().strftime("%H:%M"), ore, n, time.time()))
        del RUN["rare_log"][:-200]
        if self.opt("rare"):
            with self.lock:
                self.pending[ore] += n

    def _flusher(self):
        while True:
            time.sleep(8)
            with self.lock:
                batch, self.pending = self.pending, Counter()
            if batch:
                lines = "\n".join(f"**{o}** x{n}" for o, n in batch.most_common())
                wh = (self.cfg or {}).get("webhook", {})
                ping_ores = {o.lower() for o in wh.get("ping_ores", ["Fireatacckite"])}
                hit = [o for o in batch if o.lower() in ping_ores]
                content = None
                if hit:
                    who = str(wh.get("ping_who", "@everyone")).strip() or "@everyone"
                    if who.isdigit():
                        who = f"<@{who}>"
                    content = f"{who} {', '.join(hit)}!"
                self.post({"title": "\U0001f48e Rare ore" + ("s" if len(batch) > 1 else ""),
                           "description": lines, "color": self.AMBER}, content=content)

    # --- errors: screenshot of the Roblox window; the same error at most once every 2 minutes
    def error(self, message):
        RUN["errors"] += 1
        if not self.opt("errors"):
            return
        now = time.monotonic()
        if now - self.last_error.get(message, -1e9) < 120:
            return
        self.last_error[message] = now
        png = None
        if self.opt("screenshots"):
            try:
                ok, buf = cv2.imencode(".png", grab(roblox_rect()))
                png = buf.tobytes() if ok else None
            except Exception:
                png = None
        self.post({"title": "⚠️ Forgite error", "description": message, "color": self.RED}, png)

    def _screenshot(self):
        try:
            ok, buf = cv2.imencode(".png", cv2.resize(grab(roblox_rect()), None, fx=0.6, fy=0.6,
                                                     interpolation=cv2.INTER_AREA))
            return buf.tobytes() if ok else None
        except Exception:
            return None

    @staticmethod
    def _context(cfg):
        m = cfg.get("mining", {})
        mode = {"hunt": "Hunt", "alternate": "Spin & mine"}.get(m.get("mode"), "Stand & mine")
        veins = ", ".join(cfg.get("rocks_selected", [])) or "-"
        return f"{cfg.get('biome', '?')} \u00b7 {veins} \u00b7 {mode}"

    # --- short status update (every few minutes): is it alive, how is it doing
    def status(self, stats, period_counts, minutes):
        if not self.opt("status_updates"):
            return
        up = time.monotonic() - stats.start
        total = sum(stats.counts.values())
        p_total = sum(period_counts.values())
        rate_s = total / up * 3600 if up > 60 else 0
        rate_p = p_total / (minutes * 60) * 3600 if minutes > 0.5 else 0
        rare_p = [r for r in RUN["rare_log"] if r[3] >= time.time() - minutes * 60]
        top = " \u00b7 ".join(f"{o} {n}" for o, n in period_counts.most_common(6)) or "nothing yet"
        desc = (f"**Running {_fmt_dur(up)}** \u2014 {self._context(self.cfg)}\n"
                f"Last {minutes:.0f} min: **{p_total}** ores ({rate_p:.0f}/hr) \u2014 {top}\n"
                f"Session: **{total}** ores ({rate_s:.0f}/hr) \u00b7 {RUN['sells']} sells "
                f"({RUN['tiles_sold']} stacks) \u00b7 {RUN['resets']} resets")
        if rare_p:
            desc += "\nRare: " + ", ".join(f"{o} x{n}" for _, o, n, _ in rare_p[-8:])
        if p_total == 0 and minutes >= 5:
            desc += "\n\u26a0\ufe0f No ores picked up in this period."
        self.post({"title": "\U0001f4e1 Status", "description": desc[:3900],
                   "color": self.GREEN if p_total else self.RED},
                  self._screenshot() if self.opt("status_screenshot") else None)

    # --- detailed summary (every 30 min by default)
    def summary(self, stats, period_counts, period_sold, minutes):
        if not self.opt("hourly_summary"):
            return
        up = time.monotonic() - stats.start
        hrs_p = max(minutes / 60, 1e-6)
        hrs_s = max(up / 3600, 1e-6)
        p_total = sum(period_counts.values())
        s_total = sum(stats.counts.values())
        rare = set(self.cfg.get("detection", {}).get("rare_ores", [])) if self.cfg else set()
        rows = []
        for o, n in period_counts.most_common(20):
            mark = "*" if o in rare else " "
            rows.append(f"{mark}{o[:17]:<17} {n:>5} {n / hrs_p:>6.0f}/h {stats.counts[o]:>6}")
        table = ("```\n Ore                got   rate   total\n" + "\n".join(rows)
                 + "\n(* = rare)\n```") if rows else "nothing picked up"
        sold = ", ".join(f"{o} x{n}" for o, n in period_sold.most_common(15)) or "nothing"
        rare_s = Counter()
        for _, o, n, _ in RUN["rare_log"]:
            rare_s[o] += n
        rare_recent = "\n".join(f"`{t}` **{o}** x{n}" for t, o, n, _ in RUN["rare_log"][-10:]) or "none yet"
        fields = [
            {"name": "Overview", "inline": False, "value": (
                f"{self._context(self.cfg)}\n"
                f"Period: **{p_total}** ores in {minutes:.0f} min ({p_total / hrs_p:.0f}/hr)\n"
                f"Session: **{s_total}** ores in {_fmt_dur(up)} ({s_total / hrs_s:.0f}/hr), "
                f"{len(stats.counts)} ore types")},
            {"name": f"Mined this period ({p_total})", "value": table[:1020], "inline": False},
            {"name": "Rare finds (latest)", "value": rare_recent[:1020], "inline": True},
            {"name": "Rare totals (session)", "inline": True,
             "value": ("\n".join(f"{o}: {n}" for o, n in rare_s.most_common(10)) or "none")[:1020]},
            {"name": "Selling", "inline": False, "value": (
                f"{RUN['sells']} sells, {RUN['tiles_sold']} stacks this session\n"
                f"This period: {sold}")[:1020]},
            {"name": "Health", "inline": False, "value": (
                f"{RUN['resets']} resets \u00b7 {RUN['errors']} errors"
                + (f" \u00b7 last reset: {RUN['last_reset']}" if RUN["last_reset"] else ""))[:1020]},
        ]
        self.post({"title": f"\U0001f4ca Summary ({minutes:.0f} min)", "color": self.GREEN, "fields": fields})


NOTIFY = Notifier()


APP_RECT = {"r": None}  # Forgite's own window on screen [x0, y0, x1, y1], kept up to date by the GUI


def in_rect(x, y, r):
    return bool(r) and r[0] <= x <= r[2] and r[1] <= y <= r[3]


def safe_point():
    """A point on the Roblox window that Forgite's own window doesn't cover (clicks/drags go to the game)."""
    x, y, w, h = roblox_rect()
    for fx, fy in ((0.5, 0.55), (0.5, 0.75), (0.75, 0.55), (0.25, 0.55), (0.75, 0.8), (0.25, 0.8), (0.5, 0.35)):
        px, py = int(x + w * fx), int(y + h * fy)
        if not in_rect(px, py, APP_RECT["r"]):
            return px, py
    return int(x + w * 0.5), int(y + h * 0.55)


def park_cursor():
    pdi.moveTo(*safe_point())


def find_healthbars(img, min_len_frac=0.022, exclude=None):  # noqa: C901
    """Roblox-style health bars: a thin stripe of flat, even reddish fill (rows of near-identical
    pixels) with darker rows directly above and below. Returns [(x0, y0, x1, y1)]."""
    H, W = img.shape[:2]
    f = img.astype(np.int16)
    b, g, r = f[..., 0], f[..., 1], f[..., 2]
    color = (r >= 95) & (r <= 230) & (g >= 30) & (g <= 110) & (b >= 30) & (b <= 110) & (r - g >= 50) & (np.abs(g - b) <= 14)
    flat = np.zeros_like(color)
    flat[:, :-1] = (np.abs(np.diff(f, axis=1)) <= 7).all(axis=2)
    m = color & flat
    if exclude:
        for (ex0, ey0, ex1, ey1) in exclude:
            m[max(0, ey0):max(0, ey1), max(0, ex0):max(0, ex1)] = False
    min_len = max(18, int(W * min_len_frac))
    runs = []  # (y, x0, x1)
    for y in range(H):
        row = m[y]
        if row.sum() < min_len:
            continue
        d = np.diff(np.concatenate(([0], row.view(np.int8), [0])))
        starts, ends = np.where(d == 1)[0], np.where(d == -1)[0]
        for s, e in zip(starts, ends):
            if e - s >= min_len:
                runs.append((y, s, e))
    bars = []
    for y, s, e in runs:  # stack runs on consecutive rows with overlapping x into one bar
        for bar in bars:
            if y - bar[3] <= 1 and min(e, bar[2]) - max(s, bar[0]) >= 0.6 * min(e - s, bar[2] - bar[0]):
                bar[0], bar[2], bar[3] = min(bar[0], s), max(bar[2], e), y
                break
        else:
            bars.append([s, y, e, y])
    out = []
    for x0, y0, x1, y1 in bars:
        thick, width = y1 - y0 + 1, x1 - x0
        if thick < 2 or thick > 5 or width < thick * 10:
            continue
        # a name label sits just above every real bar: look for white text pixels there
        tb = f[max(0, y0 - int(thick * 7 + 6)):max(0, y0 - 2), x0:x1].reshape(-1, 3)
        if len(tb) == 0:
            continue
        white = (tb.min(axis=1) > 160) & ((tb.max(axis=1) - tb.min(axis=1)) < 70)
        if white.mean() < 0.02:
            continue
        above = f[max(0, y0 - 2):y0, x0:x1].reshape(-1, 3)
        below = f[y1 + 1:min(H, y1 + 3), x0:x1].reshape(-1, 3)
        if len(above) == 0 or len(below) == 0:
            continue
        lum = lambda p: float(np.mean(p[:, 2] * 0.3 + p[:, 1] * 0.59 + p[:, 0] * 0.11))
        fill = lum(f[y0:y1 + 1, x0:x1].reshape(-1, 3))
        if lum(above) > fill - 8 or lum(below) > fill - 8:  # needs darker border rows around the fill
            continue
        out.append((int(x0), int(y0), int(x1), int(y1)))
    return out


def shiftlock_on():
    """Shift Lock pins the mouse cursor to the middle of the game. Nudge the cursor away from the
    middle; if Roblox snaps it straight back, Shift Lock (or first person) is on."""
    if sys.platform != "win32":
        return False
    u = ctypes.windll.user32
    x0, y0, _w, _h = roblox_rect(); x1, y1 = x0 + _w, y0 + _h
    cx, cy = (x0 + x1) // 2, (y0 + y1) // 2
    snapped = 0
    for dx, dy in ((0.18, 0.22), (-0.2, 0.18)):
        u.SetCursorPos(int(cx + dx * (x1 - x0)), int(cy + dy * (y1 - y0)))
        time.sleep(0.12)
        pt = ctypes.wintypes.POINT()
        u.GetCursorPos(ctypes.byref(pt))
        if abs(pt.x - cx) <= 40 and abs(pt.y - cy) <= 40:
            snapped += 1
    return snapped == 2


def ensure_shiftlock(keys, wait=time.sleep):
    """Make sure Shift Lock is on, pressing the Shift Lock key(s) if it isn't. Returns the key that
    worked ('' if it was already on) or None if Shift Lock couldn't be turned on."""
    if shiftlock_on():
        return ""
    for k in keys:
        if not k:
            continue
        pdi.press(k)
        wait(0.35)
        if shiftlock_on():
            log(f"  Shift Lock turned on with '{k}'.")
            return k
        pdi.press(k)  # that key didn't do it - undo whatever it toggled
        wait(0.2)
    return None


def turn_view(px, method="shiftlock", chunk=None):
    """Turn the camera fast with raw mouse movement (what Roblox reads for camera/Shift Lock).
    shiftlock: plain movement (with Shift Lock on, the character turns with the camera).
    rightdrag: hold the right button while moving (turns the camera only)."""
    if sys.platform != "win32" or not px:
        return
    if method == "rightdrag":
        park_cursor()
    u = ctypes.windll.user32
    if method == "rightdrag":
        u.mouse_event(0x0008, 0, 0, 0, 0)
        time.sleep(0.03)
    left = int(round(px))
    chunk = chunk or max(20, -(-abs(left) // 6))   # whole turn in ~6 quick pieces (~50 ms)
    while left:
        d = max(-chunk, min(chunk, left))
        u.mouse_event(0x0001, d, 0, 0, 0)
        left -= d
        time.sleep(0.008)
    if method == "rightdrag":
        time.sleep(0.03)
        u.mouse_event(0x0010, 0, 0, 0, 0)


def _world_band(img):
    """The part of the game view that's reliably the 3D world while standing still in Shift Lock: the
    upper middle band. Skips the top bar, the bottom HUD/hotbar and the character in the middle."""
    H, W = img.shape[:2]
    return img[int(H * 0.08):int(H * 0.40), int(W * 0.04):int(W * 0.96)]


def view_frame():
    r = roblox_rect()
    img = grab(r)
    a = APP_RECT["r"]
    if a:
        img[max(0, a[1] - r[1]):max(0, a[3] - r[1]), max(0, a[0] - r[0]):max(0, a[2] - r[0])] = 0
    return cv2.cvtColor(img, cv2.COLOR_BGR2GRAY), r[3]


def view_thumb(size=(96, 54), frame=None):
    """Small grayscale picture of the world band (Forgite's own window blanked) for comparing views.
    Tiny sizes are very blurry on purpose: a blurry view changes slowly as the camera turns."""
    g = frame if frame is not None else view_frame()[0]
    small = cv2.resize(_world_band(g), size, interpolation=cv2.INTER_AREA)
    if size[0] <= 24:
        small = cv2.GaussianBlur(small, (0, 0), 1.2)
    return small.astype(np.int16)


def _band_shift(prev, cur):
    """Horizontal shift (screen px) of the world band between two frames, or None if unclear."""
    p = _world_band(prev).astype(np.float32)
    c = _world_band(cur).astype(np.float32)
    k = 480.0 / p.shape[1]
    p = cv2.resize(p, None, fx=k, fy=k, interpolation=cv2.INTER_AREA)
    c = cv2.resize(c, None, fx=k, fy=k, interpolation=cv2.INTER_AREA)
    win = cv2.createHanningWindow((p.shape[1], p.shape[0]), cv2.CV_32F)
    (dx, dy), resp = cv2.phaseCorrelate(p, c, win)
    if resp < 0.08 or abs(dy) > 0.25 * p.shape[0]:
        return None
    return dx / k


def calibrate_half_turn(method="shiftlock", step=25, max_px=20000, wait=None, fov_deg=70.0):
    """Measure mouse pixels per 180 degrees.
    1) Small test turns: track how far the world slides on screen and convert that to degrees with
       Roblox's field of view -> a first estimate.
    2) Turn until the view matches the start again (one full turn), only accepting a match near the
       estimate, then sweep 4 px at a time there for the exact spot.
    Leaves the camera facing where it started. Returns None if nothing reliable was found."""
    wait = wait or (lambda s: time.sleep(s))
    diff = lambda x, y: float(np.mean(np.abs(x - y)))
    f0, H = view_frame()
    start_c, start_f = view_thumb((16, 9), f0), view_thumb(frame=f0)
    focal = (H / 2.0) / math.tan(math.radians(fov_deg / 2.0))
    # --- 1) estimate from screen motion
    Wpx = f0.shape[1]
    prev, pos, deg, used, good, amt = f0, 0, 0.0, 0, 0, 4
    est_full = None
    for _ in range(24):   # small turns sized so the world slides ~2-6% of the screen each time
        turn_view(amt, method)
        pos += amt
        wait(0.06)
        cur, _ = view_frame()
        dx = _band_shift(prev, cur)
        prev = cur
        if dx is None or abs(dx) < 0.015 * Wpx:
            amt = min(amt * 2, 400)
            continue
        if abs(dx) > 0.08 * Wpx:
            amt = max(2, amt // 2)
            continue
        deg += math.degrees(math.atan(abs(dx) / focal))
        used += amt
        good += 1
        if good >= 6:
            break
    if good >= 4 and deg > 0.5:
        est_full = 360.0 * used / deg
        log(f"  turn estimate: ~{est_full / 2:.0f} px per 180\u00b0 (checking with a full turn)")
    lo, hi = (est_full * 0.6, est_full * 1.6) if est_full else (400, max_px)
    # --- 2) find the full turn
    trail, found = [], None
    while pos < min(max_px, hi + 6 * step):
        turn_view(step, method)
        pos += step
        wait(0.05)
        trail.append((pos, diff(view_thumb((16, 9)), start_c)))
        if pos < lo or len(trail) < 8:
            continue
        diffs = [d for _, d in trail]
        typical = sorted(diffs)[len(diffs) // 2]
        cand = [i for i in range(len(trail)) if lo <= trail[i][0] <= hi]
        if not cand:
            continue
        best_i = min(cand, key=lambda i: trail[i][1])
        if trail[best_i][1] < 0.55 * typical and len(trail) - 1 - best_i >= 3 and diffs[-1] > trail[best_i][1] * 1.3:
            found = trail[best_i][0]
            break
    if found is None:
        turn_view(-pos, method)
        if est_full:
            log("  full turn not recognised - using the estimate.")
            return est_full / 2.0
        return None
    lo_px = found - 2 * step
    turn_view(lo_px - pos, method)
    pos = lo_px
    fine = []
    while pos <= found + 2 * step:
        wait(0.04)
        fine.append((pos, diff(view_thumb(), start_f)))
        turn_view(4, method)
        pos += 4
    best = min(fine, key=lambda t: t[1])[0]
    turn_view(best - pos, method)   # face the start direction again
    return best / 2.0


# ================================================================ hunting (rocks that spawn in random spots)
def real_drop(before, after):
    """True if HP went down by a believable amount. A huge jump (8,500 -> 500) is an OCR misread
    (a lost digit), not a few seconds of mining."""
    return bool(before and after and 0 < before - after <= before * 0.4)


class Hunter:
    """
    Finds target rocks by their "<name> <hp> HP" label, turns the camera to face the closest one
    (arrow keys), walks to it (W) in short bursts and mines it until its label disappears.
    Turning self-calibrates from how far the label actually moves. When nothing is in view it spins
    to look around; after a full spin it walks back toward an anchor label (the Dragon Head Pickaxe
    in the middle of Corruption's Heart) and looks again.
    """

    def __init__(self, macro):
        self.m, self.cfg = macro, macro.cfg
        self.h = macro.cfg["hunt"]
        self.targets = [norm_name(t) for t in self.h["targets"]]
        self.method = self.h.get("turn_method", "mouse")      # "mouse" (right-drag) or "keys" (arrow keys)
        self.gains = {"mouse": float(self.h.get("turn_gain_mouse", 300)),   # pixels per 1.0 of screen width
                      "keys": float(self.h.get("turn_gain", 0.8))}         # seconds per 1.0 of screen width
        self.flip = False          # True if turning goes the other way
        self.dir_locked = False    # direction confirmed by a turn that worked
        self.wrong = self.still = self.good = self.still_spin = 0
        self.turns = 0             # turns spent on the current target
        self.reach_h = float(self.h.get("reach_bar_width", 0.09))  # bar width (of window width) when in range
        self.reach_max = float(self.h.get("reach_bar_width_max", 0.3))
        self.hits = []             # bar sizes at which mining actually reached
        self.walk_rate = None      # how fast 1/bar-width shrinks per second of walking (learned)
        self.walk_ref = None
        self.misses = 0
        self.calibrated, self.cal_fail = False, 0
        self.cal_amt = {"mouse": 20.0, "keys": 0.06}   # test-turn size, adapted until readings are clean
        self.static = set()        # bar positions that never move when the camera turns (HUD etc.)
        self.spins = 0
        self.steps = 0                                       # approach steps on the current target
        self.last = None                                     # last target we were going for

    # ---- primitives (swapped out in tests)
    def win(self):
        return roblox_rect()

    def look(self, need_hp=False):
        """Targets on screen, found by their health bars (fast and robust against the red glow).
        Dicts: x (offset from screen center, -0.5..0.5), y (fraction of height), h (bar width as a fraction
        of window width - bigger = closer), hp (read from the label above the bar when need_hp).
        Falls back to reading name/HP labels with OCR when no bars are found."""
        wx, wy, ww, wh = self.win()
        region = frac_region(self.h["scan_region_frac"])
        img = grab(region)
        ex = []
        if APP_RECT["r"]:
            a = APP_RECT["r"]
            ex.append((a[0] - region[0], a[1] - region[1], a[2] - region[0], a[3] - region[1]))
        out = []
        for x0, y0, x1, y1 in find_healthbars(img, exclude=ex):
            sx0, sx1, sy = x0 + region[0], x1 + region[0], (y0 + y1) / 2 + region[1]
            t = dict(name=self.h["targets"][0], raw="", hp=None, x=((sx0 + sx1) / 2 - wx) / ww - 0.5,
                     y=(sy - wy) / wh, h=(sx1 - sx0) / ww, bar=(sx0, y0 + region[1], sx1, y1 + region[1]))
            out.append(t)
        if out and (need_hp or self.h.get("require_name")):
            for t in out:
                self.read_label(t)
            if self.h.get("require_name"):
                out = [t for t in out if not t["raw"] or self.is_target(t["raw"])]
        if self.static:
            out = [t for t in out if self.bar_key(t) not in self.static
                   and not any(abs(t["x"] - k[0]) < 0.01 and abs(t["y"] - k[1]) < 0.01 for k in self.static)]
        if out or not self.h.get("ocr_fallback", True):
            return out
        for l in self.m.rocks.labels(self.h["scan_region_frac"], scale=2.0):
            if not self.is_target(l["raw"]) and not self.is_target(l["name"]):
                continue
            b = l["box"]
            out.append(dict(l, x=((b[0] + b[2]) / 2 - wx) / ww - 0.5, y=((b[1] + b[3]) / 2 - wy) / wh,
                            h=(b[2] - b[0]) / ww * 0.8))
        return out

    def read_label(self, t):
        """OCR just the small strip above a bar: '<name> <hp> HP'."""
        x0, y0, x1, y1 = t["bar"]
        th = max(2, y1 - y0 + 1)
        pad = int((x1 - x0) * 0.25)
        region = [int(x0 - pad), int(y0 - th * 8 - 4), int(x1 - x0 + 2 * pad), int(th * 8 + 3)]
        try:
            words = Screen(region, scale=3.0).words()
        except Exception:
            return
        text = " ".join(w for w, _ in sorted(words, key=lambda wb: wb[1][0]))
        t["raw"] = text
        m = re.search(r"([\dOoIl,\.]{2,})\s*HP", text, re.I)
        if m:
            t["hp"] = parse_hp(m.group(1))

    def find_anchor(self):
        wx, wy, ww, wh = self.win()
        sc = Screen(frac_region(self.h["scan_region_frac"]), scale=1.4)
        a = norm_name(self.h.get("anchor", ""))
        for t, b, _ in sc.lines:
            if a and (a[:8] in norm_name(t)):
                return dict(x=((b[0] + b[2]) / 2 - wx) / ww - 0.5, h=(b[3] - b[1]) / wh)
        return None

    def hold(self, key, secs):
        pdi.keyDown(key); self.m.held_keys.add(key)
        ok = self.m.wait(secs)
        pdi.keyUp(key); self.m.held_keys.discard(key)
        return ok

    def swing(self, secs):
        park_cursor()
        pdi.mouseDown(); self.m.mouse_down = True
        ok = self.m.wait(secs)
        pdi.mouseUp(); self.m.mouse_down = False
        return ok

    def ore_time(self):
        return self.m.stats.last_ore_time

    def view_sig(self):
        """Tiny grayscale thumbnail of the view, to tell whether a spin actually turned the camera."""
        img = grab(frac_region(self.h["scan_region_frac"]))
        return cv2.resize(cv2.cvtColor(img, cv2.COLOR_BGR2GRAY), (64, 36), interpolation=cv2.INTER_AREA).astype(np.int16)

    def view_changed(self, a, b):
        return float(np.mean(np.abs(a - b))) > self.h.get("spin_change_threshold", 6.0)

    def now(self):
        return time.monotonic()

    # ---- helpers
    def is_target(self, name):
        n = norm_name(name)
        return bool(n) and any(t in n or (len(n) >= 6 and n in t) or same_name(name, t) for t in self.targets)

    def pick(self, labs):
        if self.last is not None:  # stick with the one we were going for (same label size), if still around
            ref = self.last
            near = min(labs, key=lambda l: abs(l["h"] - ref["h"]) / max(ref["h"], 1e-3) + abs(l["x"] - ref["x"]))
            if abs(near["h"] - ref["h"]) <= 0.35 * max(ref["h"], 1e-3):
                return near
        # in Roblox bars barely change size with distance, but closer rocks' bars sit lower on screen
        return max(labs, key=lambda l: l["y"] - 0.3 * abs(l["x"]))

    def rotate(self, units):
        """Turn the camera: + = view turns right. Mouse: right-drag by `units` pixels (raw mouse movement,
        which is what Roblox's camera reads). Keys: hold the arrow key for `units` seconds."""
        if self.method == "mouse":
            px, step = int(round(units)), 12
            park_cursor()
            if sys.platform == "win32":
                u = ctypes.windll.user32
                u.mouse_event(0x0008, 0, 0, 0, 0)  # right button down
                time.sleep(0.03)
                left = px
                while left:
                    d = max(-step, min(step, left))
                    u.mouse_event(0x0001, d, 0, 0, 0)  # relative move
                    left -= d
                    time.sleep(0.008)
                time.sleep(0.03)
                u.mouse_event(0x0010, 0, 0, 0, 0)  # right button up
            return self.m.wait(0.05)
        return self.hold(self.h["turn_right"] if units > 0 else self.h["turn_left"], abs(units))

    @staticmethod
    def est_shift(before, after, expect):
        """How far everything moved sideways between two looks. A camera turn shifts every bar by about the
        same amount, so the shift that lines up the most before/after pairs wins (ties: closest to the
        expected size). Works even when all crystals look alike."""
        same = lambda a, b: abs(b["h"] - a["h"]) <= 0.35 * max(a["h"], 1e-3)
        best = None
        for a in before:
            for b in after:
                if not same(a, b):
                    continue
                d = b["x"] - a["x"]
                if abs(d) < 0.004:
                    continue  # didn't move at all: a HUD element or the like, not something in the world
                votes = sum(1 for a2 in before
                            if any(same(a2, b2) and abs((b2["x"] - a2["x"]) - d) < 0.03 for b2 in after))
                key = (votes, -abs(abs(d) - abs(expect)))
                if best is None or key > best[0]:
                    best = (key, d)
        return None if best is None else best[1]

    def turn(self, x, before=None):
        """Turn so the target (now at screen offset x) moves to the center. Calibrates the amount per turn,
        learns the direction (only after two consistent readings), and switches between mouse and
        arrow-key turning if the camera doesn't move at all. Returns the target's new offset."""
        gain = self.gains[self.method]
        lo, hi = (3, 500) if self.method == "mouse" else (0.03, 0.6)
        amount = min(hi, max(lo, gain * abs(x)))
        sign = 1 if (x > 0) != self.flip else -1
        if not self.rotate(sign * amount):
            return None
        self.m.wait(0.2)
        after = self.look()
        if not after:
            return None
        if not before:
            before = [dict(self.last, x=x)] if self.last else []
        moved = self.est_shift(before, after, x) if before else None
        if moved is None:
            return None
        self.note_static(before, after, moved)
        new = x + moved
        if abs(moved) < max(0.01, 0.25 * abs(x)):  # (almost) no movement: maybe this turning method does nothing
            self.still += 1
            if self.still >= 3:
                other = "keys" if self.method == "mouse" else "mouse"
                log(f"  hunt: camera didn't move with {self.method} turning - switching to {other}")
                self.method, self.still = other, 0
                self.flip, self.dir_locked, self.wrong, self.good = False, False, 0, 0  # learn direction afresh
                self.calibrated = False
            return new
        self.still = 0
        if moved * x > 0:  # moved away from center: we're turning the wrong way
            self.wrong += 1
            self.good = 0
            if self.wrong >= (4 if self.dir_locked else 2):
                self.flip, self.wrong, self.dir_locked = not self.flip, 0, False
                log("  hunt: camera turns the other way - flipping direction")
            return new
        self.wrong = 0
        self.good += 1
        if self.good >= 2:
            self.dir_locked = True
        ratio = max(0.5, min(1.5, abs(x) / abs(moved)))
        glo, ghi = self.gain_limits()
        self.gains[self.method] = max(glo, min(ghi, gain * (0.5 + 0.5 * ratio)))
        if self.last:
            self.last = dict(self.last, x=new)
        return new

    # ---- one decision; returns False when the macro should stop
    def step(self):
        if not self.m.running.is_set():
            return False
        labs = self.look()
        if not labs:
            return self.search()
        self.spins = 0
        if not self.calibrated:
            return self.calibrate(labs)
        t = self.pick(labs)
        if self.last is None or abs(t["h"] - self.last["h"]) > 0.6 * max(self.last["h"], 1e-3):
            self.steps = self.turns = 0
            self.walk_ref = None
        else:
            self.learn_walk(t)
        self.last = t
        self.m.stats.see_rock(t["name"], t["hp"])
        if abs(t["x"]) > self.h["center_tolerance"]:
            self.turns += 1
            if self.turns <= 10:
                self.turn(t["x"], labs)
                return True
            if abs(t["x"]) > 0.15:  # can't line it up - try a different one
                log(f"  hunt: couldn't line up this {t['name']} after 10 turns - trying another")
                self.last, self.turns = None, 0
                return self.rotate((1 if not self.flip else -1) * (60 if self.method == "mouse" else 0.2))
            # roughly ahead: walk anyway
        if self.probe(t):
            return self.mine(t)
        return self.approach(t)

    @staticmethod
    def bar_key(t):
        return (round(t["x"], 2), round(t["y"], 2))

    def note_static(self, before, after, shift):
        """After a turn that moved the view, bars that stayed exactly put aren't in the world: ignore them."""
        if shift is None or abs(shift) < 0.02:
            return
        for a in before:
            if any(abs(b["x"] - a["x"]) < 0.004 and abs(b["y"] - a["y"]) < 0.004 for b in after):
                if self.bar_key(a) not in self.static:
                    self.static.add(self.bar_key(a))
                    log(f"  hunt: ignoring a bar that doesn't move with the camera (at {a['x']:+.2f}, {a['y']:.2f})")

    def calibrate(self, before):
        """Two small, deliberate turns, measuring how far all the bars shift each time. If both agree, that
        gives the turn strength and direction for this camera/sensitivity before any real turning (small
        turns can't overshoot; two readings guard against a bar sliding out of view mid-measurement)."""
        amt = self.cal_amt[self.method]
        shifts = []
        for _ in range(2):
            if not self.rotate(amt):
                return False
            self.m.wait(0.2)
            after = self.look()
            shift = self.est_shift(before, after, 0) if (before and after) else None
            if shift is not None and abs(shift) >= 0.004:
                shifts.append(shift)
                self.note_static(before, after, shift)
            before = after
        ok = (len(shifts) == 2 and (shifts[0] > 0) == (shifts[1] > 0)
              and 0.6 <= abs(shifts[0]) / abs(shifts[1]) <= 1.6)
        if ok:  # readings agree - but only trust a medium-sized movement
            mean = (abs(shifts[0]) + abs(shifts[1])) / 2
            if mean < 0.025:
                self.cal_amt[self.method] *= 2      # too small to measure reliably: test with a bigger turn
                ok = False
            elif mean > 0.18:
                self.cal_amt[self.method] /= 2      # so big that bars could swap places: smaller turn
                ok = False
        if not ok:
            self.cal_fail += 1
            if self.cal_fail >= 3 and not shifts:
                other = "keys" if self.method == "mouse" else "mouse"
                log(f"  hunt: calibration turns didn't move the view with {self.method} - trying {other}")
                self.method, self.cal_fail = other, 0
            elif self.cal_fail >= 8:  # can't get two matching readings: carry on and learn while turning
                self.calibrated, self.cal_fail = True, 0
                log("  hunt: couldn't calibrate cleanly - learning while turning")
            return True
        mean = (abs(shifts[0]) + abs(shifts[1])) / 2
        lo, hi = self.gain_limits()
        self.gains[self.method] = max(lo, min(hi, amt / mean))
        self.flip = shifts[0] > 0      # turning "right" should move things left on screen
        self.dir_locked, self.calibrated, self.cal_fail = True, True, 0
        log(f"  hunt: calibrated {self.method} turning ({self.gains[self.method]:.0f}"
            f"{' px' if self.method == 'mouse' else ' s'} per screen width{', reversed' if self.flip else ''})")
        return True

    def gain_limits(self):
        """Believable turn strengths: pixels (mouse) or seconds (arrow keys) per screen width."""
        return (25, 6000) if self.method == "mouse" else (0.08, 6.0)

    def probe(self, t):
        """Stand still and swing briefly. In range if the target's health bar got shorter (exact pixel
        comparison: same spot, same distance), its HP number dropped, or an ore popped."""
        before = self.ore_time()
        if t.get("bar") is not None and t["hp"] is None and self.h.get("read_hp", True):
            self.read_label(t)
        if not self.swing(self.h["probe_seconds"]):
            return False
        if self.ore_time() > before:
            return True
        labs = self.look(need_hp=bool(t["hp"]))
        now = self.same_bar(t, labs)
        if now is None:
            return False
        shrank = t.get("bar") is not None and now.get("bar") is not None and \
            (t["bar"][2] - t["bar"][0]) - (now["bar"][2] - now["bar"][0]) >= max(2, 0.02 * (t["bar"][2] - t["bar"][0]))
        return bool(shrank or real_drop(t["hp"], now["hp"]))

    @staticmethod
    def same_bar(t, labs):
        """The bar in `labs` that's the same as t, when nothing moved (left edge stays put as it shrinks)."""
        if not labs:
            return None
        if t.get("bar") is not None:
            cand = [l for l in labs if l.get("bar") is not None
                    and abs(l["bar"][0] - t["bar"][0]) <= 4 and abs(l["bar"][1] - t["bar"][1]) <= 4]
            if cand:
                return cand[0]
        near = min(labs, key=lambda l: abs(l["x"] - t["x"]) + abs(l["y"] - t["y"]))
        return near if abs(near["x"] - t["x"]) < 0.04 and abs(near["y"] - t["y"]) < 0.04 else None

    def approach(self, t):
        """Short, fixed steps toward the target (bar size barely changes with distance in Roblox, so it
        can't be used to plan long walks); after each step the next probe swing tells if it's in reach."""
        self.steps += 1
        if self.steps > self.h["max_steps_per_target"]:
            log(f"  hunt: can't reach this {t['name']} - jumping/strafing and trying another")
            self.unstick()
            self.steps, self.last = 0, None
            return True
        return self.hold(self.h["walk_key"], self.h.get("walk_step", 0.3))

    def learn_walk(self, t):
        """Update the walking rate from the last step, if we're still looking at the same target."""
        if not self.walk_ref:
            return
        h0, secs = self.walk_ref
        self.walk_ref = None
        d = 1 / max(h0, 1e-3) - 1 / max(t["h"], 1e-3)
        if d > 0 and secs > 0:
            rate = d / secs
            self.walk_rate = rate if not self.walk_rate else 0.6 * self.walk_rate + 0.4 * rate

    def unstick(self):
        side = random.choice(("a", "d"))
        pdi.keyDown(self.h["walk_key"]); pdi.press("space")
        self.hold(side, 0.5)
        pdi.keyUp(self.h["walk_key"])
        self.m.wait(0.2)

    def mine(self, t):
        log(f"  hunt: mining {t['name']}" + (f" ({t['hp']:,} HP)" if t["hp"] else ""))
        hp, hp_t = t["hp"], self.now()
        bar_w = (t["bar"][2] - t["bar"][0]) if t.get("bar") is not None else None
        while self.m.running.is_set():
            if not self.swing(self.cfg["mining"]["hold_seconds"]):
                return False
            labs = self.look(need_hp=True)
            cur = min(labs, key=lambda l: abs(l["x"] - t["x"]), default=None) if labs else None
            if cur is None or abs(cur["x"] - t["x"]) > 0.2:
                log(f"  hunt: {t['name']} done")
                self.last, self.steps = None, 0
                return True
            w = (cur["bar"][2] - cur["bar"][0]) if cur.get("bar") is not None else None
            if (cur["hp"] and (hp is None or real_drop(hp, cur["hp"]))) or \
                    (w is not None and (bar_w is None or w < bar_w - 1)):
                hp, hp_t = cur["hp"] or hp, self.now()
                bar_w = w if w is not None else bar_w
            elif self.now() - hp_t > self.h["mine_stall_seconds"]:
                log(f"  hunt: {t['name']} HP stopped dropping - moving closer")
                return True
            t = cur
            self.m.stats.see_rock(cur["name"], cur["hp"])
            if abs(cur["x"]) > self.h["center_tolerance"] * 2.5:
                self.turn(cur["x"], labs)
        return False

    def search(self):
        self.last, self.walk_ref = None, None
        self.spins += 1
        if self.spins <= self.h["spins_before_anchor"]:
            before = self.view_sig()
            # spin about 60% of the view each time, using the calibrated turn amount
            g = self.gains[self.method]
            amt = min(500, max(15, g * 0.6)) if self.method == "mouse" else min(0.6, max(0.08, g * 0.6))
            ok = self.rotate((1 if not self.flip else -1) * amt)
            if self.view_changed(before, self.view_sig()):
                self.still_spin = 0
            else:
                self.still_spin += 1
                if self.still_spin >= 3:
                    other = "keys" if self.method == "mouse" else "mouse"
                    log(f"  hunt: the view didn't change when spinning with {self.method} - switching to {other}")
                    self.method, self.still_spin = other, 0
                    self.flip, self.dir_locked, self.wrong, self.good = False, False, 0, 0
                    self.calibrated = False
            return ok
        self.spins = 0
        a = self.find_anchor()
        if not a:
            log("  hunt: no targets or anchor in view - walking forward a bit")
            return self.hold(self.h["walk_key"], 1.0)
        log(f"  hunt: nothing in view - heading back toward {self.h['anchor']}")
        for _ in range(10):
            if abs(a["x"]) > self.h["center_tolerance"] * 1.5:
                g = self.gains[self.method]
                amt = min(500, max(3, g * abs(a["x"]))) if self.method == "mouse" else min(0.6, max(0.03, g * abs(a["x"])))
                self.rotate((1 if (a["x"] > 0) != self.flip else -1) * amt)
            elif a["h"] >= self.h["anchor_arrive_h"]:
                break
            else:
                self.hold(self.h["walk_key"], 0.6)
            if self.look():
                break  # a target came into view on the way
            a = self.find_anchor()
            if not a:
                break
        return True


# ================================================================ stats / alerts
class Stats:
    def __init__(self):
        self.cfg = None
        self.counts = Counter()
        self.sold = Counter()
        self.hour_counts = Counter()
        self.hour_sold = Counter()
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
            self.hour_counts[ore] += n
            if getattr(self, "period_hook", None) is not None:
                self.period_hook[ore] += n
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
        NOTIFY.cfg = self.cfg
        if n:
            NOTIFY.rare(ore, n)
        else:
            NOTIFY.error(ore)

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
EQUIPPED_ONCE = {"done": False}


def _fold(w):
    return re.sub(r"[^a-z]", "", w.lower())


def pickaxe_state(log_it=False):
    """Is the pickaxe in hand? The equipped hotbar slot is drawn bigger (with a full outline), so its
    'Pickaxe' label is ~15-20% wider than normal. Compare its width with the 'Weapon' label next to it:
    about 0.94x when not equipped, about 1.12x when equipped.
    Returns True / False, or None when the hotbar labels can't be read."""
    x0, y0, _w, _h = roblox_rect(); x1, y1 = x0 + _w, y0 + _h
    region = [x0, int(y0 + (y1 - y0) * 0.70), x1 - x0, int((y1 - y0) * 0.30)]
    try:
        sc = Screen(region, scale=2.0)
    except Exception as e:
        if log_it:
            log(f"  pickaxe check failed: {e}")
        return None
    pick = [b for w, b in sc.words() if _fold(w).startswith(("pick", "plck", "pickax"))]
    weap = [b for w, b in sc.words() if _fold(w).startswith(("weap", "wcap", "weab"))]
    if not pick or not weap:
        if log_it:
            log(f"  pickaxe check: couldn't read the hotbar labels (saw: {', '.join(w for w, _ in sc.words()[:12]) or 'nothing'})")
        return None
    pb = min(pick, key=lambda b: -b[1])   # lowest one = the hotbar
    wb = min(weap, key=lambda b: abs(b[1] - pb[1]))
    ratio = (pb[2] - pb[0]) / max(1, wb[2] - wb[0])
    state = ratio > 1.03
    if log_it:
        log(f"  pickaxe check: label width ratio {ratio:.2f} -> {'EQUIPPED' if state else 'not equipped'}")
    return state


class Macro:
    def __init__(self, cfg, db, stats):
        self.cfg, self.db, self.stats = cfg, db, stats
        stats.cfg = cfg
        NOTIFY.cfg = cfg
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
    def settled(self, sc, key, tries=5):
        """Menus slide/zoom in: wait until *key(screen)* (a box or point) stops moving, return that screen."""
        last = key(sc)
        for _ in range(tries):
            if not self.wait(0.3):
                return sc
            nxt = Screen()
            k = key(nxt)
            if k is not None and last is not None and all(abs(a - b) <= 3 for a, b in zip(k, last)):
                return nxt
            sc, last = nxt, k
        return sc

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
        """Pause the screen watchers, run one sell, and never let an error crash the macro."""
        self.detector.paused.set()
        self.rocks.paused.set()
        alt = self.cfg.get("alternate", {})
        sl_key = ""
        self.release_all()   # let go of the mouse / spin key before touching menus
        self.wait(0.2)
        if shiftlock_on():   # Shift Lock pins the cursor in the middle - menus can't be clicked like that
            for k in [alt.get("shiftlock_key", "")] if alt.get("shiftlock_key") else ["ctrl", "shift"]:
                pdi.press(k)
                self.wait(0.35)
                if not shiftlock_on():
                    sl_key = k
                    alt["shiftlock_key"] = k
                    log(f"  Shift Lock off for selling ('{k}').")
                    break
                pdi.press(k)
                self.wait(0.2)
            else:
                log("  Couldn't turn Shift Lock off - the sell clicks may miss.")
        try:
            return self._sell()
        except Exception as e:
            self.fail(f"Sell failed: {e} - closing the menus and going back to mining.")
            try:
                self.close_menus()
            except Exception:
                pass
            return 0
        finally:
            if sl_key:
                self.wait(0.3)
                if ensure_shiftlock([sl_key], lambda t: self.wait(t)) is None:
                    log("  Couldn't turn Shift Lock back on after selling.")
                else:
                    log("  Shift Lock back on.")
            self.detector.paused.clear()
            if self.cfg["mining"].get("mode", "stand") != "hunt":
                self.rocks.paused.clear()

    def _sell(self):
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
                self.fail(f"Inventory didn't open (pressed '{s['inventory_key']}'). Skipping this sell.")
                return 0

        # 2) SELL button -> Sell Items window
        if not sell_open(sc):
            def sell_btn_box(x):
                b = sorted(x.find_words("SELL"), key=lambda b: b[1]) or sorted(x.find_words("CRAFT"), key=lambda b: b[1])
                return b[0] if b else None
            sc = self.settled(sc, sell_btn_box)   # don't click while the inventory is still animating in
            btn = sorted(sc.find_words("SELL"), key=lambda b: b[1])
            craft = sorted(sc.find_words("CRAFT"), key=lambda b: b[1])
            if btn:
                target = center(btn[0])
            elif craft:  # SELL sits just left of CRAFT
                b = craft[0]
                target = (int(center(b)[0] - 2.0 * (b[2] - b[0])), center(b)[1])
            else:
                self.fail("Couldn't find the SELL button in the inventory.")
                self.close_menus()
                return 0
            for attempt in range(3):
                roblox_click(*target)
                sc = self.ui_wait_for(sell_open, timeout=3)
                if sc:
                    break
                log("Sell window didn't open yet - clicking SELL again.")
            if not sc:
                self.fail("Sell window didn't open after 3 tries.")
                self.close_menus()
                return 0

        # 3) Ores tab. The tabs are icons with item counts under the "Sell Items" title:
        #    [chest 276] = everything, [crystal 55] = ores. Click the 2nd count (or an "ORES" label).
        def title_box(x):
            t = [b for t_, b, _ in x.lines if "ellitem" in re.sub(r"[^a-z]", "", t_.lower())]
            return t[0] if t else None
        sc = self.settled(sc, title_box)   # the Sell window zooms in - let it finish first
        # Ores tab: fixed spot on the screen (fraction of the Roblox window), set in Settings > Selling
        x0, y0, _w, _h = roblox_rect(); x1, y1 = x0 + _w, y0 + _h
        fx, fy = s.get("ores_tab_x", 0.311), s.get("ores_tab_y", 0.275)
        roblox_click(int(x0 + fx * (x1 - x0)), int(y0 + fy * (y1 - y0)))
        if not self.wait(s["step_delay"]):
            return 0
        log(f"  Clicked the Ores tab at ({fx:.3f}, {fy:.3f}) of the window.")

        # 4) work out where the item grid is: below the RARITY row, above the "Hover over..." hint
        sc = Screen()
        win = sc.region
        rarity = sc.find_line("RARITY") or sc.find_line("Uncommon") or sc.find_line("Common")
        hover = sc.find_line("Hover over") or sc.find_line("Picked items")
        top = int(max(b[3] for _, b in rarity) + 4) if rarity else int(win[1] + win[3] * 0.33)
        bottom = int(min(b[1] for _, b in hover) - 2) if hover else int(win[1] + win[3] * 0.69)
        if bottom - top < 80:
            self.fail("Couldn't locate the item grid in the Sell window.")
            self.close_menus()
            return 0
        grid = [win[0], top, win[2], bottom - top]
        gx, gy = win[0] + win[2] // 2, top + (bottom - top) // 2

        # scroll to the very top first
        wheel_over(gx, gy, s.get("scroll_to_top_ticks", 25))
        if not self.wait(0.5):
            return 0

        # 5) page through the grid, clicking every tile whose name is on the sell list.
        #    Clicking a selected tile UNselects it, so after every click read the game's "N stacks"
        #    counter: if it went down, that tile was already picked - click it again to re-pick it.
        stacks_region = None
        st_words = [b for w, b in Screen().words() if re.fullmatch(r"stacks?\W*", w, re.I)]
        if st_words:
            b = max(st_words, key=lambda b: b[1])
            h = max(8, b[3] - b[1])
            stacks_region = [int(b[0] - 5 * h), int(b[1] - 0.7 * h), int(12 * h), int(2.4 * h)]

        def read_stacks():
            if not stacks_region:
                return None
            try:
                m_ = re.search(r"(\d+)\s*stacks?", " ".join(Screen(stacks_region, scale=2.5).dump()), re.I)
            except Exception:
                return None
            return int(m_.group(1)) if m_ else None
        n_sel = read_stacks()
        if stacks_region is None:
            log("  (couldn't find the 'stacks' counter - can't double-check clicks)")
        wanted_set, picked, last_sig, retried = set(wanted), [], None, False
        clicked = []          # (ore, x, content_y) of every tile clicked - content_y = y + scroll offset
        seen = []             # tiles found already picked (re-picked, not new)
        offset, prev_labels = 0.0, None
        for page in range(1, s.get("max_pages", 40) + 1):
            if not self.running.is_set():
                return 0
            labels = grid_labels(Screen(grid, scale=2.0))
            sig = tuple(sorted(norm_name(t) for t, _ in labels))
            if sig == last_sig:
                if not retried:  # maybe the wheel didn't register - nudge once more before giving up
                    retried = True
                    wheel_over(gx, gy, -s.get("scroll_ticks", 2) - 1)
                    if not self.wait(s.get("scroll_delay", 0.45) + 0.3):
                        return 0
                    continue
                log(f"  page {page}: list didn't move when scrolled - reached the end")
                break
            if prev_labels is not None:
                shift = scroll_shift(prev_labels, labels, bottom - top)
                if shift < 4:   # same tiles in the same place (OCR text can differ a little) = didn't move
                    if not retried:
                        retried = True
                        wheel_over(gx, gy, -s.get("scroll_ticks", 2) - 1)
                        if not self.wait(s.get("scroll_delay", 0.45) + 0.3):
                            return 0
                        continue
                    log(f"  page {page}: list didn't move when scrolled - reached the end")
                    break
                offset += shift
            retried = False
            last_sig = sig
            prev_labels = labels
            new_picks = []
            for t, bx in sorted(labels, key=lambda tb: (round(tb[1][1] / 20), tb[1][0])):
                h = min(bx[3] - bx[1], win[3] * 0.016)  # label height (capped against loose OCR boxes)
                cx, cy = center(bx)[0], int(bx[3] + 2.0 * h)  # tile icon sits just under its name
                if cy > bottom - 4:
                    continue  # icon not on screen yet; it will be after the next scroll
                ore = self.matcher.best(t)
                if ore not in wanted_set:
                    continue
                # the same ore can have several tiles (one per rarity) - click each tile once
                if any(o == ore and abs(x - cx) < 2 * h and abs(y - (cy + offset)) < 3 * h for o, x, y in clicked + seen):
                    continue
                roblox_click(cx, cy)
                if not self.wait(s["click_delay"]):
                    return 0
                now_sel = read_stacks()
                if now_sel is not None and n_sel is not None and now_sel < n_sel:
                    roblox_click(cx, cy)   # it was already picked and we just unpicked it - pick it again
                    if not self.wait(s["click_delay"]):
                        return 0
                    now_sel = read_stacks()
                    seen.append((ore, cx, cy + offset))   # remember where it is, but it's not a new tile
                    n_sel = now_sel if now_sel is not None else n_sel
                    continue   # not a new tile
                n_sel = now_sel if now_sel is not None else n_sel
                clicked.append((ore, cx, cy + offset))
                if ore not in picked:
                    picked.append(ore)
                new_picks.append(ore)
                if not self.wait(s["click_delay"]):
                    return 0
            log(f"  page {page}: read {len(labels)} labels, picked {', '.join(new_picks) or 'none'}")
            wheel_over(gx, gy, -s.get("scroll_ticks", 2))
            if not self.wait(s.get("scroll_delay", 0.45)):
                return 0

        sc = Screen()
        text = " ".join(sc.dump())
        stacks = re.search(r"(\d+)\s*stacks?", text, re.I)
        n_stacks = int(stacks.group(1)) if stacks else None
        log(f"Picked {len(clicked)} tiles ({len(picked)} ore types): {', '.join(picked) or 'nothing'}"
            + (f" - game shows {n_stacks} stacks selected" if n_stacks is not None else ""))
        if picked and n_stacks == 0 and not self.dry_run:
            log("  The game shows nothing selected - skipping Sell this time.")
            self.close_menus()
            return 0

        # 6) Sell -> "HEY! Do you want to sell these items for ...?" -> YES
        if picked and self.dry_run:
            clear = sc.find_words("Clear")
            if clear:
                roblox_click(*center(clear[0]))  # undo the selection
                self.wait(0.4)
        elif picked:
            sell_btn = [b for w, b in sc.words() if w.lower() == "sell"]
            if not sell_btn:
                self.fail("Couldn't find the Sell button.")
            else:
                btn = max(sell_btn, key=lambda b: (b[1], b[0]))   # the big button, bottom right
                conf = None
                for attempt in range(2):
                    roblox_click(*center(btn))
                    conf = self.ui_wait_for(lambda x: confirm_yes(x) is not None, timeout=3)
                    if conf:
                        break
                    log("  No YES/NO after clicking Sell - clicking it again.")
                if not conf:
                    self.fail("The sell confirmation (YES/NO) didn't appear - nothing was sold.")
                else:
                    roblox_click(*confirm_yes(conf))
                    gone = self.ui_wait_for(lambda x: confirm_yes(x) is None, timeout=4)
                    log("Sold." if gone else "Clicked YES, but the confirmation is still showing.")
                    RUN["sells"] += 1
                    RUN["tiles_sold"] += len(clicked)
                    for o, _, _ in clicked:
                        self.stats.sold[o] += 1
                        self.stats.hour_sold[o] += 1
        self.close_menus()
        return len(clicked)

    def fail(self, message):
        """Log a problem and send it to Discord with a screenshot of what's on screen right now."""
        log(message)
        NOTIFY.error(message)

    def equip(self):
        """Equip the pickaxe once per app session. The hotbar key toggles it, so pressing it again
        (e.g. after a sell) would unequip it."""
        k = self.cfg["mining"].get("equip_key")
        if not k:
            return
        state = pickaxe_state()
        if state is True:
            EQUIPPED_ONCE["done"] = True
            return
        if state is None:   # can't see the hotbar: fall back to equipping once per session
            if not EQUIPPED_ONCE["done"]:
                pdi.press(k)
                EQUIPPED_ONCE["done"] = True
                self.wait(0.4)
            return
        log("Pickaxe isn't equipped - equipping it.")
        pdi.press(k)
        EQUIPPED_ONCE["done"] = True
        self.wait(0.6)
        if pickaxe_state() is False:
            log("  Still not equipped - pressing it once more.")
            pdi.press(k)
            self.wait(0.6)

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
        last_pick_check = time.monotonic()
        last_summary = last_hourly = last_status = time.monotonic()
        status_counts = Counter()
        self.stats.period_hook = status_counts
        now = time.monotonic()
        self.stats.last_ore_time = self.stats.rock_seen = self.stats.hp_changed = now
        selected = set(self.cfg.get("rocks_selected", []))
        warned_rock, label_warned = None, False
        loop_start = time.monotonic()
        self.stats.rock, self.stats.rock_hp = None, None  # label checks start once a label is read
        hunting = m.get("mode", "stand") == "hunt"
        alternating = m.get("mode", "stand") == "alternate"
        alt = self.cfg.get("alternate", {})
        sl_keys = [k for k in [alt.get("shiftlock_key", "")] if k] or ["shift", "ctrl"]
        spin_key = alt.get("spin_key", "right") or "right"
        last_sl_check = time.monotonic()
        if alternating:
            k = ensure_shiftlock(sl_keys, lambda t: self.wait(t))
            if k is None:
                self.fail("Spin mode needs Shift Lock, and it couldn't be turned on. Turn it on in Roblox "
                          "(Esc > Settings > Shift Lock Switch) or set 'Shift Lock key' in Settings > Mining.")
                return
            if k:
                sl_keys = [k]
                alt["shiftlock_key"] = k
            log(f"Spin mode: Shift Lock on, holding '{spin_key}' and the mouse to spin and mine all around.")
        hunter = Hunter(self) if hunting else None
        if hunting:
            self.rocks.paused.set()  # the hunter reads rock labels itself
            log(f"Hunt mode: looking for {', '.join(self.cfg['hunt']['targets'])}.")
        self.equip()
        while self.running.is_set() and not self.dead.is_set():
            if hunting:
                if not hunter.step():
                    break
            elif alternating:
                # spin: Shift Lock on, turn key + left mouse held the whole time (re-pressed after a sell)
                if time.monotonic() - last_sl_check > 15:
                    last_sl_check = time.monotonic()
                    if not shiftlock_on() and self.wait(0.5) and not shiftlock_on():
                        self.release_all()
                        log("  Shift Lock went off - turning it back on.")
                        k = ensure_shiftlock(sl_keys, lambda t: self.wait(t))
                        if k is None:
                            self.fail("Shift Lock is off and couldn't be turned back on - resetting.")
                            break
                if spin_key not in self.held_keys:
                    pdi.keyDown(spin_key)
                    self.held_keys.add(spin_key)
                if not self.mouse_down:
                    pdi.mouseDown(); self.mouse_down = True
                if not self.wait(1.0):
                    break
            else:
                park_cursor()
                pdi.mouseDown(); self.mouse_down = True
                ok = self.wait(m["hold_seconds"])
                pdi.mouseUp(); self.mouse_down = False
                if not ok or not self.wait(m["release_seconds"]):
                    break
            now = time.monotonic()

            # --- pickaxe still in hand? (checked every ~30s; the hotbar shows which slot is held)
            if not hunting and now - last_pick_check > 30:
                last_pick_check = now
                if pickaxe_state() is False:
                    self.release_all()
                    log("Pickaxe got unequipped - re-equipping.")
                    self.equip()

            # --- selling: on the timer, or right away when the stash fills up
            full = (s.get("when_stash_full", True) and self.stats.stash_full_at > last_sell_end
                    and now - last_sell_end > 45)
            if s["enabled"] and self.sell_ores and (now >= self.next_sell or full):
                if full:
                    log("Stash full - selling now.")
                n = self.sell()
                last_sell_end = time.monotonic()
                self.next_sell = last_sell_end + s["every_minutes"] * 60
                self.stats.last_ore_time = self.stats.rock_seen = self.stats.hp_changed = last_sell_end
                empty_full_sells = empty_full_sells + 1 if (full and n == 0) else 0
                if empty_full_sells >= 2:
                    self.fail("Stash is full and nothing in it is on your sell list - stopping the macro.")
                    break
                continue

            # --- is there still a rock, and is it taking damage?
            if self.stats.rock and self.stats.rock != warned_rock and selected and self.stats.rock not in selected \
                    and self.stats.rock in self.db.drops:
                log(f"Note: you're mining {self.stats.rock}, which isn't in your selected rocks - "
                    "its ores won't be sold unless you tick it.")
                warned_rock = self.stats.rock
            if m.get("move_enabled", False) and not hunting:  # off by default: stand still and keep mining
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
            al = self.cfg.get("webhook", {})
            if now - last_status >= max(1, al.get("status_minutes", 10)) * 60:
                NOTIFY.status(self.stats, status_counts, (now - last_status) / 60)
                status_counts.clear()
                last_status = now
            if now - last_hourly >= max(5, al.get("summary_minutes", 30)) * 60:
                NOTIFY.summary(self.stats, self.stats.hour_counts, self.stats.hour_sold, (now - last_hourly) / 60)
                self.stats.hour_counts, self.stats.hour_sold = Counter(), Counter()
                last_hourly = now
        self.release_all()

    def start(self, body_fn=None):
        self.running.set()
        self.detector.start()
        self.rocks.start()

        def body():
            try:
                if body_fn:   # one-off tools (test sell etc.): run once
                    try:
                        body_fn()
                    except Exception as e:
                        self.fail(f"Macro crashed: {e}")
                        try:
                            self.close_menus()
                        except Exception:
                            pass
                    return
                # the mining loop never gives up: on any error or failed step, reset and start again
                restarts, last_restart = 0, 0.0
                while self.running.is_set() and not self.dead.is_set():
                    started = time.monotonic()
                    try:
                        self.loop()
                        if not self.running.is_set() or self.dead.is_set():
                            break   # stopped by the user (F8 / Stop)
                        why = "the loop hit a problem"
                    except Exception as e:
                        why = f"error: {e}"
                        NOTIFY.error(f"Macro error (resetting): {e}")
                    if time.monotonic() - started > 600:
                        restarts = 0   # it had been running fine for a while
                    restarts += 1
                    RUN["resets"] += 1
                    RUN["last_reset"] = f"{dt.datetime.now():%H:%M} ({why[:80]})"
                    pause = min(60, 5 * restarts)
                    log(f"Resetting after {why} - restarting in {pause}s (reset #{restarts}).")
                    try:
                        self.release_all()
                        self.close_menus()
                    except Exception:
                        pass
                    end = time.monotonic() + pause
                    while time.monotonic() < end and self.running.is_set() and not self.dead.is_set():
                        time.sleep(0.25)
                    if self.running.is_set() and not self.dead.is_set():
                        log("Restarting the macro.")
                        try:
                            focus_roblox()
                        except Exception:
                            pass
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
#   Forgite.exe / Forgite-source.zip           - current names
#   ForgeMacro.exe / ForgeMacro-source.zip     - same files under the old names, for pre-2.6 updaters
# User files (config.json, paths/, templates/, images/, logs/) are never overwritten;
# new config keys from the release are merged in.
import io
import os
import subprocess
import zipfile

UPDATE_FILES = ("forge_macro.py", "rocks.json", "requirements.txt", "README.md", "build_exe.bat", "forgite.ico")


def parse_version(v):
    return tuple(int(x) for x in re.findall(r"\d+", v)[:3]) or (0,)


def http_get(url, binary=False, timeout=20):
    req = urllib.request.Request(url, headers={"User-Agent": f"Forgite/{VERSION}",
                                               "Accept": "application/vnd.github+json"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        data = r.read()
    return data if binary else json.loads(data)


def check_for_update(repo):
    """Returns dict(tag, version, notes, assets, newer) for the latest release."""
    rel = http_get(f"https://api.github.com/repos/{repo}/releases/latest")
    tag = rel["tag_name"]
    assets = {a["name"]: a["browser_download_url"] for a in rel.get("assets", [])}
    newer = parse_version(tag) > parse_version(VERSION)
    # a just-published release has no files for a few minutes while GitHub builds the exe
    building = newer and not any(n in assets for n in ("Forgite-source.zip", "ForgeMacro-source.zip"))
    return {"tag": tag, "notes": rel.get("body") or "", "url": rel.get("html_url"),
            "assets": assets, "newer": newer and not building, "building": building}


def merge_defaults(user, defaults):
    """Add keys that exist in defaults but not in user (recursively). Never changes user values."""
    for k, v in defaults.items():
        if k not in user:
            user[k] = v
        elif isinstance(v, dict) and isinstance(user[k], dict):
            merge_defaults(user[k], v)
    return user


def clean_env():
    """Environment for starting a *separate* copy of the exe. A PyInstaller app exports _PYI_*/_MEIPASS2
    variables that point at its own temp unpack folder; a new process that inherits them tries to load
    Python from that folder, which is deleted when this one exits ("Failed to load Python DLL")."""
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith(("_PYI_", "_MEIPASS"))}
    env["PYINSTALLER_RESET_ENVIRONMENT"] = "1"
    return env


def run_bat_detached(name, body):
    """Write a .bat next to the exe and run it hidden with a clean environment; it deletes itself."""
    exe = Path(sys.executable)
    bat = exe.with_name(name)
    bat.write_text("@echo off\r\n" + body + "(goto) 2>nul & del \"%~f0\"\r\n")
    subprocess.Popen(["cmd", "/c", str(bat)], creationflags=0x08000000 | 0x00000200,  # no window, new group
                     cwd=str(exe.parent), env=clean_env(), close_fds=True)


def swap_exe_and_restart(new):
    """Replace the running exe with *new* once it's unlocked, then start it."""
    exe = Path(sys.executable)
    run_bat_detached("_update.bat",
                     "set tries=0\r\n"
                     ":retry\r\n"
                     "ping -n 2 127.0.0.1 >nul\r\n"
                     f"move /Y \"{new}\" \"{exe}\" >nul 2>&1 && goto ok\r\n"
                     "set /a tries+=1\r\n"
                     "if %tries% lss 60 goto retry\r\n"
                     "goto end\r\n"
                     ":ok\r\n"
                     "ping -n 2 127.0.0.1 >nul\r\n"
                     f"start \"\" \"{exe}\"\r\n"
                     ":end\r\n")


def pending_exe_update():
    """A <exe name>.new.exe left by an interrupted update, or None."""
    if not getattr(sys, "frozen", False):
        return None
    exe = Path(sys.executable)
    if exe.stem.endswith(".new"):  # running the leftover itself - nothing to finish
        return None
    new = exe.with_name(exe.stem + ".new.exe")
    if not new.exists():
        return None
    if new.stat().st_mtime <= exe.stat().st_mtime or new.stat().st_size < 10_000_000:
        try:  # older than (or same as) the installed exe: stale leftover
            new.unlink()
        except OSError:
            pass
        return None
    return new


def apply_update(info):
    """Downloads and installs the release. Returns a callable that restarts the app."""
    assets = info["assets"]
    src_zip = assets.get("Forgite-source.zip") or assets.get("ForgeMacro-source.zip")
    if not src_zip:
        raise RuntimeError("This release is still being built - try again in a few minutes.")
    z = zipfile.ZipFile(io.BytesIO(http_get(src_zip, binary=True)))
    names = {Path(n).name: n for n in z.namelist() if not n.endswith("/")}

    # data + new default settings apply to both exe and script installs
    (BASE / "rocks.json").write_bytes(z.read(names["rocks.json"]))
    if "config.json" in names:
        merged = merge_defaults(load_config(), json.loads(z.read(names["config.json"])))
        save_config(merged)

    if getattr(sys, "frozen", False):
        exe_url = assets.get("Forgite.exe") or assets.get("ForgeMacro.exe")
        if not exe_url:
            raise RuntimeError("This release is still being built - try again in a few minutes.")
        exe = Path(sys.executable)
        new = exe.with_name(exe.stem + ".new.exe")
        new.write_bytes(http_get(exe_url, binary=True, timeout=120))
        return lambda: swap_exe_and_restart(new)

    for fname in UPDATE_FILES:
        if fname in names and fname != "rocks.json":
            (BASE / fname).write_bytes(z.read(names[fname]))
    return lambda: subprocess.Popen([sys.executable, str(BASE / "forge_macro.py")], cwd=str(BASE), env=clean_env())


# ================================================================ theme
C = dict(bg="#14161b", card="#1c1f26", card2="#262a34", line="#323745", text="#e8eaf0",
         muted="#8b92a5", accent="#f59e0b", accent2="#fbbf24", ok="#22c55e", bad="#ef4444", warn="#f59e0b")
FONT = ("Segoe UI", 9)


_theme_imgs = []


def _png_image(draw, size=14, k=4, pad_right=7):
    """Antialiased tk image: *draw* paints on a k-times-larger BGRA canvas, which is then downscaled.
    pad_right adds transparent space after the box (gap before the checkbox label)."""
    import base64
    big = np.zeros((size * k, size * k, 4), np.uint8)
    draw(big, size * k)
    small = np.zeros((size, size + pad_right, 4), np.uint8)
    small[:, :size] = cv2.resize(big, (size, size), interpolation=cv2.INTER_AREA)
    ok, buf = cv2.imencode(".png", small)
    img = tk.PhotoImage(data=base64.b64encode(buf.tobytes()).decode())
    _theme_imgs.append(img)
    return img


def _bgra(hex_color, a=255):
    h = hex_color.lstrip("#")
    return (int(h[4:6], 16), int(h[2:4], 16), int(h[0:2], 16), a)


def _rounded(img, s, fill, border=None, r=None, inset=0):
    r = r or s // 4
    x0, y0, x1, y1 = inset, inset, s - 1 - inset, s - 1 - inset
    for col, shrink in ((border, 0), (fill, s // 14 if border else 0)):
        if col is None:
            continue
        a, b, c, d = x0 + shrink, y0 + shrink, x1 - shrink, y1 - shrink
        rr = max(1, r - shrink)
        cv2.rectangle(img, (a + rr, b), (c - rr, d), col, -1)
        cv2.rectangle(img, (a, b + rr), (c, d - rr), col, -1)
        for cx, cy in ((a + rr, b + rr), (c - rr, b + rr), (a + rr, d - rr), (c - rr, d - rr)):
            cv2.circle(img, (cx, cy), rr, col, -1, cv2.LINE_AA)


def _checkbox_images():
    def off(img, s):
        _rounded(img, s, _bgra(C["card2"]), _bgra(C["line"]))

    def hover(img, s):
        _rounded(img, s, _bgra(C["card2"]), _bgra(C["muted"]))

    def on(img, s):
        _rounded(img, s, _bgra(C["accent"]))
        pts = np.array([[s * 0.24, s * 0.52], [s * 0.42, s * 0.70], [s * 0.76, s * 0.32]], np.int32)
        cv2.polylines(img, [pts], False, _bgra("#16130a"), max(2, s // 9), cv2.LINE_AA)
    return _png_image(off), _png_image(hover), _png_image(on)


def draw_forgite(img, s):
    """Forgite logo: an amber faceted ore crystal on a dark stone, painted onto a BGRA canvas of size s."""
    P = lambda pts: np.array([[x * s, y * s] for x, y in pts], np.int32)
    cv2.fillPoly(img, [P([(.10, .78), (.30, .62), (.70, .60), (.92, .76), (.80, .92), (.22, .93)])],
                 _bgra("#3a3f4c"), cv2.LINE_AA)  # stone
    facets = [([(.50, .06), (.30, .30), (.50, .38)], "#fbbf24"), ([(.50, .06), (.70, .30), (.50, .38)], "#f59e0b"),
              ([(.30, .30), (.36, .72), (.50, .38)], "#f59e0b"), ([(.70, .30), (.64, .72), (.50, .38)], "#b45309"),
              ([(.36, .72), (.50, .84), (.64, .72), (.50, .38)], "#d97706")]
    for pts, col in facets:
        cv2.fillPoly(img, [P(pts)], _bgra(col), cv2.LINE_AA)
    cv2.fillPoly(img, [P([(.40, .16), (.47, .10), (.44, .30)])], _bgra("#fde68a"), cv2.LINE_AA)  # glint


def forgite_icon(size):
    return _png_image(draw_forgite, size=size, k=4, pad_right=0)


def apply_theme(root):
    st = ttk.Style(root)
    st.theme_use("clam")
    root.configure(bg=C["bg"])
    st.configure(".", background=C["bg"], foreground=C["text"], fieldbackground=C["card2"],
                 bordercolor=C["line"], darkcolor=C["card2"], lightcolor=C["card2"], troughcolor=C["card"],
                 focuscolor=C["card"], selectbackground=C["accent"], selectforeground="#111",
                 insertcolor=C["text"], font=FONT)
    st.configure("TFrame", background=C["card"])
    st.configure("Card.TFrame", background=C["card"])
    st.configure("Head.TFrame", background=C["card"])
    for name, bg, fg, font in (("TLabel", C["card"], C["text"], FONT),
                               ("Muted.TLabel", C["bg"], C["muted"], FONT),
                               ("Card.TLabel", C["card"], C["text"], FONT),
                               ("CardMuted.TLabel", C["card"], C["muted"], ("Segoe UI", 8)),
                               ("H.TLabel", C["card"], C["text"], ("Segoe UI Semibold", 10)),
                               ("Title.TLabel", C["card"], C["text"], ("Segoe UI Semibold", 11)),
                               ("Ver.TLabel", C["card"], C["muted"], ("Segoe UI", 8)),
                               ("Status.TLabel", C["card"], C["muted"], ("Segoe UI", 8))):
        st.configure(name, background=bg, foreground=fg, font=font)
    st.configure("Status.TLabel", padding=(10, 3))
    st.configure("TNotebook", background=C["bg"], borderwidth=0, tabmargins=(8, 6, 8, 0),
                 bordercolor=C["card"], lightcolor=C["card"], darkcolor=C["card"])
    st.configure("TNotebook.Tab", background=C["bg"], foreground=C["muted"], padding=(12, 4), borderwidth=0,
                 bordercolor=C["bg"], lightcolor=C["bg"], darkcolor=C["bg"])
    st.map("TNotebook.Tab", background=[("selected", C["card"]), ("active", C["card"])],
           foreground=[("selected", C["text"]), ("active", C["text"])],
           expand=[("selected", (0, 0, 0, 0))],
           lightcolor=[("selected", C["card"])], bordercolor=[("selected", C["card"])])
    st.configure("TButton", background=C["card2"], foreground=C["text"], padding=(10, 3), borderwidth=0,
                 relief="flat", focuscolor=C["card2"])
    st.map("TButton", background=[("disabled", C["card"]), ("active", C["line"])],
           foreground=[("disabled", C["muted"])])
    st.configure("Accent.TButton", background=C["accent"], foreground="#16130a", font=("Segoe UI Semibold", 9),
                 focuscolor=C["accent"])
    st.map("Accent.TButton", background=[("disabled", C["card2"]), ("active", C["accent2"])])
    st.configure("Small.TButton", padding=(7, 0), font=("Segoe UI", 8))
    st.configure("TCheckbutton", background=C["card"], foreground=C["text"], indicatorbackground=C["card2"],
                 indicatorforeground="#16130a", indicatorrelief="flat", indicatormargin=(0, 0, 6, 0),
                 padding=(0, 2), focuscolor=C["card"])
    img_off, img_hover, img_on = _checkbox_images()
    st.element_create("Modern.Checkbutton.indicator", "image", img_off,
                      ("selected", img_on), ("active", img_hover), sticky="")
    st.layout("TCheckbutton", [("Checkbutton.padding", {"sticky": "nswe", "children": [
        ("Modern.Checkbutton.indicator", {"side": "left", "sticky": ""}),
        ("Checkbutton.label", {"side": "left", "sticky": "nswe"})]})])
    st.map("TCheckbutton", background=[("active", C["card"])],
           indicatorbackground=[("selected", C["accent"]), ("active", C["line"])],
           foreground=[("disabled", C["muted"])])
    st.configure("TEntry", fieldbackground=C["card2"], foreground=C["text"], bordercolor=C["line"],
                 lightcolor=C["card2"], darkcolor=C["card2"], padding=(5, 2))
    st.map("TEntry", bordercolor=[("focus", C["accent"])], lightcolor=[("focus", C["accent"])])
    st.configure("TCombobox", fieldbackground=C["card2"], background=C["card2"], foreground=C["text"],
                 arrowcolor=C["muted"], bordercolor=C["line"], lightcolor=C["card2"], darkcolor=C["card2"],
                 padding=(5, 2))
    st.map("TCombobox", fieldbackground=[("readonly", C["card2"])], foreground=[("readonly", C["text"])],
           selectbackground=[("readonly", C["card2"])], selectforeground=[("readonly", C["text"])],
           bordercolor=[("focus", C["accent"])], arrowcolor=[("active", C["text"])])
    root.option_add("*TCombobox*Listbox.background", C["card2"])
    root.option_add("*TCombobox*Listbox.foreground", C["text"])
    root.option_add("*TCombobox*Listbox.selectBackground", C["accent"])
    root.option_add("*TCombobox*Listbox.selectForeground", "#16130a")
    root.option_add("*TCombobox*Listbox.font", FONT)
    root.option_add("*TCombobox*Listbox.borderWidth", 0)
    st.configure("Vertical.TScrollbar", background=C["card2"], troughcolor=C["card"], bordercolor=C["card"],
                 lightcolor=C["card2"], darkcolor=C["card2"], arrowcolor=C["muted"], gripcount=0, arrowsize=10)
    st.map("Vertical.TScrollbar", background=[("active", C["line"])])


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
        upd = self.cfg.setdefault("update", {})
        if upd.get("repo", "").lower() in ("meriuequinox/forge-macro", ""):
            upd["repo"] = DEFAULT_REPO  # repo renamed to Forgite
            save_config(self.cfg)
        self.cfg["mining"].setdefault("mode", "stand")
        self.cfg.setdefault("alternate", {"turn_px": 0, "method": "shiftlock", "shiftlock_key": ""})
        self.cfg["alternate"].setdefault("spin_key", "right")
        self.cfg.setdefault("hunt", {"targets": ["Corruption Crystal"], "anchor": "Dragon Head Pickaxe",
                                     "turn_left": "left", "turn_right": "right", "walk_key": "w", "turn_gain": 0.8,
                                     "center_tolerance": 0.06, "scan_region_frac": [0.0, 0.04, 1.0, 0.8],
                                     "probe_min_h": 0.012, "probe_seconds": 1.2, "walk_min": 0.25, "walk_max": 0.9,
                                     "max_steps_per_target": 30, "mine_stall_seconds": 8, "spin_seconds": 0.35,
                                     "spins_before_anchor": 14, "anchor_arrive_h": 0.02})
        if not self.cfg.get("migrated_270"):  # 2.7.0: webhook options, Floating Crystal ores count as rare
            wh = self.cfg.setdefault("webhook", {})
            for k in ("rare", "hourly_summary", "errors", "screenshots"):
                wh.setdefault(k, True)
            fc = RockDB().drops.get("Floating Crystal", [])
            self.cfg["detection"]["rare_ores"] = sorted(set(self.cfg["detection"]["rare_ores"]) | set(fc))
            self.cfg["migrated_270"] = True
        if not self.cfg.get("migrated_2131"):  # 2.13.1: only Fireatacckite pings, everything else silent
            wh = self.cfg.setdefault("webhook", {})
            wh.setdefault("ping_ores", ["Fireatacckite"])
            wh.setdefault("ping_who", "@everyone")
            self.cfg["migrated_2131"] = True
            save_config(self.cfg)
        if not self.cfg.get("migrated_2130"):  # 2.13.0: Eclipse Temple rare ores, status updates
            self.cfg["detection"]["rare_ores"] = sorted(set(self.cfg["detection"]["rare_ores"]) | set(ECLIPSE_RARE))
            wh = self.cfg.setdefault("webhook", {})
            wh.setdefault("status_updates", True)
            wh.setdefault("status_minutes", 10)
            wh.setdefault("status_screenshot", True)
            wh.setdefault("summary_minutes", 30)
            wh.setdefault("ping_ores", ["Fireatacckite"])
            wh.setdefault("ping_who", "@everyone")
            self.cfg["migrated_2130"] = True
            save_config(self.cfg)
        if not self.cfg.get("migrated_2103"):  # 2.10.3: new 180-degree calibration, re-measure
            self.cfg.setdefault("alternate", {})["turn_px"] = 0
            self.cfg["migrated_2103"] = True
            save_config(self.cfg)
        if not self.cfg.get("migrated_262"):  # 2.6.2: movement off (can't reliably tell a rock is gone)
            self.cfg["mining"]["move_enabled"] = False
            self.cfg["migrated_262"] = True
            save_config(self.cfg)
        if not self.cfg.get("migrated_241"):  # 2.4.1: wait out the ~45s ore respawn before moving
            m = self.cfg["mining"]
            if m.get("no_ore_timeout_seconds", 60) < 60:
                m["no_ore_timeout_seconds"] = 60
            if m.get("no_rock_seconds", 60) < 60:
                m["no_rock_seconds"] = 60
            self.cfg["migrated_241"] = True
            save_config(self.cfg)
        OCR_ENGINE["name"] = self.cfg["detection"].get("ocr_engine", "windows")
        self.db = RockDB()
        self.stats = Stats()
        self.macro = None
        self.confirm_win = None
        self.test_detector = None

        self.root = tk.Tk()
        self.root.title(f"Forgite v{VERSION}")
        self.update_info = None
        self.root.geometry("640x450")
        self.root.minsize(580, 400)
        self.root.protocol("WM_DELETE_WINDOW", self.quit)
        apply_theme(self.root)
        self.icon_small = forgite_icon(20)
        self.root.iconphoto(True, forgite_icon(64), forgite_icon(32))
        self.migrate_biome()

        # header: title, status pill, start/stop
        head = ttk.Frame(self.root, style="Head.TFrame", padding=(12, 8))
        head.pack(fill="x")
        ttk.Label(head, image=self.icon_small, style="Title.TLabel").pack(side="left", padx=(0, 6))
        ttk.Label(head, text="Forgite", style="Title.TLabel").pack(side="left")
        ttk.Label(head, text=f"  v{VERSION}", style="Ver.TLabel").pack(side="left", pady=(3, 0))
        hk = self.cfg["hotkeys"]
        ttk.Button(head, text=f"Stop  {hk['stop'].upper()}", width=9,
                   command=lambda: UI_Q.put("f_stop")).pack(side="right")
        self.start_btn = ttk.Button(head, text=f"Start  {hk['start'].upper()}", style="Accent.TButton", width=9,
                                    command=lambda: UI_Q.put("f_start"))
        self.start_btn.pack(side="right", padx=6)
        self.pill = tk.Label(head, text="STOPPED", bg=C["card2"], fg=C["muted"], padx=8, pady=1,
                             font=("Segoe UI Semibold", 8))
        self.pill.pack(side="right", padx=6)

        self.status = tk.StringVar()
        ttk.Label(self.root, textvariable=self.status, style="Status.TLabel", anchor="w").pack(fill="x", side="bottom")

        nb = ttk.Notebook(self.root)
        nb.pack(fill="both", expand=True)
        self.tab_rocks = ttk.Frame(nb, style="Card.TFrame", padding=10)
        self.tab_settings = ttk.Frame(nb, style="Card.TFrame", padding=10)
        self.tab_setup = ttk.Frame(nb, style="Card.TFrame", padding=10)
        self.tab_log = ttk.Frame(nb, style="Card.TFrame", padding=6)
        self.tab_update = ttk.Frame(nb, style="Card.TFrame", padding=10)
        for tab, name in ((self.tab_rocks, "Mining"), (self.tab_settings, "Settings"), (self.tab_setup, "Tools"),
                          (self.tab_log, "Log"), (self.tab_update, "Updates")):
            nb.add(tab, text=name)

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

        self.hotkeys = keyboard.Listener(on_press=self.on_hotkey)
        self.hotkeys.start()
        log(f"Ready. Pick a biome and ore veins, then press {hk['start'].upper()} (in Roblox or here) to start. "
            f"{hk['stop'].upper()} = emergency stop.")
        self.root.after(100, self.poll)

    def migrate_biome(self):
        """Veins must come from one biome; pick the biome holding most of the saved veins."""
        sel = self.cfg.get("rocks_selected", [])
        counts = {a: sum(r in rocks for r in sel) for a, rocks in self.db.areas.items()}
        biome = self.cfg.get("biome")
        if biome not in self.db.areas:
            biome = max(counts, key=counts.get) if any(counts.values()) else next(iter(self.db.areas))
        self.cfg["biome"] = biome
        self.cfg["rocks_selected"] = [r for r in sel if r in self.db.areas[biome]]
        save_config(self.cfg)

    # ------------------------------------------------ Mining tab
    def section(self, parent, title, right=None):
        """Section header row (title on the left, optional widgets on the right)."""
        row = ttk.Frame(parent, style="Card.TFrame")
        ttk.Label(row, text=title, style="H.TLabel").pack(side="left")
        return row

    def build_rocks_tab(self):
        t = self.tab_rocks
        t.columnconfigure(0, weight=1)
        t.rowconfigure(4, weight=1)

        top = ttk.Frame(t, style="Card.TFrame")
        top.grid(row=0, column=0, sticky="ew")
        ttk.Label(top, text="Biome", style="H.TLabel").pack(side="left")
        self.biome_var = tk.StringVar(value=self.cfg["biome"])
        cb = ttk.Combobox(top, textvariable=self.biome_var, values=list(self.db.areas), state="readonly", width=14)
        cb.pack(side="left", padx=(10, 4))
        cb.bind("<<ComboboxSelected>>", lambda e: self.change_biome())
        self.hunt_var = tk.StringVar(value=", ".join(self.cfg["hunt"]["targets"]))
        hunt_entry = ttk.Entry(top, textvariable=self.hunt_var, width=15)
        hunt_entry.pack(side="right")
        hunt_entry.bind("<FocusOut>", lambda e: self.save_mode())
        ttk.Label(top, text="Hunt", style="Card.TLabel").pack(side="right", padx=(10, 6))
        self.mode_var = tk.StringVar(value={"hunt": "Hunt", "alternate": "Spin & mine"}.get(
            self.cfg["mining"].get("mode"), "Stand & mine"))
        mode = ttk.Combobox(top, textvariable=self.mode_var, values=["Stand & mine", "Spin & mine", "Hunt"],
                            state="readonly", width=13)
        mode.pack(side="right")
        mode.bind("<<ComboboxSelected>>", lambda e: self.save_mode())
        ttk.Label(top, text="Mode", style="H.TLabel").pack(side="right", padx=(6, 6))

        ttk.Label(t, text="Ore Veins", style="H.TLabel").grid(row=1, column=0, sticky="w", pady=(10, 2))
        self.veins_frame = ttk.Frame(t, style="Card.TFrame")
        self.veins_frame.grid(row=2, column=0, sticky="ew")

        hdr = ttk.Frame(t, style="Card.TFrame")
        hdr.grid(row=3, column=0, sticky="ew", pady=(10, 2))
        ttk.Label(hdr, text="Auto-sell", style="H.TLabel").pack(side="left")
        self.sell_summary = tk.StringVar()
        ttk.Label(hdr, textvariable=self.sell_summary, style="CardMuted.TLabel").pack(side="left", padx=8, pady=(2, 0))
        ttk.Button(hdr, text="None", style="Small.TButton", width=5, command=lambda: self.set_all_ores(False)).pack(side="right")
        ttk.Button(hdr, text="All", style="Small.TButton", width=5, command=lambda: self.set_all_ores(True)).pack(side="right", padx=4)

        box = tk.Frame(t, bg=C["bg"], highlightthickness=1, highlightbackground=C["line"])
        box.grid(row=4, column=0, sticky="nsew")
        self.ores_inner = self.scrollable(box, bg=C["card"])
        self.ore_vars, self.rock_vars, self.rock_imgs = {}, {}, []
        self.build_veins()

    def build_veins(self):
        for w in self.veins_frame.winfo_children():
            w.destroy()
        sel = set(self.cfg.get("rocks_selected", []))
        self.rock_vars = {}
        for i, (rock, ores) in enumerate(self.db.areas[self.cfg["biome"]].items()):
            v = tk.BooleanVar(value=rock in sel)
            self.rock_vars[rock] = v
            img = self.rock_icon(rock)
            ttk.Checkbutton(self.veins_frame, text=f"{rock}  · {len(ores)}", variable=v, image=img,
                            compound="left" if img else "none", command=self.refresh_ore_list
                            ).grid(row=i // 3, column=i % 3, sticky="w", padx=(0, 18))
        self.refresh_ore_list()

    def save_mode(self):
        self.cfg["mining"]["mode"] = {"Hunt": "hunt", "Spin & mine": "alternate"}.get(self.mode_var.get(), "stand")
        self.cfg["hunt"]["targets"] = [t.strip() for t in self.hunt_var.get().split(",") if t.strip()] or \
            ["Corruption Crystal"]
        save_config(self.cfg)

    def change_biome(self):
        if self.biome_var.get() == self.cfg["biome"]:
            return
        self.cfg["biome"] = self.biome_var.get()
        self.cfg["rocks_selected"] = []
        self.build_veins()

    def set_all_ores(self, on):
        for v in self.ore_vars.values():
            v.set(on)
        self.update_sell_summary()

    def rock_icon(self, rock):
        f = BASE / "images" / "rocks" / f"{rock}.png"
        if not f.exists():
            return None
        try:
            img = tk.PhotoImage(file=str(f))
            k = max(1, img.width() // 18)
            img = img.subsample(k, k)
            self.rock_imgs.append(img)
            return img
        except tk.TclError:
            return None

    def scrollable(self, parent, bg=None):
        bg = bg or C["card"]
        canvas = tk.Canvas(parent, highlightthickness=0, bg=bg, bd=0)
        sb = ttk.Scrollbar(parent, orient="vertical", command=canvas.yview)
        inner = ttk.Frame(canvas, style="Card.TFrame", padding=(8, 6))
        inner.bind("<Configure>", lambda e: canvas.configure(scrollregion=canvas.bbox("all")))
        win = canvas.create_window((0, 0), window=inner, anchor="nw")
        canvas.bind("<Configure>", lambda e: canvas.itemconfigure(win, width=e.width))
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
        for c in range(3):
            self.ores_inner.columnconfigure(c, weight=1, uniform="ores")
        if not ores:
            ttk.Label(self.ores_inner, text="Tick an ore vein above to see what it drops.",
                      style="CardMuted.TLabel").grid(row=0, column=0, columnspan=3, sticky="w")
        for i, o in enumerate(ores):
            v = tk.BooleanVar(value=o not in keep)
            self.ore_vars[o] = v
            ttk.Checkbutton(self.ores_inner, text=o, variable=v, command=self.update_sell_summary
                            ).grid(row=i // 3, column=i % 3, sticky="w")
        self.cfg["rocks_selected"] = rocks
        self.update_sell_summary()
        save_config(self.cfg)

    def update_sell_summary(self):
        keep = set(self.cfg.get("keep_ores", []))
        for o, v in self.ore_vars.items():
            (keep.discard if v.get() else keep.add)(o)
        self.cfg["keep_ores"] = sorted(keep)
        save_config(self.cfg)
        n, total = len(sell_list(self.cfg, self.db)), len(self.ore_vars)
        self.sell_summary.set(f"selling {n} of {total} ores · untick to keep" if total else "")

    # ------------------------------------------------ Settings tab
    GROUPS = [
        ("Selling", [
            ("Auto-sell", ("sell", "enabled"), bool),
            ("Sell every (min)", ("sell", "every_minutes"), float),
            ("Sell when stash is full", ("sell", "when_stash_full"), bool),
            ("Inventory key", ("sell", "inventory_key"), str),
            ("Ores tab spot X (0-1)", ("sell", "ores_tab_x"), float),
            ("Ores tab spot Y (0-1)", ("sell", "ores_tab_y"), float),
        ]),
        ("Mining", [
            ("Pickaxe key", ("mining", "equip_key"), str),
            ("Swing hold (s)", ("mining", "hold_seconds"), float),
            ("Swing release (s)", ("mining", "release_seconds"), float),
            ("Spin: turn key (held)", ("alternate", "spin_key"), str),
            ("Shift Lock key (for selling)", ("alternate", "shiftlock_key"), str),
        ]),
        ("General", [
            ("Pause when Roblox unfocused", ("general", "pause_when_unfocused"), bool),
            ("OCR engine", ("detection", "ocr_engine"), ("windows", "tesseract")),
        ]),
        ("Alerts", [
            ("Rare ores", ("detection", "rare_ores"), list),
            ("Discord webhook", ("detection", "discord_webhook_url"), str),
            ("Rare ores", ("webhook", "rare"), bool),
            ("Detailed summary", ("webhook", "hourly_summary"), bool),
            ("Summary every (min)", ("webhook", "summary_minutes"), float),
            ("Ping only for (ores)", ("webhook", "ping_ores"), list),
            ("Ping who (user ID / @everyone)", ("webhook", "ping_who"), str),
            ("Status updates", ("webhook", "status_updates"), bool),
            ("Status every (min)", ("webhook", "status_minutes"), float),
            ("Screenshot in status", ("webhook", "status_screenshot"), bool),
            ("Errors + screenshot", ("webhook", "errors"), bool),
        ]),
    ]
    FIELDS = [f for _, fs in GROUPS for f in fs]

    def build_settings_tab(self):
        t = self.tab_settings
        t.columnconfigure(0, weight=1, uniform="s")
        t.columnconfigure(1, weight=1, uniform="s")
        self.setting_vars = {}
        spots = {"Selling": (0, 0), "General": (1, 0), "Mining": (0, 1), "Alerts": (2, 0)}
        for name, fields in self.GROUPS:
            r, c = spots[name]
            box = ttk.Frame(t, style="Card.TFrame")
            box.grid(row=r, column=c, rowspan=2 if name == "Mining" else 1, columnspan=2 if name == "Alerts" else 1,
                     sticky="nsew", padx=(0, 14) if c == 0 and name != "Alerts" else 0, pady=(0, 8))
            box.columnconfigure(1, weight=1)
            ttk.Label(box, text=name, style="H.TLabel").grid(row=0, column=0, columnspan=2, sticky="w", pady=(0, 3))
            if name == "Alerts":
                ttk.Button(box, text="Save settings", style="Accent.TButton", command=self.save_settings
                           ).grid(row=0, column=1, sticky="e")
            if name == "Alerts":  # Discord switches share one row so the tab fits without scrolling
                toggles = [f for f in fields if f[2] is bool]
                fields = [f for f in fields if f[2] is not bool]
                row = ttk.Frame(box, style="Card.TFrame")
                row.grid(row=len(fields) + 1, column=0, columnspan=2, sticky="w", pady=(4, 0))
                ttk.Label(row, text="Send to Discord:", style="Card.TLabel").pack(side="left", padx=(0, 10))
                for label, (a, b), typ in toggles:
                    v = tk.BooleanVar(value=self.cfg.get(a, {}).get(b, True))
                    ttk.Checkbutton(row, text=label, variable=v).pack(side="left", padx=(0, 14))
                    self.setting_vars[(a, b)] = (v, typ)
            for i, (label, (a, b), typ) in enumerate(fields, start=1):
                ttk.Label(box, text=label, style="Card.TLabel").grid(row=i, column=0, sticky="w", pady=2, padx=(0, 10))
                val = self.cfg[a][b]
                if typ is bool:
                    v = tk.BooleanVar(value=val)
                    ttk.Checkbutton(box, variable=v).grid(row=i, column=1, sticky="e")
                elif isinstance(typ, tuple):
                    v = tk.StringVar(value=val)
                    ttk.Combobox(box, textvariable=v, values=typ, state="readonly", width=10).grid(row=i, column=1, sticky="e")
                    typ = str
                else:
                    v = tk.StringVar(value=", ".join(val) if typ is list else str(val))
                    wide = typ in (list,) or b == "discord_webhook_url"
                    ttk.Entry(box, textvariable=v, width=8 if not wide else 40,
                              justify="right" if not wide else "left").grid(row=i, column=1, sticky="ew" if wide else "e")
                self.setting_vars[(a, b)] = (v, typ)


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
        f = self.tab_setup
        f.columnconfigure(1, weight=1)
        ttk.Label(f, text="Nothing here is required — the macro finds the inventory, Sell window, ore tiles and "
                          "rock labels by reading the screen. Use these to check things before a long run.",
                  style="CardMuted.TLabel", wraplength=580, justify="left").grid(row=0, column=0, columnspan=2,
                                                                               sticky="w", pady=(0, 8))
        mk = self.cfg["hotkeys"]["mark"].upper()
        rows = [
            ("Test sell (dry run)", self.test_sell,
             "Switches to Roblox, opens the inventory, picks your sell-list ores, then clicks Clear and closes "
             "WITHOUT selling."),
            ("Sell now", lambda: self.test_sell(real=True),
             "Does a real sell right now: picks your sell-list ores, clicks Sell, then YES."),
            ("Test detection (toggle)", self.toggle_test,
             "Mine by hand; the Log shows the rock you're on, its HP, and each ore you pick up."),
            ("Set Ores tab spot", self.set_ores_tab,
             "Open the Sell window, run this, then hold the mouse over the Ores (crystal) tab for 3 seconds."),
            ("Test pickaxe detection", self.test_pickaxe, "Reads the hotbar and says whether the pickaxe is in hand."),
            ("Test hunt detection", self.test_hunt,
             "Lists every hunt target label and the anchor it can see right now, with positions. No movement."),
            ("Test Discord webhook", self.test_webhook,
             "Sends a test rare-ore ping, a status update, a summary and an error with a screenshot to your webhook."),
            ("Read screen text (debug)", self.debug_screen,
             "Logs everything OCR can read in the Roblox window and saves logs/debug_screen.png."),
            ("Set pickup popup region",
             lambda: tool_region(("detection", "region"), "ore popup region", "region_preview.png"),
             f"Default is the bottom-left feed. Hover corners + {mk} to override."),
            ("Reset popup region", self.reset_popup_region, "Back to the bottom-left feed."),
        ]
        for i, (label, fn, hint) in enumerate(rows, start=1):
            ttk.Button(f, text=label, width=30,
                       command=lambda fn=fn: threading.Thread(target=fn, daemon=True).start()
                       ).grid(row=i, column=0, sticky="ew", pady=3)
            ttk.Label(f, text=hint, style="CardMuted.TLabel", wraplength=330, justify="left"
                      ).grid(row=i, column=1, sticky="w", padx=10)

    def set_ores_tab(self):
        log("Hover the mouse over the Ores (crystal) tab in the Sell window... recording in 3 seconds.")
        time.sleep(3)
        if True:
            if sys.platform != "win32":
                return
            pt = ctypes.wintypes.POINT()
            ctypes.windll.user32.GetCursorPos(ctypes.byref(pt))
            x0, y0, _w, _h = roblox_rect(); x1, y1 = x0 + _w, y0 + _h
            fx, fy = (pt.x - x0) / max(1, x1 - x0), (pt.y - y0) / max(1, y1 - y0)
            if not (0 <= fx <= 1 and 0 <= fy <= 1):
                log("The mouse wasn't over the Roblox window - try again.")
                return
            cfg = load_config()
            cfg["sell"]["ores_tab_x"], cfg["sell"]["ores_tab_y"] = round(fx, 4), round(fy, 4)
            save_config(cfg)
            self.cfg["sell"].update(ores_tab_x=round(fx, 4), ores_tab_y=round(fy, 4))
            UI_Q.put("reload_ores_tab")
            log(f"Ores tab spot saved: ({fx:.4f}, {fy:.4f}) of the Roblox window.")

    def test_pickaxe(self):
        if not focus_roblox():
            log("Click into Roblox within 3 seconds...")
            time.sleep(3)
        time.sleep(0.4)
        pickaxe_state(log_it=True)

    def calibrate_turn(self):
        if self.running():
            log("Stop the macro first (F8).")
            return
        self.save_settings()
        cfg = load_config()
        method = cfg["alternate"].get("method", "shiftlock")
        if not focus_roblox():
            log("Click into Roblox within 3 seconds...")
            time.sleep(3)
        time.sleep(0.8)
        if method == "shiftlock":
            k = ensure_shiftlock([cfg["alternate"].get("shiftlock_key")] if cfg["alternate"].get("shiftlock_key") else ["shift", "ctrl"])
            if k is None:
                log("Shift Lock is off and couldn't be turned on - turn it on in Roblox (Esc > Settings > "
                    "Shift Lock Switch) or set 'Shift Lock key' in Settings > Mining, then try again.")
                return
            if k:
                cfg["alternate"]["shiftlock_key"] = k
        log(f"Calibrating the 180\u00b0 turn ({method}) - don't touch the mouse; it spins once...")
        half = calibrate_half_turn(method)
        if not half:
            log("Couldn't recognise a full turn. Check Shift Lock is on (or switch 'turn with' to rightdrag) "
                "and try somewhere with a less busy view.")
            return
        cfg["alternate"]["turn_px"] = round(half)
        save_config(cfg)
        self.cfg["alternate"]["turn_px"] = round(half)
        UI_Q.put("reload_settings")
        log(f"180\u00b0 turn = {round(half)} px (saved). Use Test 180\u00b0 turn to check it.")

    def test_turn(self):
        cfg = load_config()
        a = cfg["alternate"]
        if not a.get("turn_px"):
            log("No 180\u00b0 turn size yet - run Calibrate 180\u00b0 turn first.")
            return
        if not focus_roblox():
            log("Click into Roblox within 3 seconds...")
            time.sleep(3)
        time.sleep(0.5)
        if a.get("method", "shiftlock") == "shiftlock" and ensure_shiftlock(
                [a.get("shiftlock_key")] if a.get("shiftlock_key") else ["shift", "ctrl"]) is None:
            log("Shift Lock is off and couldn't be turned on - turn it on in Roblox first.")
            return
        turn_view(a["turn_px"], a.get("method", "shiftlock"))
        log(f"Turned {a['turn_px']} px - you should now face the opposite way.")

    def test_hunt(self):
        self.save_mode()
        cfg = load_config()
        if not focus_roblox():
            log("Click into Roblox within 3 seconds...")
            time.sleep(3)
        time.sleep(0.5)
        m = Macro(cfg, self.db, self.stats)
        h = Hunter(m)
        labs = h.look(need_hp=True)
        log(f"Hunt targets in view (health bars): {len(labs)}")
        pick = h.pick(labs) if labs else None
        for l in sorted(labs, key=lambda l: -l["h"]):
            side = "center" if abs(l["x"]) < cfg["hunt"]["center_tolerance"] else ("right" if l["x"] > 0 else "left")
            log(f"   bar {l['h'] * 100:.1f}% wide, {side} ({l['x']:+.2f})  label: {l['raw'] or '(unread)'}"
                + ("  <- would go for this one" if l is pick else ""))
        a = h.find_anchor()
        log(f"Anchor '{cfg['hunt']['anchor']}': " + (f"in view ({a['x']:+.2f})" if a else "not in view"))
        region = frac_region(cfg["hunt"]["scan_region_frac"])
        vis = grab(region)
        for l in labs:
            if l.get("bar"):
                x0, y0, x1, y1 = l["bar"]
                cv2.rectangle(vis, (int(x0 - region[0] - 3), int(y0 - region[1] - 4)),
                              (int(x1 - region[0] + 3), int(y1 - region[1] + 4)), (0, 255, 0), 2)
        cv2.imwrite(str(LOG_DIR / "debug_hunt.png"), vis)
        log("Saved logs/debug_hunt.png with detected health bars boxed in green.")

    def test_webhook(self):
        cfg = load_config()
        if not cfg["detection"].get("discord_webhook_url", "").strip():
            log("Add your Discord webhook URL in Settings > Alerts first.")
            return
        NOTIFY.cfg = cfg
        NOTIFY.post({"title": "\U0001f48e Rare ore (test)", "description": "**Sanctis** x1\n**Voidstar** x1",
                     "color": Notifier.AMBER})
        demo = Counter({"Sanctis": 11, "Moltenfrost": 3, "Malachite": 3})
        NOTIFY.status(self.stats, demo, 10)
        NOTIFY.summary(self.stats, demo, Counter({"Snowite": 1, "Galestor": 1}), 30)
        focus_roblox()
        time.sleep(0.6)
        NOTIFY.last_error.clear()
        NOTIFY.error("Test error - this is what an error alert looks like.")
        log("Sent 4 test messages to the webhook (check Discord).")

    def reset_popup_region(self):
        cfg = load_config()
        cfg["detection"]["region"] = None
        save_config(cfg)
        UI_Q.put("reload")
        log("Ore popup region reset to the default bottom-left feed.")

    def test_sell(self, real=False):
        if self.running():
            log("Stop the macro first (F8).")
            return
        cfg = load_config()
        if not sell_list(cfg, self.db):
            log("Your sell list is empty - tick rocks on the Rocks & Selling tab first.")
            return
        m = Macro(cfg, self.db, self.stats)
        m.dry_run = not real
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
        log("Sell finished." if real else "Dry run finished (nothing was sold - use Sell now for a real sell).")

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
        self.log_box = scrolledtext.ScrolledText(self.tab_log, state="disabled", font=("Consolas", 9), bg=C["bg"],
                                                 fg=C["text"], insertbackground=C["text"], relief="flat", bd=0,
                                                 highlightthickness=0, padx=8, pady=6, wrap="word")
        self.log_box.pack(fill="both", expand=True)

    # ------------------------------------------------ Updates tab
    def build_update_tab(self):
        f = self.tab_update
        u = self.cfg.setdefault("update", {})
        ttk.Label(f, text=f"Installed version  v{VERSION}", style="H.TLabel").grid(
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
        self.update_btn = ttk.Button(btns, text="Update now", style="Accent.TButton", command=self.do_update,
                                     state="disabled")
        self.update_btn.pack(side="left", padx=8)
        self.update_status = tk.StringVar(value="Not checked yet.")
        ttk.Label(f, textvariable=self.update_status, style="CardMuted.TLabel").grid(row=4, column=0, columnspan=3, sticky="w")
        self.notes_box = scrolledtext.ScrolledText(f, height=10, width=70, state="disabled", bg=C["bg"], fg=C["text"],
                                                   relief="flat", bd=0, highlightthickness=0, padx=8, pady=6,
                                                   font=("Segoe UI", 9), wrap="word")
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
        elif info.get("building"):
            self.update_status.set(f"{info['tag']} is still being built - check again in a few minutes.")
            self.update_btn.state(["disabled"])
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
            errs.append("No ore veins selected (Mining tab).")
        ok, msg = ocr_status()
        if not ok:
            warns.append(msg + " - selling, rock labels and pickup counting need it.")
        if cfg["sell"]["enabled"] and not sell_list(cfg, self.db):
            warns.append("Every ore is unticked - auto-sell will have nothing to sell.")
        return errs, warns

    def show_confirm(self):
        self.save_mode()
        if not self.save_settings():
            return
        self.refresh_ore_list()
        cfg = self.cfg
        errs, warns = self.check_setup(cfg)
        ores = sell_list(cfg, self.db)
        hk = cfg["hotkeys"]["start"].upper()

        w = tk.Toplevel(self.root, bg=C["card"])
        self.confirm_win = w
        w.title("Start macro?")
        w.attributes("-topmost", True)
        w.resizable(False, False)
        w.protocol("WM_DELETE_WINDOW", self.cancel_confirm)
        w.bind("<Escape>", lambda e: self.cancel_confirm())
        body = ttk.Frame(w, style="Card.TFrame", padding=(16, 12))
        body.pack(fill="both")
        ttk.Label(body, text="Ready to start?", style="Title.TLabel").pack(anchor="w")

        def section(title, text, color=None):
            ttk.Label(body, text=title.upper(), style="CardMuted.TLabel").pack(anchor="w", pady=(10, 1))
            tk.Label(body, text=text, justify="left", wraplength=420, anchor="w", bg=C["card"],
                     fg=color or C["text"], font=FONT).pack(anchor="w")

        section("Mining", f"{cfg.get('biome', '')}: " + (", ".join(cfg["rocks_selected"]) or "(no veins)"))
        if cfg["mining"].get("mode") == "hunt":
            section("Hunt mode", f"Finds, walks to and mines: {', '.join(cfg['hunt']['targets'])}. "
                    f"Finds them by their health bars, turns the camera by right-click dragging (or the arrow keys) and walks with "
                    f"'{cfg['hunt']['walk_key'].upper()}'. "
                    f"Falls back to the {cfg['hunt']['anchor']} when nothing's in view.")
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
        if m.get("mode") == "hunt":
            movement = "hunts targets (see above)"
        elif m.get("mode") == "alternate":
            a = cfg.get("alternate", {})
            movement = (f"spins: Shift Lock on, holds '{a.get('spin_key', 'right') or 'right'}' + mouse "
                        f"to mine all around")
        elif m.get("move_enabled"):
            movement = (f"moves when no rock for {m['no_rock_seconds']:g}s / HP stalls {m['hp_stall_seconds']:g}s / "
                        f"no ore {m['no_ore_timeout_seconds']:g}s")
        else:
            movement = "stays in place (movement off)"
        rare = cfg["detection"]["rare_ores"]
        rare_txt = ", ".join(rare[:8]) + (f" and {len(rare) - 8} more" if len(rare) > 8 else "") if rare else "none"
        section("Mining settings",
                f"Swing {m['hold_seconds']:g}s / release {m['release_seconds']:g}s \u2022 pickaxe key "
                f"'{m['equip_key']}' \u2022 {movement}\n"
                f"Rare-ore alerts: {rare_txt}")
        if warns:
            section("Warnings", "\n".join("• " + x for x in warns), C["warn"])
        if errs:
            section("Can't start", "\n".join("• " + x for x in errs), C["bad"])

        btns = ttk.Frame(body, style="Card.TFrame")
        btns.pack(fill="x", pady=(14, 0))
        start = ttk.Button(btns, text=f"Start  {hk}", style="Accent.TButton", command=self.do_start)
        start.pack(side="right")
        ttk.Button(btns, text="Cancel  Esc", command=self.cancel_confirm).pack(side="right", padx=6)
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
        try:
            r = self.root
            APP_RECT["r"] = [r.winfo_rootx(), r.winfo_rooty(), r.winfo_rootx() + r.winfo_width(),
                             r.winfo_rooty() + r.winfo_height()]
        except tk.TclError:
            pass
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
            elif ev == "reload_ores_tab":
                for k in ("ores_tab_x", "ores_tab_y"):
                    var = self.setting_vars.get(("sell", k))
                    if var:
                        var[0].set(f"{self.cfg['sell'][k]:.4f}")
            elif ev == "reload_settings":
                var = self.setting_vars.get(("alternate", "turn_px"))
                if var:
                    var[0].set(str(self.cfg["alternate"]["turn_px"]))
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
        state = "RUNNING" if self.running() else ("TESTING" if self.test_detector else "STOPPED")
        pill = {"RUNNING": (C["ok"], "#0b1a10"), "TESTING": (C["accent"], "#16130a")}.get(state, (C["card2"], C["muted"]))
        if self.pill.cget("text") != state:
            self.pill.configure(text=state, bg=pill[0], fg=pill[1])
        extra = ""
        if self.running() and self.macro.next_sell and self.cfg["sell"]["enabled"]:
            secs = max(0, int(self.macro.next_sell - time.monotonic()))
            extra = f"   \u00b7   next sell {secs // 60}:{secs % 60:02d}"
        if (self.running() or self.test_detector) and self.stats.rock:
            extra += f"   \u00b7   {self.stats.rock}" + (f" {self.stats.rock_hp:,} HP" if self.stats.rock_hp else "")
        self.status.set(f"{self.stats.summary()}{extra}")
        self.root.after(100, self.poll)

    def quit(self):
        if self.macro:
            self.macro.stop()
        self.hotkeys.stop()
        self.root.destroy()

    def run(self):
        self.root.mainloop()


def selftest(name="selftest.txt"):
    """Used by the release build to prove the packaged exe starts: writes logs/<name> and exits."""
    ok, msg = ocr_status()
    info = {"version": VERSION, "cv2": cv2.__version__, "numpy": np.__version__, "ocr": msg,
            "rocks": len(RockDB().drops), "frozen": bool(getattr(sys, "frozen", False))}
    (LOG_DIR / name).write_text(json.dumps(info))
    print(json.dumps(info))


if __name__ == "__main__":
    if "--selftest-child" in sys.argv:
        selftest("selftest_child.txt")
        sys.exit(0)
    if "--selftest-relaunch" in sys.argv:
        # mimic an update restart: start a new copy after this one has exited and its temp folder is gone
        selftest()
        if getattr(sys, "frozen", False):
            run_bat_detached("_relaunch_test.bat", "ping -n 4 127.0.0.1 >nul\r\n"
                             f"start \"\" \"{sys.executable}\" --selftest-child\r\n")
        sys.exit(0)
    if "--selftest" in sys.argv:
        selftest()
        sys.exit(0)
    App().run()
