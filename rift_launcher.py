from __future__ import annotations

import ast
import ctypes
import ctypes.wintypes
import heapq
import importlib.util
import os
import re
import subprocess
import sys
import time
import urllib.parse
import webbrowser
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

APP_NAME = "Rift Launcher"
MUTEX_NAME = "Local\\RiftLauncher.SplitDeckUI.v7"
WM_WAKE = 0x8000 + 0x65


def _msg_box(text: str, title: str = APP_NAME) -> None:
    if os.name != "nt":
        return
    try:
        fn = ctypes.windll.user32.MessageBoxW
        fn.argtypes = [ctypes.wintypes.HWND, ctypes.wintypes.LPCWSTR, ctypes.wintypes.LPCWSTR, ctypes.c_uint]
        fn.restype = ctypes.c_int
        fn(None, text, title, 0x10)
    except Exception:
        pass


def _ensure_admin() -> None:
    if os.name != "nt":
        return
    try:
        if ctypes.windll.shell32.IsUserAnAdmin():
            return
    except (AttributeError, OSError):
        pass

    if getattr(sys, "frozen", False):
        exe = sys.executable
        params = subprocess.list2cmdline(sys.argv[1:])
    else:
        exe = sys.executable
        params = subprocess.list2cmdline([os.path.abspath(sys.argv[0]), *sys.argv[1:]])

    try:
        shell32 = ctypes.windll.shell32
        shell32.ShellExecuteW.argtypes = [
            ctypes.wintypes.HWND,
            ctypes.wintypes.LPCWSTR,
            ctypes.wintypes.LPCWSTR,
            ctypes.wintypes.LPCWSTR,
            ctypes.wintypes.LPCWSTR,
            ctypes.c_int,
        ]
        shell32.ShellExecuteW.restype = ctypes.c_void_p
        res = shell32.ShellExecuteW(None, "runas", exe, params, None, 1)
    except Exception as exc:
        print(f"[ERROR] Admin elevation failed: {exc}")
        raise SystemExit(1)

    if res and res > 32:
        raise SystemExit(0)
    print("[ERROR] Administrator privileges were cancelled or denied.")
    raise SystemExit(1)


_ensure_admin()


def _ensure_deps() -> None:
    if getattr(sys, "frozen", False):
        return
    deps = {"PySide6": "PySide6", "keyboard": "keyboard"}
    missing = [pkg for mod, pkg in deps.items() if importlib.util.find_spec(mod) is None]
    if not missing:
        return
    print(f"[INFO] Installing missing packages: {', '.join(missing)}")
    subprocess.run(
        [sys.executable, "-m", "pip", "install", "--disable-pip-version-check", *missing],
        check=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )


_ensure_deps()

import keyboard
from PySide6.QtCore import (
    QEasingCurve,
    QEvent,
    QObject,
    QPoint,
    QPropertyAnimation,
    QRect,
    QRectF,
    QRunnable,
    QSize,
    QThreadPool,
    QTimer,
    Qt,
    Signal,
    Slot,
)
from PySide6.QtGui import (
    QColor,
    QFont,
    QGuiApplication,
    QLinearGradient,
    QPainter,
    QPainterPath,
    QPen,
)
from PySide6.QtWidgets import (
    QApplication,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMainWindow,
    QVBoxLayout,
    QWidget,
)

_MUTEX_HANDLE = None


def _try_focus_running() -> bool:
    global _MUTEX_HANDLE
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.CreateMutexW.argtypes = [ctypes.c_void_p, ctypes.wintypes.BOOL, ctypes.wintypes.LPCWSTR]
    k32.CreateMutexW.restype = ctypes.wintypes.HANDLE
    k32.CloseHandle.argtypes = [ctypes.wintypes.HANDLE]
    k32.CloseHandle.restype = ctypes.wintypes.BOOL
    ctypes.set_last_error(0)

    try:
        _MUTEX_HANDLE = k32.CreateMutexW(None, False, MUTEX_NAME)
        if not _MUTEX_HANDLE:
            raise ctypes.WinError(ctypes.get_last_error(), "CreateMutexW failed")
        if ctypes.get_last_error() != 183:
            return False

        u32 = ctypes.windll.user32
        u32.FindWindowW.argtypes = [ctypes.wintypes.LPCWSTR, ctypes.wintypes.LPCWSTR]
        u32.FindWindowW.restype = ctypes.wintypes.HWND
        u32.PostMessageW.argtypes = [ctypes.wintypes.HWND, ctypes.c_uint, ctypes.wintypes.WPARAM, ctypes.wintypes.LPARAM]
        u32.PostMessageW.restype = ctypes.wintypes.BOOL

        for _ in range(40):
            hwnd = u32.FindWindowW(None, APP_NAME)
            if hwnd and u32.PostMessageW(hwnd, WM_WAKE, 0, 0):
                k32.CloseHandle(_MUTEX_HANDLE)
                _MUTEX_HANDLE = None
                return True
            time.sleep(0.05)

        return False
    except Exception:
        if _MUTEX_HANDLE:
            try:
                k32.CloseHandle(_MUTEX_HANDLE)
            except Exception:
                pass
            _MUTEX_HANDLE = None
        raise


