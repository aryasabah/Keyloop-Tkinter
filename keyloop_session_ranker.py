"""
Keyloop Session Ranker  -  LIVE edition (screen-reading)
--------------------------------------------------------
Ranks Keyloop partition sessions from "best to terminate" to "leave alone"
using Last Accessed, CPU Time and Status (screen).

Because Keyloop's grid can't be copied, the app READS THE SCREEN:
every N seconds (only while you are idle) it brings the Keyloop window
forward, scrolls the grid to the top, screenshots the grid area, scrolls down,
screenshots again ... until the bottom, OCRs every page with Tesseract and
stitches the pages together.  It never clicks and never selects anything -
it only uses the mouse wheel.  Your window, mouse position and clipboard are
put back afterwards.

One-time setup on Windows:
    pip install pillow
    winget install UB-Mannheim.TesseractOCR        (or the installer from the UB-Mannheim page)
"""
import json
import re
import time
from dataclasses import dataclass, field, replace
from pathlib import Path

CONFIG_PATH = Path.home() / ".keyloop_session_ranker.json"
DEBUG_PNG = Path.home() / "keyloop_ocr_last.png"
DEBUG_TXT = Path.home() / "keyloop_ocr_last.txt"

SRC_AUTO = "Auto-scan Keyloop screen"
SRC_CLIP = "Clipboard (manual copy)"

DEFAULT_CONFIG = {
    "w_idle": 50,
    "w_status": 30,
    "w_cpu": 20,
    "idle_cap_min": 120,
    "cpu_cap_sec": 120,
    "protect_idle_min": 5,
    "duplicate_bonus": 5,
    "protected_users": ["clock2", "clock6", "clock*"],   # wildcards allowed
    "auto_protect_self": True,           # your own session (client SELF)
    "must_go_enabled": True,             # GB/HOME + long idle + low CPU = always shown
    "must_go_screens": ["GB/HOME"],
    "must_go_idle_min": 20,
    "must_go_cpu_sec": 10,               # "low CPU" = at most 0:10
    "must_work_enabled": False,          # optional: long idle on a work screen (SO, SM...)
    "must_work_idle_min": 60,
    "must_work_cpu_sec": 10,
    "suggest_min_score": 40,
    "protect_today": {"date": "", "users": []},
    "status_scores": {
        "GB/HOME": 100, "": 90, "GB": 85, "SO": 40, "SM": 35,
        "TA": 35, "VM": 35, "RG": 30, "WLEOD": 0,
    },
    "default_status_score": 50,
    # live settings
    "source": SRC_AUTO,
    "window_title": "",
    "region_off": None,         # [dx, dy, w, h] of the grid rows, relative to the window
    "scroll_step": 4,           # mouse-wheel notches between screenshots
    "max_pages": 12,
    "ocr_lang": "eng",          # e.g. "eng+ara" if names are in Arabic script (install that language in Tesseract)
    "interval": 15,             # seconds between scans
    "idle_wait": 2,             # only scan after this many idle seconds (0 = always)
    "max_sessions": 0,          # 0 = manual slot count
    "keep_free": 2,
    "slots_manual": 5,
}

ROW_RE = re.compile(
    r"^\s*(?P<pre>\S.*?)\s+"
    r"(?P<last>\d+:\d\d:\d\d(?:\.\d+)?)\s+"
    r"(?P<cpu>\d+:\d\d(?:\.\d+)?)\s*(?P<status>\S*)\s*$"
)
ID_RE = re.compile(r"^[a-z]{1,5}\d{1,4}$")


@dataclass
class Session:
    user: str
    client: str
    idle_sec: float
    cpu_sec: float
    status: str
    name: str = ""
    key: str = ""
    score: float = 0.0
    protected: str = ""
    duplicate: bool = False
    parts: dict = field(default_factory=dict)


# ----------------------------------------------------------------------------
# parsing + OCR clean-up
# ----------------------------------------------------------------------------
JUNK = "|_!.,'`~"
DIGIT_MAP = str.maketrans({"i": "1", "l": "1", "I": "1", "|": "1", "!": "1",
                           "o": "0", "O": "0", "e": "6", "B": "8", "$": "5",
                           "S": "5", "s": "5", "Z": "2", "z": "2", "g": "9", "q": "9"})
LETTER_MAP = str.maketrans({"$": "S", "§": "S", "5": "S", "0": "O", "8": "B", "1": "I"})
TIMEISH = re.compile(r"^[0-9OoIl]{1,2}[:;][0-9OoIl]{2}[:;][0-9OoIl]{2}[.,][0-9OoIl]{3}$")
CPUISH = re.compile(r"^[0-9OoIl]{1,2}[:;][0-9OoIl]{2}$")
NUMERIC_TAIL = set("0123456789OoIl|!")


def fix_user(u):
    u = u.strip(JUNK).lstrip("-+=~^*<>")
    if len(u) == 4:                     # Keyloop IDs look like s239 / w168 / p149
        first, rest = u[0], u[1:].translate(DIGIT_MAP)
        if first in "$5§3":
            first = "s"
        if rest.isdigit() and first.isalpha():
            return first.lower() + rest
    return u


def fix_status(s):
    s = s.strip(JUNK)
    if not s:
        return s
    left, sep, right = s.partition("/")
    left = left.translate(LETTER_MAP)
    if sep and right and set(right) <= NUMERIC_TAIL:
        right = right.translate(DIGIT_MAP)
    return left + sep + right


def clean_line(line):
    toks = [t.strip("|_") for t in line.replace("\t", "  ").split()]
    toks = [t for t in toks if t and not set(t) <= set(JUNK)]
    while len(toks) >= 5 and len(toks[0]) <= 1:      # stray edge marks from the screenshot
        toks.pop(0)
    out = []
    for t in toks:
        if TIMEISH.match(t) or CPUISH.match(t):
            t = t.replace(";", ":").replace(",", ".").translate(DIGIT_MAP)
        out.append(t)
    # keep at most ONE token after the CPU time (the status); the rest is edge noise
    cpu_idx = [i for i, t in enumerate(out) if CPUISH.match(t) or re.match(r"^\d+:\d\d(\.\d+)?$", t)]
    if cpu_idx and len(out) - cpu_idx[-1] > 2:
        out = out[:cpu_idx[-1] + 2]
    return " ".join(out)


def hms_to_sec(text):
    sec = 0.0
    for p in text.split(":"):
        sec = sec * 60 + float(p)
    return sec


def fmt_idle(sec):
    sec = int(sec)
    return f"{sec // 3600:02d}:{sec % 3600 // 60:02d}:{sec % 60:02d}"


def looks_like_id(tok):
    return bool(ID_RE.match(fix_user(tok).lower()))


def split_pre(pre):
    """Tokens before 'Last Accessed' = [name...] userid client  ->  (name, user, client)."""
    t = pre.split()
    if len(t) == 1:
        return "", t[0], ""
    if looks_like_id(t[-1]) and not looks_like_id(t[-2]):    # client column empty
        return " ".join(t[:-1]), t[-1], ""
    return " ".join(t[:-2]), t[-2], t[-1]


def parse_sessions(text):
    out, seen = [], {}
    for raw in text.splitlines():
        line = clean_line(raw)
        m = ROW_RE.match(line) if line else None
        if not m:
            continue
        name, user, client = split_pre(m["pre"])
        user = fix_user(user)
        client = client.strip(JUNK + " ")
        name = name.strip(JUNK + " -")
        base = f"{user}|{client}"
        seen[base] = seen.get(base, 0) + 1
        out.append(Session(
            user=user, client=client, name=name,
            idle_sec=hms_to_sec(m["last"]), cpu_sec=hms_to_sec(m["cpu"]),
            status=fix_status(m["status"]), key=f"{base}|{seen[base]}"))
    return out