@dataclass(frozen=True)
class CommandEntry:
    title: str
    meta: str
    tag: str
    kind: str
    payload: str


class JobSignals(QObject):
    done = Signal(object)


class Job(QRunnable):
    def __init__(self, fn: Callable):
        super().__init__()
        self.setAutoDelete(True)
        self.fn = fn
        self.signals = JobSignals()

    @Slot()
    def run(self):
        try:
            self.signals.done.emit(self.fn())
        except Exception:
            self.signals.done.emit([])


def collect_apps() -> list[CommandEntry]:
    roots: list[Path] = []
    for env_var, rel in (
        ("APPDATA", "Microsoft/Windows/Start Menu/Programs"),
        ("PROGRAMDATA", "Microsoft/Windows/Start Menu/Programs"),
        ("USERPROFILE", "Desktop"),
        ("PUBLIC", "Desktop"),
    ):
        base = os.environ.get(env_var)
        if base:
            roots.append(Path(base) / rel)

    found: dict[str, CommandEntry] = {}
    scanned = 0
    for root in roots:
        if not root.is_dir():
            continue
        stack = [(root, 0)]
        while stack and len(found) < 3000 and scanned < 15000:
            folder, depth = stack.pop()
            try:
                with os.scandir(folder) as it:
                    for entry in it:
                        if len(found) >= 3000 or scanned >= 15000:
                            break
                        scanned += 1
                        try:
                            if entry.is_dir(follow_symlinks=False):
                                if depth < 7 and not entry.name.startswith("."):
                                    stack.append((Path(entry.path), depth + 1))
                            elif entry.is_file(follow_symlinks=False) and entry.name.casefold().endswith(".lnk"):
                                name = Path(entry.name).stem.replace("_", " ").strip()
                                if not name or name.casefold().startswith("uninstall"):
                                    continue
                                found.setdefault(
                                    name.casefold(),
                                    CommandEntry(name, "Launch application", "APP", "app", entry.path),
                                )
                        except (OSError, PermissionError):
                            continue
            except (OSError, PermissionError):
                continue
    return sorted(found.values(), key=lambda x: x.title.casefold())


def score_match(query: str, text: str) -> int:
    q, t = query.casefold().strip(), text.casefold()
    if not q:
        return 0
    if q == t:
        return 1000
    if t.startswith(q):
        return 820 - len(t)
    if q in t:
        return 600 - t.index(q) * 2
    pos = pts = run = 0
    prev = -2
    for ch in q:
        idx = t.find(ch, pos)
        if idx < 0:
            return -1
        run = run + 1 if idx == prev + 1 else 0
        word_hit = idx == 0 or t[idx - 1] in " _-."
        pts += 10 + (12 if word_hit else 0) + run * 3 - max(0, idx - pos)
        prev = idx
        pos = idx + 1
    return pts


def try_calc(expr: str) -> str | None:
    s = expr.strip()
    if not s or len(s) > 180 or not re.fullmatch(r"[\d\s.+\-*/()%]+", s) or not re.search(r"\d", s):
        return None
    ops = {
        ast.Add: lambda a, b: a + b,
        ast.Sub: lambda a, b: a - b,
        ast.Mult: lambda a, b: a * b,
        ast.Div: lambda a, b: a / b,
        ast.FloorDiv: lambda a, b: a // b,
        ast.Mod: lambda a, b: a % b,
    }
    uops = {ast.UAdd: lambda a: a, ast.USub: lambda a: -a}

    def run_node(node: ast.AST):
        if isinstance(node, ast.Expression):
            return run_node(node.body)
        if isinstance(node, ast.Constant) and type(node.value) in (int, float):
            if isinstance(node.value, int) and node.value.bit_length() > 256:
                raise ValueError()
            return node.value
        if isinstance(node, ast.BinOp) and type(node.op) in ops:
            l, r = run_node(node.left), run_node(node.right)
            if abs(l) > 1e12 or abs(r) > 1e12:
                raise ValueError()
            out = ops[type(node.op)](l, r)
            if abs(out) > 1e100:
                raise ValueError()
            return out
        if isinstance(node, ast.UnaryOp) and type(node.op) in uops:
            return uops[type(node.op)](run_node(node.operand))
        raise ValueError()

    try:
        val = run_node(ast.parse(s, mode="eval"))
        if isinstance(val, (int, float)) and abs(val) < 1e100:
            return f"{val:g}" if isinstance(val, float) else str(val)
    except Exception:
        return None
    return None