def merge_pages(pages):
    """Stitch scrolled pages (lists of Session) into one list.
    Returns (rows, gap) - gap=True if a page didn't overlap the previous one."""
    def sig(s):
        return (s.user.lower(), s.status.upper())

    acc, gap = [], False
    for page in pages:
        if not acc:
            acc = list(page)
            continue
        best = 0
        for k in range(min(len(acc), len(page)), 0, -1):
            same = sum(sig(a) == sig(b) for a, b in zip(acc[-k:], page[:k]))
            if same >= max(1, -(-k * 7 // 10)):          # >= 70 % of the overlap agrees
                best = k
                break
        if best == 0 and page:
            gap = True
        acc += page[best:]
    return acc, gap


# ----------------------------------------------------------------------------
# ranking  (per USER: a user with several sessions is ONE of the client spots)
# ----------------------------------------------------------------------------
TIER_MUST, TIER_SUGG, TIER_KEEP, TIER_PROT = "must", "sugg", "keep", "prot"
TIER_LABEL = {TIER_MUST: "MUST GO", TIER_SUGG: "SUGGESTED", TIER_KEEP: "KEEP", TIER_PROT: "PROTECTED"}
TIER_ORDER = {TIER_MUST: 0, TIER_SUGG: 1, TIER_KEEP: 2, TIER_PROT: 3}


@dataclass
class Group:
    user: str
    name: str
    sessions: list
    score: float = 0.0
    tier: str = TIER_KEEP
    reason: str = ""
    order: int = 0          # terminate order (1 = first); 0 = not in the terminate list
    pick: bool = False      # highlighted as "take out now"


def status_score(status, cfg):
    table = {k.upper(): v for k, v in cfg["status_scores"].items()}
    s = status.upper()
    if s in table:
        return table[s]
    return table.get(s.split("/")[0], cfg["default_status_score"])


def fmt_cpu(sec):
    return f"{int(sec // 60)}:{int(sec % 60):02d}"


def is_protected_code(user, patterns):
    import fnmatch
    u = user.lower()
    return any(fnmatch.fnmatchcase(u, p.strip().lower()) for p in patterns if p.strip())


def score_session(s, cfg):
    wi, ws, wc = cfg["w_idle"], cfg["w_status"], cfg["w_cpu"]
    wsum = (wi + ws + wc) or 1
    idle_n = min(s.idle_sec / (cfg["idle_cap_min"] * 60), 1.0)
    cpu_n = 1.0 - min(s.cpu_sec / cfg["cpu_cap_sec"], 1.0)
    st = status_score(s.status, cfg)
    s.parts = {"idle": idle_n * 100, "cpu": cpu_n * 100, "status": st}
    s.score = 100 * (wi * idle_n + wc * cpu_n + ws * st / 100) / wsum
    return s.score


def _must_go(s, cfg):
    low_cpu = s.cpu_sec <= cfg["must_go_cpu_sec"]
    if cfg["must_go_enabled"]:
        screens = {x.upper() for x in cfg["must_go_screens"]}
        if (s.status.upper() in screens and s.idle_sec >= cfg["must_go_idle_min"] * 60 and low_cpu):
            return True
    if cfg["must_work_enabled"]:
        if (s.idle_sec >= cfg["must_work_idle_min"] * 60 and s.cpu_sec <= cfg["must_work_cpu_sec"]
                and status_score(s.status, cfg) > 0):
            return True
    return False


def rank_groups(sessions, cfg, today=()):
    """Group sessions by user, judge each user by their MOST ACTIVE session
    (weakest link) and return Groups ordered Must go > Suggested > Keep > Protected."""
    by_user, names = {}, {}
    for s in sessions:
        score_session(s, cfg)
        k = s.user.lower()
        by_user.setdefault(k, []).append(s)
        names.setdefault(k, s.name or "")
        if not names[k] and s.name:
            names[k] = s.name
    patterns = list(cfg["protected_users"])
    today_set = {u.lower() for u in today}
    groups = []
    for k, ss in by_user.items():
        ss.sort(key=lambda x: x.score)               # most active session first
        g = Group(user=ss[0].user, name=names[k], sessions=ss, score=min(x.score for x in ss))
        for s in ss:
            s.protected = ""
        if is_protected_code(k, patterns):
            g.tier, g.reason = TIER_PROT, "protected user"
        elif k in today_set:
            g.tier, g.reason = TIER_PROT, "protected for today"
        elif cfg["auto_protect_self"] and any(s.client.upper() == "SELF" for s in ss):
            g.tier, g.reason = TIER_PROT, "your own session"
        elif any(status_score(s.status, cfg) == 0 for s in ss):
            g.tier, g.reason = TIER_PROT, "screen never terminated"
        elif any(s.idle_sec < cfg["protect_idle_min"] * 60 for s in ss):
            g.tier = TIER_KEEP
            g.reason = ("one session active" if len(ss) > 1 else "recently active")
        elif all(_must_go(s, cfg) for s in ss):
            g.tier = TIER_MUST
            s0 = ss[0]
            g.reason = (f"{s0.status or 'blank'} - idle {fmt_idle(s0.idle_sec)[:5]}"
                        f" - CPU {fmt_cpu(s0.cpu_sec)}")
        elif g.score >= cfg["suggest_min_score"]:
            g.tier = TIER_SUGG
            g.reason = f"idle {g.sessions[0].parts['idle']:.0f} | cpu {g.sessions[0].parts['cpu']:.0f} | screen {g.sessions[0].parts['status']:.0f}"
        else:
            g.tier = TIER_KEEP
            g.reason = "busy session" if len(ss) > 1 else "below threshold"
        if len(ss) > 1 and g.tier in (TIER_MUST, TIER_SUGG):
            g.reason += f" - all {len(ss)} sessions idle"
        for s in ss:
            s.protected = g.reason if g.tier == TIER_PROT else ""
        groups.append(g)
    groups.sort(key=lambda g: (TIER_ORDER[g.tier], -g.score, g.user.lower()))
    return groups


def calc_slots(n_users, cfg):
    mx = int(cfg["max_sessions"] or 0)
    if mx > 0:
        return max(0, n_users - (mx - int(cfg["keep_free"] or 0)))
    return int(cfg["slots_manual"] or 0)


def assign_picks(groups, cfg):
    """Number the terminable users and mark who to take out now.
    Must-go users are ALWAYS picked, even beyond the needed slots."""
    slots = calc_slots(len(groups), cfg)
    n = 0
    for g in groups:
        g.order, g.pick = 0, False
        if g.tier in (TIER_MUST, TIER_SUGG):
            n += 1
            g.order = n
            g.pick = g.tier == TIER_MUST or n <= slots
    return slots


def live_ranked(base, elapsed, cfg, today=()):
    groups = rank_groups([replace(s, idle_sec=s.idle_sec + elapsed) for s in base], cfg, today)
    assign_picks(groups, cfg)
    return groups


def load_config():
    cfg = json.loads(json.dumps(DEFAULT_CONFIG))
    try:
        cfg.update(json.loads(CONFIG_PATH.read_text(encoding="utf-8")))
    except Exception:
        pass
    if cfg["source"] not in (SRC_AUTO, SRC_CLIP):
        cfg["source"] = SRC_AUTO
    return cfg


def save_config(cfg):
    try:
        CONFIG_PATH.write_text(json.dumps(cfg, indent=2), encoding="utf-8")
    except Exception:
        pass



# ----------------------------------------------------------------------------
# screen scan engine
# ----------------------------------------------------------------------------
class Skip(Exception):
    """Cycle skipped on purpose (not an error)."""


def scan_cycle(win, grab, ocr, title, region_off, step=4, max_pages=12,
               sleep=time.sleep):
    """Scroll the Keyloop grid top-to-bottom, OCR each page, return
    (sessions, warning).  `win`, `grab`, `ocr` are adapters (testable)."""
    hwnd = win.find(title)
    if not hwnd:
        raise RuntimeError(f"Window '{title}' not found - press Refresh list")
    if not region_off:
        raise RuntimeError("Set the grid region first")
    if any(t.lower().startswith("signal process") for t, _ in win.list_windows()):
        raise Skip("Signal Process dialog is open - skipped")

    prev_fg, cursor, was_min = win.foreground(), win.get_cursor(), win.is_iconic(hwnd)
    pages, prev_sig, merged, gap = [], None, [], False
    try:
        if not win.focus(hwnd):
            raise RuntimeError("Windows wouldn't let me focus Keyloop")
        sleep(0.2)
        left, top = win.rect(hwnd)[:2]
        x, y = left + region_off[0], top + region_off[1]
        w, h = region_off[2], region_off[3]
        win.set_cursor(x + w // 2, y + h // 2)        # wheel goes to the grid under the pointer
        sleep(0.05)
        win.wheel(+1, 60)                              # jump to the top
        sleep(0.3)
        for _ in range(max_pages):
            img = grab(x, y, w, h)
            sig = hash(img.tobytes())
            if sig == prev_sig:
                break                                   # bottom reached - picture didn't change
            prev_sig = sig
            pages.append(parse_sessions(ocr(img)))
            before = len(merged)
            merged, gap_now = merge_pages(pages)
            gap = gap or gap_now
            if len(pages) > 1 and len(merged) == before:
                break
            win.wheel(-1, step)
            sleep(0.3)
    finally:
        win.set_cursor(*cursor)
        if prev_fg and prev_fg != hwnd:
            win.focus(prev_fg)
        if was_min:
            win.minimize(hwnd)
    if not merged:
        raise RuntimeError("OCR found no session rows - check the grid region "
                           f"(see {DEBUG_PNG.name} / {DEBUG_TXT.name} in your user folder)")
    warn = ("Pages didn't overlap - rows may be missing; lower 'scroll step'" if gap else "")
    return merged, warn


def find_tesseract():
    import os
    import shutil
    exe = shutil.which("tesseract")
    if exe:
        return exe
    for base in (os.environ.get("ProgramFiles", r"C:\Program Files"),
                 os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)"),
                 os.path.join(os.environ.get("LOCALAPPDATA", ""), "Programs")):
        p = os.path.join(base, "Tesseract-OCR", "tesseract.exe")
        if os.path.exists(p):
            return p
    raise RuntimeError("Tesseract OCR not installed - run: winget install UB-Mannheim.TesseractOCR")


def prep_for_ocr(img):
    """Grayscale, flip dark (selected/highlighted) rows to dark-on-light, upscale."""
    from PIL import ImageOps, ImageStat
    g = img.convert("L")
    w, h = g.size
    dark = [ImageStat.Stat(g.crop((0, y, w, y + 1))).median[0] < 150 for y in range(h)]
    for y in range(1, h - 1):                      # bridge 1-pixel gaps inside a dark row
        if not dark[y] and dark[y - 1] and dark[y + 1]:
            dark[y] = True
    y = 0
    while y < h:
        if dark[y]:
            y0 = y
            while y < h and dark[y]:
                y += 1
            strip = ImageOps.autocontrast(ImageOps.invert(g.crop((0, y0, w, y))), cutoff=2)
            for edge in (0, 1, y - y0 - 2, y - y0 - 1):      # drop the dotted focus border
                if 0 <= edge < strip.height:
                    strip.paste(255, (0, edge, w, edge + 1))
            g.paste(strip, (0, y0))
        else:
            y += 1
    return g.resize((g.width * 3, g.height * 3))


def ocr_image(img, lang="eng"):
    import os
    import subprocess
    import tempfile
    exe = find_tesseract()
    g = prep_for_ocr(img)
    fd, path = tempfile.mkstemp(suffix=".png")
    os.close(fd)
    try:
        g.save(path)
        r = subprocess.run([exe, path, "stdout", "-l", lang or "eng", "--psm", "6"], capture_output=True,
                           text=True, encoding="utf-8", errors="replace", timeout=30,
                           creationflags=0x08000000 if os.name == "nt" else 0)
    finally:
        os.remove(path)
    try:                                            # last page kept for troubleshooting
        img.save(DEBUG_PNG)
        DEBUG_TXT.write_text(r.stdout, encoding="utf-8")
    except Exception:
        pass
    return r.stdout


def grab_region(x, y, w, h):
    from PIL import ImageGrab
    return ImageGrab.grab(bbox=(x, y, x + w, y + h), all_screens=True)


class Win32:
    """Thin ctypes wrapper (Windows only)."""

    def __init__(self):
        import ctypes
        from ctypes import wintypes
        self.ct, self.wt = ctypes, wintypes
        u = self.u = ctypes.WinDLL("user32")
        k = self.k = ctypes.WinDLL("kernel32")
        H, D = wintypes.HWND, wintypes.DWORD
        u.GetForegroundWindow.restype = H
        u.SetForegroundWindow.argtypes = [H]
        u.BringWindowToTop.argtypes = [H]
        u.IsIconic.argtypes = [H]
        u.ShowWindow.argtypes = [H, ctypes.c_int]
        u.IsWindowVisible.argtypes = [H]
        u.GetWindowTextLengthW.argtypes = [H]
        u.GetWindowTextW.argtypes = [H, wintypes.LPWSTR, ctypes.c_int]
        u.GetWindowRect.argtypes = [H, ctypes.POINTER(wintypes.RECT)]
        u.GetWindowThreadProcessId.argtypes = [H, ctypes.POINTER(D)]
        u.GetWindowThreadProcessId.restype = D
        u.AttachThreadInput.argtypes = [D, D, wintypes.BOOL]
        u.SetCursorPos.argtypes = [ctypes.c_int, ctypes.c_int]
        u.GetCursorPos.argtypes = [ctypes.POINTER(wintypes.POINT)]
        u.mouse_event.argtypes = [D, D, D, D, ctypes.c_size_t]
        k.GetTickCount.restype = D
        k.GetCurrentThreadId.restype = D

    def list_windows(self):
        out, u, ct = [], self.u, self.ct
        proto = ct.WINFUNCTYPE(self.wt.BOOL, self.wt.HWND, self.wt.LPARAM)

        def cb(h, _):
            if u.IsWindowVisible(h):
                n = u.GetWindowTextLengthW(h)
                if n:
                    buf = ct.create_unicode_buffer(n + 1)
                    u.GetWindowTextW(h, buf, n + 1)
                    out.append((buf.value, h))
            return True

        u.EnumWindows(proto(cb), 0)
        return out

    def find(self, title):
        wins = self.list_windows()
        for t, h in wins:
            if t == title:
                return h
        for t, h in wins:
            if title and title.lower() in t.lower():
                return h
        return None

    def foreground(self):
        return self.u.GetForegroundWindow()

    def is_iconic(self, h):
        return bool(self.u.IsIconic(h))

    def minimize(self, h):
        self.u.ShowWindow(h, 6)

    def rect(self, h):
        r = self.wt.RECT()
        self.u.GetWindowRect(h, self.ct.byref(r))
        return r.left, r.top, r.right, r.bottom

    def focus(self, h):
        u, k = self.u, self.k
        if u.IsIconic(h):
            u.ShowWindow(h, 9)
        fg = u.GetForegroundWindow()
        if fg == h:
            return True
        fg_tid = u.GetWindowThreadProcessId(fg, None) if fg else 0
        me = k.GetCurrentThreadId()
        attach = bool(fg_tid and fg_tid != me)
        if attach:
            u.AttachThreadInput(me, fg_tid, True)
        u.BringWindowToTop(h)
        u.SetForegroundWindow(h)
        if attach:
            u.AttachThreadInput(me, fg_tid, False)
        time.sleep(0.15)
        return u.GetForegroundWindow() == h

    def get_cursor(self):
        p = self.wt.POINT()
        self.u.GetCursorPos(self.ct.byref(p))
        return p.x, p.y

    def set_cursor(self, x, y):
        self.u.SetCursorPos(int(x), int(y))

    def wheel(self, direction, notches):
        """direction +1 = scroll up, -1 = scroll down."""
        delta = (120 * direction) & 0xFFFFFFFF
        for _ in range(notches):
            self.u.mouse_event(0x0800, 0, 0, delta, 0)
            time.sleep(0.02)

    def idle_seconds(self):
        class LII(self.ct.Structure):
            _fields_ = [("cbSize", self.wt.UINT), ("dwTime", self.wt.DWORD)]
        li = LII()
        li.cbSize = self.ct.sizeof(li)
        self.u.GetLastInputInfo(self.ct.byref(li))
        return ((self.k.GetTickCount() - li.dwTime) & 0xFFFFFFFF) / 1000.0


# ----------------------------------------------------------------------------
# GUI  (layout B: dark data grid, one row per USER, sessions listed under it)
# ----------------------------------------------------------------------------
BG, PANEL, PANEL2, BLUE, TEAL = "#071B31", "#0B2A4A", "#0F3A63", "#1A4F80", "#2E8178"
FG, MUT = "#E8F1FA", "#BCD3E8"
TIER_FG = {TIER_MUST: "#FFB3AA", TIER_SUGG: "#F5CB75", TIER_KEEP: "#9CC8FA", TIER_PROT: "#7DE0CB"}
TIER_BG = {TIER_MUST: "#3A1F2C", TIER_SUGG: "#33301F", TIER_KEEP: "#0B2A4A", TIER_PROT: "#0C3333"}


def main():
    import tkinter as tk
    from tkinter import ttk, messagebox
    from datetime import date

    try:
        import ctypes
        ctypes.windll.shcore.SetProcessDpiAwareness(1)   # physical-pixel coordinates
    except Exception:
        pass

    cfg = load_config()
    today_s = date.today().isoformat()
    if cfg["protect_today"].get("date") != today_s:
        cfg["protect_today"] = {"date": today_s, "users": []}

    root = tk.Tk()
    root.title("Keyloop Session Ranker")
    root.geometry("1180x720")
    root.configure(bg=BG)

    try:
        win = Win32()
    except Exception:
        win = None

    class TkClip:
        def get(self):
            try:
                return root.clipboard_get()
            except tk.TclError:
                return None

        def set(self, text):
            root.clipboard_clear()
            if text is not None:
                root.clipboard_append(text)

    clip = TkClip()
    st = {"base": [], "snap_t": time.time(), "live": False, "last_clip": "",
          "error": "", "note": "", "groups": [], "last_cycle": 0.0, "warned": False,
          "open": set(), "seen": set()}

    # ---- theme ---------------------------------------------------------------
    sty = ttk.Style()
    try:
        sty.theme_use("clam")
    except tk.TclError:
        pass
    sty.configure(".", background=BG, foreground=FG, fieldbackground=PANEL2, font=("Segoe UI", 9))
    sty.configure("TFrame", background=BG)
    sty.configure("TLabel", background=BG, foreground=MUT)
    sty.configure("Mut.TLabel", foreground=MUT)
    sty.configure("TButton", background=PANEL2, foreground=FG, borderwidth=0, padding=(10, 5))
    sty.map("TButton", background=[("active", BLUE)])
    sty.configure("Accent.TButton", background=TEAL, foreground="#FFFFFF")
    sty.map("Accent.TButton", background=[("active", "#3AA090")])
    sty.configure("TCheckbutton", background=BG, foreground=FG)
    sty.configure("TEntry", fieldbackground=PANEL2, foreground=FG, insertcolor=FG)
    sty.configure("TSpinbox", fieldbackground=PANEL2, foreground=FG, arrowcolor=FG)
    sty.configure("TCombobox", fieldbackground=PANEL2, foreground=FG, arrowcolor=FG)
    sty.configure("Treeview", background=PANEL, fieldbackground=PANEL, foreground=FG,
                  rowheight=26, borderwidth=0)
    sty.configure("Treeview.Heading", background=PANEL2, foreground=MUT, relief="flat",
                  font=("Segoe UI", 9, "bold"))
    sty.map("Treeview", background=[("selected", BLUE)], foreground=[("selected", "#FFFFFF")])
    sty.configure("TScale", background=BG, troughcolor=PANEL2)

    src_var = tk.StringVar(value=cfg["source"])
    win_var = tk.StringVar(value=cfg["window_title"])
    interval_var = tk.IntVar(value=cfg["interval"])
    idle_var = tk.IntVar(value=cfg["idle_wait"])
    step_var = tk.IntVar(value=cfg["scroll_step"])
    slots_var = tk.IntVar(value=cfg["slots_manual"])
    max_var = tk.IntVar(value=cfg["max_sessions"])
    free_var = tk.IntVar(value=cfg["keep_free"])
    info_var = tk.StringVar(value="1) pick the Keyloop window  2) Set grid region  3) Refresh now  4) Start live")
    live_btn_var = tk.StringVar(value="Start live")
    region_var = tk.StringVar(value=f"region {cfg['region_off']}" if cfg["region_off"] else "no region")
    spots_var = tk.StringVar(value="")

    def geti(v, default=0):
        try:
            return int(v.get())
        except (tk.TclError, ValueError):
            return default

    def sync_cfg(*_):
        cfg["source"] = src_var.get()
        cfg["window_title"] = win_var.get()
        cfg["interval"] = max(5, geti(interval_var, 15))
        cfg["idle_wait"] = max(0, geti(idle_var, 2))
        cfg["scroll_step"] = max(1, geti(step_var, 4))
        cfg["slots_manual"] = geti(slots_var, 5)
        cfg["max_sessions"] = geti(max_var, 0)
        cfg["keep_free"] = geti(free_var, 2)
        save_config(cfg)
        redraw()

    # ---- toolbar 1: source / window / region ---------------------------------
    bar1 = ttk.Frame(root, padding=(10, 8, 10, 2))
    bar1.pack(fill="x")
    ttk.Label(bar1, text="Source").pack(side="left")
    ttk.Combobox(bar1, textvariable=src_var, state="readonly", width=24,
                 values=[SRC_AUTO, SRC_CLIP]).pack(side="left", padx=4)
    ttk.Label(bar1, text="Keyloop window").pack(side="left", padx=(8, 2))
    win_cb = ttk.Combobox(bar1, textvariable=win_var, width=34)
    win_cb.pack(side="left")

    def refresh_windows():
        if not win:
            info_var.set("Auto-scan needs Windows.")
            return
        try:
            win_cb["values"] = sorted({t for t, _ in win.list_windows()}, key=str.lower)
        except Exception as e:
            info_var.set(f"Can't list windows: {e}")

    ttk.Button(bar1, text="Refresh list", command=refresh_windows).pack(side="left", padx=4)

    def set_region():
        if not win:
            return
        hwnd = win.find(win_var.get())
        if not hwnd:
            info_var.set("Pick the Keyloop window first, then press Set grid region.")
            return
        win.focus(hwnd)
        root.after(500, lambda: open_overlay(hwnd))

    def open_overlay(hwnd):
        ov = tk.Toplevel(root)
        ov.attributes("-fullscreen", True)
        ov.attributes("-alpha", 0.25)
        ov.attributes("-topmost", True)
        c = tk.Canvas(ov, bg="black", highlightthickness=0, cursor="crosshair")
        c.pack(fill="both", expand=True)
        start, rect = [0, 0], [None]

        def down(e):
            start[:] = [e.x_root, e.y_root]
            rect[0] = c.create_rectangle(e.x, e.y, e.x, e.y, outline="red", width=2)

        def move(e):
            if rect[0]:
                c.coords(rect[0], start[0] - ov.winfo_rootx(), start[1] - ov.winfo_rooty(), e.x, e.y)

        def up(e):
            x0, y0, x1, y1 = start[0], start[1], e.x_root, e.y_root
            ov.destroy()
            if abs(x1 - x0) < 60 or abs(y1 - y0) < 60:
                info_var.set("Region too small - try again.")
                return
            left, top = win.rect(hwnd)[:2]
            cfg["region_off"] = [min(x0, x1) - left, min(y0, y1) - top, abs(x1 - x0), abs(y1 - y0)]
            region_var.set(f"region {cfg['region_off']}")
            save_config(cfg)
            info_var.set("Region saved. Press Refresh now to test one scan.")

        c.bind("<ButtonPress-1>", down)
        c.bind("<B1-Motion>", move)
        c.bind("<ButtonRelease-1>", up)
        ov.bind("<Escape>", lambda e: ov.destroy())
        info_var.set("Drag a box around the grid ROWS: skip the header row and the scrollbar (Esc cancels).")

    ttk.Button(bar1, text="Set grid region", command=set_region).pack(side="left")
    ttk.Label(bar1, textvariable=region_var).pack(side="left", padx=6)

    # ---- toolbar 2: live + capacity + actions ----------------------------------
    bar2 = ttk.Frame(root, padding=(10, 2, 10, 6))
    bar2.pack(fill="x")
    ttk.Button(bar2, textvariable=live_btn_var, width=11, style="Accent.TButton",
               command=lambda: toggle_live()).pack(side="left")
    ttk.Button(bar2, text="Refresh now", command=lambda: run_scan()).pack(side="left", padx=4)
    ttk.Label(bar2, text="every").pack(side="left", padx=(6, 2))
    ttk.Spinbox(bar2, from_=5, to=600, width=4, textvariable=interval_var,
                command=sync_cfg).pack(side="left")
    ttk.Label(bar2, text="s, when idle").pack(side="left", padx=(2, 2))
    ttk.Spinbox(bar2, from_=0, to=60, width=3, textvariable=idle_var,
                command=sync_cfg).pack(side="left")
    ttk.Label(bar2, text="s | scroll").pack(side="left", padx=(2, 2))
    ttk.Spinbox(bar2, from_=1, to=20, width=3, textvariable=step_var,
                command=sync_cfg).pack(side="left")
    ttk.Label(bar2, text="| Client spots").pack(side="left", padx=(8, 2))
    ttk.Spinbox(bar2, from_=0, to=999, width=4, textvariable=max_var,
                command=sync_cfg).pack(side="left")
    ttk.Label(bar2, text="keep free").pack(side="left", padx=(6, 2))
    ttk.Spinbox(bar2, from_=0, to=99, width=3, textvariable=free_var,
                command=sync_cfg).pack(side="left")
    ttk.Label(bar2, text="manual").pack(side="left", padx=(6, 2))
    ttk.Spinbox(bar2, from_=0, to=200, width=4, textvariable=slots_var,
                command=sync_cfg).pack(side="left")
    ttk.Button(bar2, text="Rules & protected users", command=lambda: open_rules()).pack(side="right")
    ttk.Button(bar2, text="Copy terminate list", command=lambda: copy_list()).pack(side="right", padx=4)
    for v in (interval_var, idle_var, step_var, max_var, free_var, slots_var, src_var, win_var):
        v.trace_add("write", sync_cfg)

    ttk.Label(root, textvariable=spots_var, font=("Segoe UI", 10, "bold"),
              foreground=FG, padding=(12, 0, 0, 4)).pack(fill="x")

    # ---- grid ------------------------------------------------------------------
    cols = ("order", "name", "user", "client", "idle", "cpu", "status", "score", "verdict")
    heads = ("#", "Name", "User ID", "Client", "Last accessed", "CPU", "Screen", "Score", "Verdict")
    widths = (40, 160, 70, 130, 100, 55, 90, 55, 330)
    status_lbl = ttk.Label(root, textvariable=info_var, anchor="w", padding=(10, 4))
    status_lbl.pack(fill="x", side="bottom")
    frame = ttk.Frame(root)
    frame.pack(fill="both", expand=True, padx=10, pady=(0, 2))
    tree = ttk.Treeview(frame, columns=cols, show="tree headings")
    tree.heading("#0", text="")
    tree.column("#0", width=26, stretch=False)
    for c, h, w in zip(cols, heads, widths):
        tree.heading(c, text=h)
        tree.column(c, width=w, anchor="w" if c in ("name", "client", "verdict") else "center")
    for t in TIER_ORDER:
        tree.tag_configure(t, background=TIER_BG[t], foreground=TIER_FG[t])
        tree.tag_configure(t + "_pick", background=TIER_BG[t], foreground=TIER_FG[t],
                           font=("Segoe UI", 9, "bold"))
    tree.tag_configure("child", foreground=MUT, background=PANEL)
    sb = ttk.Scrollbar(frame, orient="vertical", command=tree.yview)
    tree.configure(yscrollcommand=sb.set)
    sb.pack(side="right", fill="y")
    tree.pack(fill="both", expand=True)

    def on_toggle(_e=None):
        for iid in tree.get_children():
            if tree.item(iid, "open"):
                st["open"].add(iid)
            else:
                st["open"].discard(iid)

    tree.bind("<<TreeviewOpen>>", lambda e: root.after(10, on_toggle))
    tree.bind("<<TreeviewClose>>", lambda e: root.after(10, on_toggle))

    # ---- drawing ---------------------------------------------------------------
    def today_users():
        return cfg["protect_today"]["users"]

    def redraw():
        if not st["base"]:
            return
        elapsed = time.time() - st["snap_t"]
        groups = live_ranked(st["base"], elapsed, cfg, today_users())
        st["groups"] = groups
        slots = calc_slots(len(groups), cfg)
        sel = set(tree.selection())
        ypos = tree.yview()[0]
        tree.delete(*tree.get_children())
        for g in groups:
            multi = len(g.sessions) > 1
            first = g.sessions[0]
            tag = g.tier + ("_pick" if g.pick else "")
            order = str(g.order) if g.order else ("lock" if g.tier == TIER_PROT else "")
            verdict = TIER_LABEL[g.tier] + (f"  -  {g.reason}" if g.reason else "")
            new = g.user.lower() not in st["seen"]
            st["seen"].add(g.user.lower())
            if new and multi:
                st["open"].add(g.user.lower())
            tree.insert("", "end", iid=g.user.lower(), open=g.user.lower() in st["open"],
                        tags=(tag,), values=(
                            order, g.name, g.user,
                            f"{len(g.sessions)} sessions" if multi else first.client,
                            fmt_idle(first.idle_sec), fmt_cpu(first.cpu_sec), first.status or "-",
                            f"{g.score:.0f}", verdict))
            if multi:
                for s in g.sessions:
                    tree.insert(g.user.lower(), "end", iid=s.key, tags=("child",), values=(
                        "", "", "", s.client, fmt_idle(s.idle_sec), fmt_cpu(s.cpu_sec),
                        s.status or "-", f"{s.score:.0f}",
                        "working" if s.idle_sec < cfg["protect_idle_min"] * 60 else "idle"))
        keep = [k for k in sel if tree.exists(k)]
        if keep:
            tree.selection_set(keep)
        tree.yview_moveto(ypos)
        n_must = sum(g.tier == TIER_MUST for g in groups)
        n_pick = sum(g.pick for g in groups)
        n_prot = sum(g.tier == TIER_PROT for g in groups)
        mx = cfg["max_sessions"]
        if mx > 0:
            spots_var.set(f"Client spots {len(groups)} / {mx}  -  keep free {cfg['keep_free']}  -  "
                          f"take out {n_pick}" + (f"  ({n_must} must go)" if n_must else ""))
        else:
            spots_var.set(f"{len(groups)} users  -  manual {slots} slots  -  take out {n_pick}"
                          + (f"  ({n_must} must go)" if n_must else ""))
        extra = (f"  |  ! {st['error']}" if st["error"] else "") + \
                (f"  |  {st['note']}" if st["note"] else "")
        info_var.set(f"{len(st['base'])} sessions, {len(groups)} users ({n_prot} protected)  |  "
                     f"snapshot {int(elapsed)}s old  |  {'LIVE' if st['live'] else 'paused'}{extra}")
        root.title(f"Keyloop Session Ranker - {n_pick} to terminate" if n_pick
                   else "Keyloop Session Ranker - OK")

    def set_snapshot(sessions):
        if not sessions:
            return False
        st["base"], st["snap_t"], st["error"] = sessions, time.time(), ""
        redraw()
        return True

    def terminate_users():
        return [g for g in st["groups"] if g.pick]

    def copy_list():
        lines = []
        for g in terminate_users():
            who = f"{g.name} - {g.user}".lstrip(" -")
            lines.append(f"{who}  ({len(g.sessions)} session{'s' if len(g.sessions) > 1 else ''}: "
                         + ", ".join(s.client or "?" for s in g.sessions) + ")")
        clip.set("\n".join(lines))
        st["last_clip"] = clip.get() or ""
        info_var.set(f"Copied {len(lines)} users to clipboard")

    # ---- right-click protection --------------------------------------------------
    menu = tk.Menu(root, tearoff=0, bg=PANEL2, fg=FG, activebackground=BLUE, activeforeground="#FFF")
    ctx = {"user": ""}

    def user_of(iid):
        if not iid:
            return ""
        parent = tree.parent(iid)
        return tree.item(parent or iid, "values")[2]

    def never(user):
        if user and user.lower() not in [u.lower() for u in cfg["protected_users"]]:
            cfg["protected_users"].append(user)
            save_config(cfg)
        redraw()

    def unprotect(user):
        cfg["protected_users"] = [u for u in cfg["protected_users"] if u.lower() != user.lower()]
        cfg["protect_today"]["users"] = [u for u in today_users() if u.lower() != user.lower()]
        save_config(cfg)
        redraw()

    def today_only(user):
        if user and user.lower() not in [u.lower() for u in today_users()]:
            today_users().append(user)
            save_config(cfg)
        redraw()

    def popup(e):
        iid = tree.identify_row(e.y)
        if not iid:
            return
        tree.selection_set(iid)
        u = user_of(iid)
        ctx["user"] = u
        menu.delete(0, "end")
        locked = u.lower() in [x.lower() for x in cfg["protected_users"]] or \
            u.lower() in [x.lower() for x in today_users()]
        if locked:
            menu.add_command(label=f"Remove protection from {u}", command=lambda: unprotect(u))
        else:
            menu.add_command(label=f"Never terminate {u}", command=lambda: never(u))
            menu.add_command(label="Protect for today only", command=lambda: today_only(u))
        menu.add_separator()
        menu.add_command(label="Copy user code", command=lambda: clip.set(u))
        menu.tk_popup(e.x_root, e.y_root)

    tree.bind("<Button-3>", popup)

    # ---- live engine -------------------------------------------------------------
    def run_scan():
        if not win:
            info_var.set("Auto-scan needs Windows.")
            return
        st["last_cycle"] = time.time()
        info_var.set("Scanning Keyloop grid...")
        root.update_idletasks()
        try:
            sessions, warn = scan_cycle(win, grab_region,
                                        lambda im: ocr_image(im, cfg["ocr_lang"]),
                                        cfg["window_title"],
                                        cfg["region_off"], cfg["scroll_step"], cfg["max_pages"])
            set_snapshot(sessions)
            st["note"] = warn
        except Skip as e:
            st["note"] = str(e)
        except ImportError:
            st["error"] = "Pillow missing - run: pip install pillow"
        except Exception as e:
            st["error"] = str(e)
        redraw()
        if not st["base"]:
            info_var.set(st["error"] or st["note"] or "No data")

    def toggle_live():
        if st["live"]:
            st["live"] = False
            live_btn_var.set("Start live")
            return
        if cfg["source"] == SRC_AUTO and not st["warned"]:
            ok = messagebox.askokcancel(
                "Auto-scan",
                "Every few seconds (only while you're idle) this app will:\n\n"
                " - bring the Keyloop window forward\n"
                " - scroll the grid top to bottom with the mouse wheel, taking screenshots\n"
                " - put your window and mouse position back\n\n"
                "It never clicks or selects anything, and it skips while a "
                "Signal Process dialog is open.\n\nStart?")
            if not ok:
                return
            st["warned"] = True
        st["live"] = True
        live_btn_var.set("Stop live")
        st["last_cycle"] = 0.0

    def pump():
        if st["live"]:
            if cfg["source"] == SRC_CLIP:
                text = clip.get() or ""
                if text and text != st["last_clip"]:
                    st["last_clip"] = text
                    set_snapshot(parse_sessions(text))
            elif win and time.time() - st["last_cycle"] >= cfg["interval"]:
                wait = cfg["idle_wait"]
                try:
                    idle_ok = wait <= 0 or win.idle_seconds() >= wait
                except Exception:
                    idle_ok = True
                if idle_ok:
                    run_scan()
                else:
                    st["note"] = "waiting for you to stop typing/clicking"
        root.after(400, pump)

    def tick():
        redraw()
        root.after(1000, tick)

    # ---- Rules & protected users -------------------------------------------------
    def open_rules():
        top = tk.Toplevel(root)
        top.title("Rules & protected users")
        top.geometry("560x760")
        top.configure(bg=BG)
        f = ttk.Frame(top, padding=14)
        f.pack(fill="both", expand=True)
        V = {}

        def num_row(parent, key, label, width=7):
            r = ttk.Frame(parent)
            r.pack(fill="x", pady=2)
            ttk.Label(r, text=label, width=38).pack(side="left")
            v = tk.DoubleVar(value=cfg[key])
            V[key] = v
            ttk.Entry(r, textvariable=v, width=width).pack(side="left")

        def check(parent, key, label):
            v = tk.BooleanVar(value=cfg[key])
            V[key] = v
            ttk.Checkbutton(parent, text=label, variable=v).pack(anchor="w", pady=2)

        ttk.Label(f, text="MUST GO  (always shown)", foreground=TIER_FG[TIER_MUST],
                  font=("Segoe UI", 10, "bold")).pack(anchor="w")
        check(f, "must_go_enabled", "Idle on GB/HOME with almost no CPU = must go")
        scr = ttk.Frame(f)
        scr.pack(fill="x", pady=2)
        ttk.Label(scr, text="Screens (comma separated)", width=38).pack(side="left")
        scr_var = tk.StringVar(value=", ".join(cfg["must_go_screens"]))
        ttk.Entry(scr, textvariable=scr_var, width=22).pack(side="left")
        num_row(f, "must_go_idle_min", "Idle at least (minutes)")
        num_row(f, "must_go_cpu_sec", "CPU at most (seconds, 10 = 0:10)")
        check(f, "must_work_enabled", "Also: long idle on a work screen (SO, SM...) = must go")
        num_row(f, "must_work_idle_min", "   work screen idle at least (minutes)")
        num_row(f, "must_work_cpu_sec", "   work screen CPU at most (seconds)")
        ttk.Label(f, text="A user with several sessions is only listed as must go / suggested when ALL "
                          "their sessions qualify.", wraplength=520).pack(anchor="w", pady=(2, 8))

        ttk.Label(f, text="SCORING & CAPACITY", font=("Segoe UI", 10, "bold")).pack(anchor="w")
        for key, label in (("w_idle", "Weight: Last accessed"), ("w_status", "Weight: Screen"),
                           ("w_cpu", "Weight: CPU time"), ("idle_cap_min", "Idle minutes for max idle score"),
                           ("cpu_cap_sec", "CPU seconds for min CPU score"),
                           ("suggest_min_score", "Suggest users scoring at least"),
                           ("protect_idle_min", "Never suggest if active in last (min)")):
            num_row(f, key, label)

        ttk.Label(f, text="PROTECTED USERS  (one per line, * wildcard allowed, e.g. clock*)",
                  foreground=TIER_FG[TIER_PROT], font=("Segoe UI", 10, "bold")).pack(anchor="w", pady=(10, 0))
        check(f, "auto_protect_self", "Always protect my own session (client SELF)")
        users_t = tk.Text(f, height=6, bg=PANEL2, fg=FG, insertbackground=FG, relief="flat")
        users_t.insert("1.0", "\n".join(cfg["protected_users"]))
        users_t.pack(fill="x")
        ttk.Label(f, text="Screen scores  SCREEN = 0-100  (0 = protected, never terminated)").pack(anchor="w", pady=(8, 0))
        st_t = tk.Text(f, height=8, bg=PANEL2, fg=FG, insertbackground=FG, relief="flat")
        st_t.insert("1.0", "\n".join(f"{k or '(blank)'} = {v}" for k, v in cfg["status_scores"].items()))
        st_t.pack(fill="both", expand=True)
        lang_row = ttk.Frame(f)
        lang_row.pack(fill="x", pady=(6, 0))
        ttk.Label(lang_row, text="OCR language (eng, eng+ara)", width=38).pack(side="left")
        lang_var = tk.StringVar(value=cfg["ocr_lang"])
        ttk.Entry(lang_row, textvariable=lang_var, width=10).pack(side="left")

        def apply():
            for k, v in V.items():
                try:
                    val = v.get()
                except tk.TclError:
                    continue
                cfg[k] = val if isinstance(val, bool) else (int(val) if float(val).is_integer() else val)
            cfg["must_go_screens"] = [x.strip().upper() for x in scr_var.get().split(",") if x.strip()]
            cfg["ocr_lang"] = lang_var.get().strip() or "eng"
            cfg["protected_users"] = [u.strip() for u in users_t.get("1.0", "end").splitlines() if u.strip()]
            table = {}
            for line in st_t.get("1.0", "end").splitlines():
                if "=" in line:
                    k, v = line.split("=", 1)
                    k = k.strip()
                    try:
                        table["" if k == "(blank)" else k.upper()] = float(v)
                    except ValueError:
                        pass
            cfg["status_scores"] = table
            save_config(cfg)
            redraw()
            top.destroy()

        ttk.Button(f, text="Save", style="Accent.TButton", command=apply).pack(pady=8)

    refresh_windows()
    root.after(400, pump)
    root.after(1000, tick)
    root.mainloop()


if __name__ == "__main__":
    main()