def is_url(s: str) -> bool:
    t = s.strip()
    if not t or " " in t:
        return False
    return bool(re.match(r"^(https?://|www\.)", t, re.I) or re.match(r"^[\w.-]+\.[a-z]{2,}(?::\d+)?(?:/.*)?$", t, re.I))


def build_commands(raw: str, apps: list[CommandEntry]) -> list[CommandEntry]:
    q = raw.strip()
    if not q:
        return []
    out: list[CommandEntry] = []

    matches = ((score_match(q, a.title), a) for a in apps if score_match(q, a.title) >= 0)
    for _, app in heapq.nsmallest(4, matches, key=lambda pair: (-pair[0], pair[1].title.casefold())):
        out.append(app)

    calc = try_calc(q)
    if calc is not None:
        out.append(CommandEntry(f"{q} = {calc}", "Copy result to clipboard", "CALC", "calc", calc))

    low = q.casefold()
    sys_cmds = {
        "shutdown": ("Shutdown PC", "Power off Windows"),
        "restart": ("Restart PC", "Reboot Windows"),
        "taskmgr": ("Task Manager", "Inspect running apps"),
        "lock": ("Lock Screen", "Lock workstation"),
    }
    if low in sys_cmds:
        title, meta = sys_cmds[low]
        out.append(CommandEntry(title, meta, "SYS", "command", low))

    if low == "google":
        out.append(CommandEntry("Google", "Open google.com", "URL", "url", "https://www.google.com"))
    elif low == "youtube":
        out.append(CommandEntry("YouTube", "Open youtube.com", "URL", "url", "https://www.youtube.com"))
    elif low.startswith(("yt ", "youtube ")):
        term = re.sub(r"^(yt|youtube)\s+", "", q, flags=re.I).strip()
        if term:
            out.append(CommandEntry(term, "Search on YouTube", "YT", "yt", term))
    elif low.startswith(("g ", "google ")):
        term = re.sub(r"^(g|google)\s+", "", q, flags=re.I).strip()
        if term:
            out.append(CommandEntry(term, "Search on Google", "WEB", "web", term))
    elif is_url(q):
        url = q if re.match(r"^https?://", q, re.I) else f"https://{q}"
        out.append(CommandEntry(url, "Open link", "URL", "url", url))

    if not out or (" " in q and not low.startswith(("yt ", "youtube ", "g ", "google "))):
        out.append(CommandEntry(q, "Search web", "WEB", "web", q))

    return out[:6]


def run_command(entry: CommandEntry) -> bool:
    k, p = entry.kind, entry.payload
    if k == "app":
        os.startfile(p)
        return True
    if k == "url":
        os.startfile(p)
        return True
    if k == "web":
        webbrowser.open("https://www.google.com/search?q=" + urllib.parse.quote_plus(p))
        return True
    if k == "yt":
        webbrowser.open("https://www.youtube.com/results?search_query=" + urllib.parse.quote_plus(p))
        return True
    if k == "calc":
        cb = QApplication.clipboard()
        if cb:
            cb.setText(p)
        return False
    if k == "command":
        cmds = {
            "shutdown": ["shutdown", "/s", "/t", "0"],
            "restart": ["shutdown", "/r", "/t", "0"],
            "taskmgr": ["taskmgr.exe"],
            "lock": ["rundll32.exe", "user32.dll,LockWorkStation"],
        }
        if p in cmds:
            subprocess.Popen(cmds[p], shell=False, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            return True
    return False


ACCENT_PALETTE = {
    "APP": ("#7AA2F7", "rgba(122, 162, 247, 36)", "Application"),
    "CALC": ("#73DACA", "rgba(115, 218, 202, 36)", "Instant Math"),
    "WEB": ("#E0AF68", "rgba(224, 175, 104, 36)", "Web Search"),
    "YT": ("#F7768E", "rgba(247, 118, 142, 36)", "YouTube"),
    "URL": ("#BB9AF7", "rgba(187, 154, 247, 36)", "Direct Link"),
    "SYS": ("#FF9E64", "rgba(255, 158, 100, 38)", "System Power"),
}


class DeckBackground(QFrame):
    """Rounded pill when collapsed, rounded deck when expanded — clean transparent outer area."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        self._expanded = False
        self._focused = False

    def set_state(self, expanded: bool, focused: bool):
        self._expanded = expanded
        self._focused = focused
        self.update()

    def paintEvent(self, event):
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)

        pad_x, pad_y = 10.0, 8.0
        rect = QRectF(
            pad_x,
            pad_y,
            max(12.0, self.width() - pad_x * 2.0),
            max(12.0, self.height() - pad_y * 2.0),
        )
        radius = rect.height() / 2.0 if not self._expanded else 28.0

        clip = QPainterPath()
        clip.addRoundedRect(rect, radius, radius)
        p.save()
        p.setClipPath(clip)

        v_grad = QLinearGradient(0, rect.top(), 0, rect.bottom())
        v_grad.setColorAt(0.00, QColor(124, 128, 136, 170))
        v_grad.setColorAt(0.22, QColor(20, 22, 27, 232))
        v_grad.setColorAt(0.55, QColor(12, 13, 17, 242))
        v_grad.setColorAt(0.86, QColor(36, 39, 46, 224))
        v_grad.setColorAt(1.00, QColor(152, 156, 165, 180))
        p.fillRect(rect, v_grad)

        h_grad = QLinearGradient(rect.left(), 0, rect.right(), 0)
        h_grad.setColorAt(0.00, QColor(190, 195, 205, 76))
        h_grad.setColorAt(0.16, QColor(16, 18, 22, 15))
        h_grad.setColorAt(0.84, QColor(16, 18, 22, 15))
        h_grad.setColorAt(1.00, QColor(190, 195, 205, 76))
        p.fillRect(rect, h_grad)

        if self._expanded:
            y_div = rect.top() + 64.0
            p.setPen(QPen(QColor(255, 255, 255, 26), 1.0))
            p.drawLine(QPoint(int(rect.left() + 18), int(y_div)), QPoint(int(rect.right() - 18), int(y_div)))

            x_split = rect.left() + rect.width() * 0.56
            p.drawLine(QPoint(int(x_split), int(y_div + 8)), QPoint(int(x_split), int(rect.bottom() - 34)))

            y_foot = rect.bottom() - 28.0
            p.setPen(QPen(QColor(255, 255, 255, 18), 1.0))
            p.drawLine(QPoint(int(rect.left() + 18), int(y_foot)), QPoint(int(rect.right() - 18), int(y_foot)))

        p.restore()

        rim = QColor(232, 236, 246, 132 if self._focused else 90)
        p.setPen(QPen(rim, 1.25))
        p.drawRoundedRect(rect.adjusted(0.6, 0.6, -0.6, -0.6), radius, radius)
        p.end()


class CommandTile(QWidget):
    def __init__(self, index: int, entry: CommandEntry, parent=None):
        super().__init__(parent)
        self.setFixedHeight(44)
        lay = QHBoxLayout(self)
        lay.setContentsMargins(10, 4, 10, 4)
        lay.setSpacing(9)

        accent_hex, soft_bg, _ = ACCENT_PALETTE.get(entry.tag, ("#C0CAF5", "rgba(255,255,255,24)", "Action"))

        dot = QLabel("●")
        dot.setFixedWidth(12)
        dot.setStyleSheet(f"color: {accent_hex}; font-size: 10px; background: transparent;")
        lay.addWidget(dot)

        title = QLabel(entry.title)
        title.setStyleSheet("color: #F4F6FB; font-size: 13px; font-weight: 600; background: transparent;")
        lay.addWidget(title, 1)

        num_badge = QLabel(str(index))
        num_badge.setAlignment(Qt.AlignmentFlag.AlignCenter)
        num_badge.setFixedSize(22, 20)
        num_badge.setStyleSheet(
            f"background: {soft_bg}; color: {accent_hex}; border-radius: 6px; "
            f"font-family: 'Consolas', monospace; font-size: 10px; font-weight: 700;"
        )
        lay.addWidget(num_badge)


class LivePreviewPane(QFrame):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.setStyleSheet("background: transparent; border: none;")
        lay = QVBoxLayout(self)
        lay.setContentsMargins(16, 14, 16, 12)
        lay.setSpacing(8)

        self.badge = QLabel("READY")
        self.badge.setFixedHeight(22)
        self.badge.setStyleSheet(
            "background: rgba(122, 162, 247, 36); color: #7AA2F7; border-radius: 6px; "
            "padding: 2px 8px; font-family: 'Consolas', monospace; font-size: 10px; font-weight: 700;"
        )
        lay.addWidget(self.badge, 0, Qt.AlignmentFlag.AlignLeft)

        self.headline = QLabel("")
        self.headline.setWordWrap(True)
        self.headline.setStyleSheet("color: #FFFFFF; font-size: 18px; font-weight: 700; background: transparent;")
        lay.addWidget(self.headline)

        self.subline = QLabel("")
        self.subline.setWordWrap(True)
        self.subline.setStyleSheet("color: rgba(205, 212, 226, 195); font-size: 12px; background: transparent;")
        lay.addWidget(self.subline)

        self.detail_box = QLabel("")
        self.detail_box.setWordWrap(True)
        self.detail_box.setStyleSheet(
            "background: rgba(255, 255, 255, 8); border: 1px solid rgba(255, 255, 255, 18); "
            "border-radius: 10px; padding: 8px 10px; color: rgba(220, 226, 238, 210); "
            "font-family: 'Consolas', monospace; font-size: 11px;"
        )
        lay.addWidget(self.detail_box)
        lay.addStretch(1)

    def show_entry(self, entry: CommandEntry | None):
        if entry is None:
            self.headline.setText("")
            self.subline.setText("")
            self.detail_box.setText("")
            return

        accent_hex, soft_bg, label = ACCENT_PALETTE.get(entry.tag, ("#C0CAF5", "rgba(255,255,255,24)", "Action"))
        self.badge.setText(f"{entry.tag} · {label.upper()}")
        self.badge.setStyleSheet(
            f"background: {soft_bg}; color: {accent_hex}; border-radius: 6px; "
            f"padding: 2px 8px; font-family: 'Consolas', monospace; font-size: 10px; font-weight: 700;"
        )

        if entry.kind == "calc":
            self.headline.setText(f"= {entry.payload}")
            self.headline.setStyleSheet(f"color: {accent_hex}; font-size: 26px; font-weight: 700; background: transparent;")
            self.subline.setText("Press Enter to copy exact result to clipboard.")
            self.detail_box.setText(f"Expression:\n{entry.title}")
        elif entry.kind == "app":
            self.headline.setText(entry.title)
            self.headline.setStyleSheet("color: #FFFFFF; font-size: 17px; font-weight: 700; background: transparent;")
            self.subline.setText("Windows Shortcut (.lnk)")
            self.detail_box.setText(entry.payload)
        elif entry.kind == "command":
            self.headline.setText(entry.title)
            self.headline.setStyleSheet(f"color: {accent_hex}; font-size: 18px; font-weight: 700; background: transparent;")
            self.subline.setText(entry.meta)
            self.detail_box.setText(f"System action: {entry.payload.upper()}\nExecutes immediately on Enter.")
        else:
            self.headline.setText(entry.title)
            self.headline.setStyleSheet("color: #FFFFFF; font-size: 16px; font-weight: 700; background: transparent;")
            self.subline.setText(entry.meta)
            self.detail_box.setText(entry.payload)


class RiftLauncher(QMainWindow):
    toggleSignal = Signal()
    hideSignal = Signal()

    def __init__(self):
        super().__init__()
        self.setWindowTitle(APP_NAME)
        self.setWindowFlags(
            Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.Tool
            | Qt.WindowType.WindowStaysOnTopHint
        )
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        self.setAutoFillBackground(False)

        self._w = 720
        self._bar_h = 80
        self._target_h = self._bar_h
        self._expanded = False
        self._focused = False

        self._anim = QPropertyAnimation(self, b"geometry", self)
        self._anim.setDuration(140)
        self._anim.setEasingCurve(QEasingCurve.Type.OutCubic)
        self.resize(self._w, self._bar_h)

        self._pool = QThreadPool.globalInstance()
        self._apps: list[CommandEntry] = []
        self._scanning = False
        self._active_job: Job | None = None

        self._user32 = None
        self._mouse_down: set[int] = set()
        if os.name == "nt":
            try:
                self._user32 = ctypes.windll.user32
                self._user32.GetAsyncKeyState.argtypes = [ctypes.c_int]
                self._user32.GetAsyncKeyState.restype = ctypes.c_short
                self._user32.GetCursorPos.argtypes = [ctypes.POINTER(ctypes.wintypes.POINT)]
                self._user32.GetCursorPos.restype = ctypes.wintypes.BOOL
            except Exception:
                self._user32 = None

        self._outside_timer = QTimer(self)
        self._outside_timer.setInterval(60)
        self._outside_timer.timeout.connect(self._poll_outside)

        self._debounce = QTimer(self)
        self._debounce.setSingleShot(True)
        self._debounce.setInterval(35)
        self._debounce.timeout.connect(self._refresh)

        self._build_ui()
        self.toggleSignal.connect(self.toggle)
        self.hideSignal.connect(self.hide)
        self.query.textChanged.connect(lambda _t: self._debounce.start())
        self.query.returnPressed.connect(self._trigger_current)
        self.list_view.itemActivated.connect(self._trigger_item)
        self.list_view.currentRowChanged.connect(self._sync_preview)
        self._start_scan()

    def _build_ui(self):
        self.canvas = DeckBackground()
        main_lay = QVBoxLayout(self.canvas)
        main_lay.setContentsMargins(22, 8, 22, 8)
        main_lay.setSpacing(0)

        top_bar = QFrame()
        top_bar.setFixedHeight(64)
        top_lay = QHBoxLayout(top_bar)
        top_lay.setContentsMargins(24, 0, 24, 0)
        top_lay.setSpacing(8)

        self.query = QLineEdit()
        self.query.setPlaceholderText("Search or Ask")
        self.query.setMaxLength(256)
        self.query.installEventFilter(self)
        top_lay.addWidget(self.query, 1)

        self.count_pill = QLabel("")
        self.count_pill.setStyleSheet(
            "color: rgba(210, 218, 235, 160); font-family: 'Consolas', monospace; "
            "font-size: 11px; background: transparent;"
        )
        top_lay.addWidget(self.count_pill, 0, Qt.AlignmentFlag.AlignVCenter)
        main_lay.addWidget(top_bar)

        self.deck_body = QFrame()
        self.deck_body.hide()
        body_lay = QHBoxLayout(self.deck_body)
        body_lay.setContentsMargins(6, 6, 6, 4)
        body_lay.setSpacing(8)

        self.list_view = QListWidget()
        self.list_view.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.list_view.setFrameShape(QFrame.Shape.NoFrame)
        self.list_view.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.list_view.setVerticalScrollMode(QListWidget.ScrollMode.ScrollPerPixel)
        body_lay.addWidget(self.list_view, 56)

        self.preview = LivePreviewPane()
        body_lay.addWidget(self.preview, 44)
        main_lay.addWidget(self.deck_body, 1)

        self.footer = QFrame()
        self.footer.setFixedHeight(26)
        self.footer.hide()
        foot_lay = QHBoxLayout(self.footer)
        foot_lay.setContentsMargins(12, 2, 12, 0)
        hint = QLabel("↑↓ Navigate   •   Enter Run   •   Esc Close")
        hint.setStyleSheet(
            "color: rgba(195, 204, 222, 150); font-family: 'Consolas', monospace; "
            "font-size: 10px; background: transparent;"
        )
        foot_lay.addWidget(hint)
        foot_lay.addStretch(1)
        main_lay.addWidget(self.footer)

        self.setCentralWidget(self.canvas)
        self.setStyleSheet("""
            QLineEdit {
                background: transparent;
                border: none;
                padding: 0;
                color: #F7F9FD;
                font-family: "Segoe UI", "SF Pro Display", sans-serif;
                font-size: 21px;
                selection-background-color: rgba(122, 162, 247, 95);
            }
            QLineEdit::placeholder {
                color: rgba(214, 218, 226, 175);
            }
            QListWidget {
                background: transparent;
                border: none;
                outline: none;
                padding: 2px;
            }
            QListWidget::item {
                border: 1px solid transparent;
                border-radius: 10px;
                margin: 2px 0;
                background: transparent;
            }
            QListWidget::item:selected {
                background: rgba(122, 162, 247, 30);
                border: 1px solid rgba(122, 162, 247, 70);
            }
            QListWidget::item:hover {
                background: rgba(255, 255, 255, 12);
            }
        """)
        self.canvas.set_state(self._expanded, self._focused)

    def _start_scan(self):
        if self._scanning:
            return
        self._scanning = True
        job = Job(collect_apps)
        self._active_job = job
        job.signals.done.connect(self._on_scan_done)
        self._pool.start(job)

    @Slot(object)
    def _on_scan_done(self, items):
        self._scanning = False
        self._active_job = None
        self._apps = items or []
        self._refresh()

    @Slot()
    def _refresh(self):
        entries = build_commands(self.query.text(), self._apps)
        self.list_view.clear()
        for idx, entry in enumerate(entries, start=1):
            item = QListWidgetItem()
            item.setSizeHint(QSize(370, 46))
            item.setData(Qt.ItemDataRole.UserRole, entry)
            self.list_view.addItem(item)
            self.list_view.setItemWidget(item, CommandTile(idx, entry))

        total = self.list_view.count()
        self.count_pill.setText(f"{total} hits" if total else "")
        if total > 0:
            self.list_view.setCurrentRow(0)
            self._sync_preview(0)
        else:
            self.preview.show_entry(None)
        self._resize_deck(total > 0)

    @Slot(int)
    def _sync_preview(self, row: int):
        if 0 <= row < self.list_view.count():
            item = self.list_view.item(row)
            entry = item.data(Qt.ItemDataRole.UserRole)
            if isinstance(entry, CommandEntry):
                self.preview.show_entry(entry)
                return
        self.preview.show_entry(None)

    def _resize_deck(self, expanded: bool):
        if expanded:
            self.deck_body.show()
            self.footer.show()
            target_h = self._bar_h + 318
        else:
            self.deck_body.hide()
            self.footer.hide()
            target_h = self._bar_h

        self._target_h = target_h
        self._expanded = expanded
        self.canvas.set_state(self._expanded, self._focused)

        if not self.isVisible() or self.height() == target_h:
            self.resize(self.width(), target_h)
            return

        start = self.geometry()
        end = QRect(start.x(), start.y(), self.width(), target_h)
        self._anim.stop()
        self._anim.setStartValue(start)
        self._anim.setEndValue(end)
        self._anim.start()

    @Slot()
    def _trigger_current(self):
        cur = self.list_view.currentItem()
        if cur:
            self._trigger_item(cur)

    @Slot(QListWidgetItem)
    def _trigger_item(self, item: QListWidgetItem):
        entry = item.data(Qt.ItemDataRole.UserRole)
        if isinstance(entry, CommandEntry):
            try:
                if run_command(entry):
                    self.hide()
            except Exception:
                pass

    def _center(self):
        scr = QGuiApplication.primaryScreen()
        if not scr:
            return
        geo = scr.availableGeometry()
        x = geo.x() + (geo.width() - self.width()) // 2
        y = geo.y() + int(geo.height() * 0.20)
        self.setGeometry(x, y, self.width(), self._target_h)

    def toggle(self):
        if self.isVisible():
            self.hide()
        else:
            self._refresh()
            self._center()
            self.show()
            self._focus_now()
            self.query.selectAll()

    def _wake(self):
        self._center()
        self.show()
        self._focus_now()
        self.query.selectAll()

    def _focus_now(self, retry: int = 0):
        if retry and not self.isVisible():
            return
        try:
            self.showNormal()
            self.raise_()
            self.activateWindow()
            self.query.setFocus(Qt.FocusReason.ActiveWindowFocusReason)

            if os.name == "nt":
                hwnd = int(self.winId())
                u32 = ctypes.windll.user32
                k32 = ctypes.windll.kernel32
                u32.GetForegroundWindow.restype = ctypes.wintypes.HWND
                u32.GetWindowThreadProcessId.argtypes = [ctypes.wintypes.HWND, ctypes.POINTER(ctypes.wintypes.DWORD)]
                u32.GetWindowThreadProcessId.restype = ctypes.wintypes.DWORD
                u32.AttachThreadInput.argtypes = [ctypes.wintypes.DWORD, ctypes.wintypes.DWORD, ctypes.wintypes.BOOL]
                u32.ShowWindow.argtypes = [ctypes.wintypes.HWND, ctypes.c_int]
                u32.ShowWindow.restype = ctypes.wintypes.BOOL
                u32.SetForegroundWindow.argtypes = [ctypes.wintypes.HWND]
                u32.SetForegroundWindow.restype = ctypes.wintypes.BOOL
                u32.BringWindowToTop.argtypes = [ctypes.wintypes.HWND]
                u32.BringWindowToTop.restype = ctypes.wintypes.BOOL
                u32.SetActiveWindow.argtypes = [ctypes.wintypes.HWND]
                u32.SetActiveWindow.restype = ctypes.wintypes.HWND
                u32.SetFocus.argtypes = [ctypes.wintypes.HWND]
                u32.SetFocus.restype = ctypes.wintypes.HWND
                k32.GetCurrentThreadId.restype = ctypes.wintypes.DWORD

                fg = u32.GetForegroundWindow()
                fg_tid = u32.GetWindowThreadProcessId(fg, None) if fg else 0
                cur_tid = k32.GetCurrentThreadId()
                attached = bool(fg_tid and fg_tid != cur_tid and u32.AttachThreadInput(cur_tid, fg_tid, True))
                try:
                    u32.ShowWindow(hwnd, 9)
                    u32.BringWindowToTop(hwnd)
                    u32.SetForegroundWindow(hwnd)
                    u32.SetActiveWindow(hwnd)
                    u32.SetFocus(hwnd)
                finally:
                    if attached:
                        u32.AttachThreadInput(cur_tid, fg_tid, False)

            self.query.setFocus(Qt.FocusReason.ActiveWindowFocusReason)
            if not self.isActiveWindow() and retry < 3:
                QTimer.singleShot(35, lambda: self._focus_now(retry + 1))
        except Exception:
            pass

    def _poll_outside(self):
        if not self.isVisible() or self._user32 is None:
            return
        try:
            keys = (0x01, 0x02, 0x04, 0x05, 0x06)
            down: set[int] = set()
            hit = False
            for vk in keys:
                st = self._user32.GetAsyncKeyState(vk)
                if st & 0x8000:
                    down.add(vk)
                if (st & 0x8000 and vk not in self._mouse_down) or (st & 0x0001):
                    hit = True
            if hit:
                pt = ctypes.wintypes.POINT()
                if self._user32.GetCursorPos(ctypes.byref(pt)):
                    if not self.frameGeometry().contains(QPoint(pt.x, pt.y)):
                        self.hide()
            self._mouse_down = down
        except Exception:
            self._mouse_down.clear()

    def hide(self):
        self._outside_timer.stop()
        super().hide()

    def showEvent(self, event):
        super().showEvent(event)
        if self._user32 is not None:
            try:
                self._mouse_down = {k for k in (0x01, 0x02, 0x04, 0x05, 0x06) if self._user32.GetAsyncKeyState(k) & 0x8000}
                self._outside_timer.start()
            except Exception:
                self._outside_timer.stop()

    def nativeEvent(self, event_type, message):
        try:
            msg = ctypes.cast(int(message), ctypes.POINTER(ctypes.wintypes.MSG)).contents
            if msg.message == WM_WAKE:
                QTimer.singleShot(0, self._wake)
                return True, 0
        except Exception:
            pass
        try:
            return super().nativeEvent(event_type, message)
        except Exception:
            return False, 0

    def eventFilter(self, watched, event):
        if watched is self.query and event.type() in (QEvent.Type.FocusIn, QEvent.Type.FocusOut):
            self._focused = event.type() == QEvent.Type.FocusIn
            self.canvas.set_state(self._expanded, self._focused)
        if watched is self.query and event.type() == QEvent.Type.KeyPress:
            if event.key() == Qt.Key.Key_Escape:
                self.hide()
                return True
            if event.key() in (Qt.Key.Key_Down, Qt.Key.Key_Up) and self.list_view.count() > 0:
                step = 1 if event.key() == Qt.Key.Key_Down else -1
                self.list_view.setCurrentRow((self.list_view.currentRow() + step) % self.list_view.count())
                return True
        return super().eventFilter(watched, event)


def main() -> int:
    print("[1/4] Checking platform & single instance...")
    if os.name != "nt":
        print("[ERROR] Windows only.")
        return 1

    try:
        if _try_focus_running():
            print("[INFO] Another instance was already running and woken up.")
            return 0
    except Exception as exc:
        print(f"[ERROR] Single-instance check failed: {exc}")
        return 1

    print("[2/4] Creating Qt application & window...")
    app = QApplication(sys.argv)
    app.setApplicationName(APP_NAME)
    app.setFont(QFont("Segoe UI", 10))
    win = RiftLauncher()

    print("[3/4] Registering hotkeys...")
    hotkey_ok = False
    try:
        keyboard.add_hotkey("alt+space", win.toggleSignal.emit, suppress=True)
        keyboard.add_hotkey("esc", win.hideSignal.emit, suppress=False)
        hotkey_ok = True
        print("[OK] Hotkeys registered (Alt+Space to toggle). Showing window now...")
    except Exception as exc:
        print(f"[WARN] Hotkey failed ({exc}). Showing window directly so you can use it.")

    QTimer.singleShot(50, win._wake)
    if not hotkey_ok:
        win.query.setToolTip("Alt+Space hook failed; window shown directly.")

    print("[4/4] Entering event loop...")
    code = app.exec()
    print(f"[EXIT] App exited with code {code}")

    try:
        keyboard.unhook_all_hotkeys()
    except Exception:
        pass
    return code


if __name__ == "__main__":
    raise SystemExit(main())