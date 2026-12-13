# -*- coding: utf-8 -*-
"""
Epson Scan 2 换纸提醒 (Scan Paper Watchdog)

扫描完成后：扬声器无缝循环报警 + 屏幕上方无边框置顶横幅闪烁。
再次按下扫描 / 点击横幅上的「消音」/ 按 Ctrl+Alt+M -> 停止报警并关闭横幅。

纯 Python 标准库 + ctypes 调用原生 Win32 API，无第三方依赖。
用法：
    pythonw.exe scan_watchdog.py          正常启动（托盘常驻）
    python scan_watchdog.py --selftest    逻辑自检（不启动界面）
    python scan_watchdog.py --test-banner 显示 5 秒横幅后退出（用于验证界面/声音）
"""
import ctypes
import ctypes.wintypes as w
import json
import math
import os
import re
import sys
import time
import traceback
from ctypes import POINTER, byref, sizeof
import epson_monitor

IS_WIN = sys.platform == "win32"
if not IS_WIN:
    sys.exit("只能运行在 Windows 上")

# ----------------------------------------------------------------------------
# 路径 / 配置
# ----------------------------------------------------------------------------
FROZEN = getattr(sys, "frozen", False)


def app_dir():
    if FROZEN:
        return os.path.dirname(os.path.abspath(sys.executable))
    return os.path.dirname(os.path.abspath(__file__))


APP_DIR = app_dir()
CONFIG_PATH = os.path.join(APP_DIR, "config.json")
LOG_PATH = os.path.join(APP_DIR, "scan_watchdog.log")
DEFAULT_WAV = os.path.join(APP_DIR, "alarm.wav")
APP_NAME = "EpsonScanPaperAlarm"


def out(msg="", **kw):
    """安全输出：打包成 --noconsole 的 exe 时 sys.stdout 可能为 None"""
    try:
        sys.stdout.write(str(msg) + "\n")
        sys.stdout.flush()
    except Exception:
        pass


def log(msg):
    line = "%s  %s" % (time.strftime("%Y-%m-%d %H:%M:%S"), msg)
    try:
        with open(LOG_PATH, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except Exception:
        pass
    if "--verbose" in sys.argv:
        try:
            out(line, flush=True)
        except Exception:
            pass


def default_config():
    docs = os.path.join(os.path.expanduser("~"), "Documents")
    return {
        "watch_dir": docs if os.path.isdir(docs) else os.path.expanduser("~"),
        "wav_path": DEFAULT_WAV,
        "exts": [".jpg", ".jpeg", ".png", ".pdf", ".tif", ".tiff", ".bmp"],
        "settle_ms": 1200,
        "min_size": 1024,
        "poll_ms": 80,
        "flash_ms": 320,
        "auto_mute_min": 0,
        "all_screens": True,
        "autostart": False,
        "hotkey": True,
        # ---- 检测方式：窗口状态为主（实测 Epson Scan 2 es2launcher.exe）----
        "mode": "window",                 # "window" | "file"
        "win_event_hook": True,           # WinEvent 即时唤醒（窗口创建/销毁）
        "window_poll_ms": 80,
        "min_scan_ms": 250,               # 短于此的窗口变化视为抖动
        "finish_hold_ms": 400,            # 进度框消失后稳定多久算扫描结束
        "start_cooldown_ms": 1200,        # 结束后这段时间忽略新窗口，避免保存对话框误触发
        "target_exes": ["es2launcher", "epsonscan2", "epson scan 2", "escndv", "eeventmanager"],
        "main_title_keywords": ["epson scan 2"],
        "progress_titles": ["进程", "progress", "scanning", "正在扫描", "扫描中", "読み取り", "処理中"],
        "progress_texts": ["正在扫描", "scanning", "扫描中", "読み取り"],
        # ---- 旧文件检测（兼容保留，默认不用于触发）----
        "epson_keywords": ["escndv", "epsonscan2", "epson scan 2", "escan2", "eeventmanager", "epson"],
        "progress_keywords": ["scanning", "progress", "正在扫描", "扫描中", "读取中", "読取", "読み取り"],
    }


def load_config():
    cfg = default_config()
    try:
        if os.path.isfile(CONFIG_PATH):
            with open(CONFIG_PATH, "r", encoding="utf-8") as f:
                cfg.update(json.load(f))
    except Exception as e:
        log("读取配置失败: %r" % (e,))
    return cfg


def save_config(cfg):
    try:
        with open(CONFIG_PATH, "w", encoding="utf-8") as f:
            json.dump(cfg, f, ensure_ascii=False, indent=2)
        return True
    except Exception as e:
        log("保存配置失败: %r" % (e,))
        return False


# ----------------------------------------------------------------------------
# Win32 基础声明
# ----------------------------------------------------------------------------
u32 = ctypes.WinDLL("user32", use_last_error=True)
k32 = ctypes.WinDLL("kernel32", use_last_error=True)
g32 = ctypes.WinDLL("gdi32", use_last_error=True)
sh32 = ctypes.WinDLL("shell32", use_last_error=True)
cm32 = ctypes.WinDLL("comdlg32", use_last_error=True)
mm32 = ctypes.WinDLL("winmm", use_last_error=True)
ol32 = ctypes.WinDLL("ole32", use_last_error=True)

HWND = w.HWND
HDC = w.HDC
HICON = w.HICON
HBRUSH = w.HBRUSH
HINSTANCE = w.HINSTANCE
HMENU = w.HMENU
HANDLE = w.HANDLE
DWORD = w.DWORD
UINT = w.UINT
BOOL = w.BOOL
LPCWSTR = w.LPCWSTR
LPWSTR = w.LPWSTR
WPARAM = ctypes.c_size_t
LPARAM = ctypes.c_ssize_t
LRESULT = ctypes.c_ssize_t
LPVOID = ctypes.c_void_p

WNDPROC = ctypes.WINFUNCTYPE(LRESULT, HWND, UINT, WPARAM, LPARAM)
WNDENUMPROC = ctypes.WINFUNCTYPE(BOOL, HWND, LPARAM)
MONITORENUMPROC = ctypes.WINFUNCTYPE(BOOL, LPVOID, HDC, POINTER(w.RECT), LPARAM)
TIMERPROC = LPVOID


class WNDCLASSEXW(ctypes.Structure):
    _fields_ = [
        ("cbSize", UINT), ("style", UINT), ("lpfnWndProc", WNDPROC),
        ("cbClsExtra", ctypes.c_int), ("cbWndExtra", ctypes.c_int),
        ("hInstance", HINSTANCE), ("hIcon", HICON), ("hCursor", HANDLE),
        ("hbrBackground", HBRUSH), ("lpszMenuName", LPCWSTR),
        ("lpszClassName", LPCWSTR), ("hIconSm", HICON),
    ]


class POINT(ctypes.Structure):
    _fields_ = [("x", ctypes.c_long), ("y", ctypes.c_long)]


class MSG(ctypes.Structure):
    _fields_ = [
        ("hwnd", HWND), ("message", UINT), ("wParam", WPARAM),
        ("lParam", LPARAM), ("time", DWORD), ("pt", POINT), ("lPrivate", DWORD),
    ]


class PAINTSTRUCT(ctypes.Structure):
    _fields_ = [
        ("hdc", HDC), ("fErase", BOOL), ("rcPaint", w.RECT),
        ("fRestore", BOOL), ("fIncUpdate", BOOL), ("rgbReserved", ctypes.c_byte * 32),
    ]


class NOTIFYICONDATAW(ctypes.Structure):
    _fields_ = [
        ("cbSize", DWORD), ("hWnd", HWND), ("uID", UINT), ("uFlags", UINT),
        ("uCallbackMessage", UINT), ("hIcon", HICON),
        ("szTip", ctypes.c_wchar * 128), ("dwState", DWORD), ("dwStateMask", DWORD),
        ("szInfo", ctypes.c_wchar * 256),
        ("uTimeoutOrVersion", UINT),
        ("szInfoTitle", ctypes.c_wchar * 64), ("dwInfoFlags", DWORD),
        ("guidItem", ctypes.c_byte * 16), ("hBalloonIcon", HICON),
    ]


class BROWSEINFOW(ctypes.Structure):
    _fields_ = [
        ("hwndOwner", HWND), ("pidlRoot", LPVOID), ("pszDisplayName", LPVOID),
        ("lpszTitle", LPCWSTR), ("ulFlags", UINT), ("lpfn", LPVOID),
        ("lParam", LPARAM), ("iImage", ctypes.c_int),
    ]


class OPENFILENAMEW(ctypes.Structure):
    _fields_ = [
        ("lStructSize", DWORD), ("hwndOwner", HWND), ("hInstance", HINSTANCE),
        ("lpstrFilter", LPCWSTR), ("lpstrCustomFilter", LPWSTR),
        ("nMaxCustFilter", DWORD), ("nFilterIndex", DWORD),
        ("lpstrFile", LPVOID), ("nMaxFile", DWORD),
        ("lpstrFileTitle", LPVOID), ("nMaxFileTitle", DWORD),
        ("lpstrInitialDir", LPCWSTR), ("lpstrTitle", LPCWSTR),
        ("Flags", DWORD), ("nFileOffset", ctypes.c_ushort),
        ("nFileExtension", ctypes.c_ushort), ("lpstrDefExt", LPCWSTR),
        ("lCustData", LPARAM), ("lpfnHook", LPVOID), ("lpTemplateName", LPCWSTR),
        ("pvReserved", LPVOID), ("dwReserved", DWORD), ("FlagsEx", DWORD),
    ]


class MONITORINFO(ctypes.Structure):
    _fields_ = [
        ("cbSize", DWORD), ("rcMonitor", w.RECT), ("rcWork", w.RECT), ("dwFlags", DWORD),
    ]


def _decl(dll, name, restype, argtypes):
    fn = getattr(dll, name)
    fn.restype = restype
    fn.argtypes = argtypes
    return fn


DefWindowProcW = _decl(u32, "DefWindowProcW", LRESULT, [HWND, UINT, WPARAM, LPARAM])
RegisterClassExW = _decl(u32, "RegisterClassExW", ctypes.c_ushort, [POINTER(WNDCLASSEXW)])
CreateWindowExW = _decl(u32, "CreateWindowExW", HWND,
                        [DWORD, LPCWSTR, LPCWSTR, DWORD, ctypes.c_int, ctypes.c_int,
                         ctypes.c_int, ctypes.c_int, HWND, HMENU, HINSTANCE, LPVOID])
DestroyWindow = _decl(u32, "DestroyWindow", BOOL, [HWND])
ShowWindow = _decl(u32, "ShowWindow", BOOL, [HWND, ctypes.c_int])
SetWindowTextW = _decl(u32, "SetWindowTextW", BOOL, [HWND, LPCWSTR])
GetMessageW = _decl(u32, "GetMessageW", BOOL, [POINTER(MSG), HWND, UINT, UINT])
TranslateMessage = _decl(u32, "TranslateMessage", BOOL, [POINTER(MSG)])
DispatchMessageW = _decl(u32, "DispatchMessageW", LRESULT, [POINTER(MSG)])
PostQuitMessage = _decl(u32, "PostQuitMessage", None, [ctypes.c_int])
PostMessageW = _decl(u32, "PostMessageW", BOOL, [HWND, UINT, WPARAM, LPARAM])
SendMessageW = _decl(u32, "SendMessageW", LRESULT, [HWND, UINT, WPARAM, LPARAM])
SetTimer = _decl(u32, "SetTimer", ctypes.c_size_t, [HWND, ctypes.c_size_t, UINT, TIMERPROC])
KillTimer = _decl(u32, "KillTimer", BOOL, [HWND, ctypes.c_size_t])
SetForegroundWindow = _decl(u32, "SetForegroundWindow", BOOL, [HWND])
BringWindowToTop = _decl(u32, "BringWindowToTop", BOOL, [HWND])
SetWindowPos = _decl(u32, "SetWindowPos", BOOL,
                     [HWND, HWND, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, UINT])
MoveWindow = _decl(u32, "MoveWindow", BOOL,
                   [HWND, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, BOOL])
InvalidateRect = _decl(u32, "InvalidateRect", BOOL, [HWND, POINTER(w.RECT), BOOL])
GetClientRect = _decl(u32, "GetClientRect", BOOL, [HWND, POINTER(w.RECT)])
BeginPaint = _decl(u32, "BeginPaint", HDC, [HWND, POINTER(PAINTSTRUCT)])
EndPaint = _decl(u32, "EndPaint", BOOL, [HWND, POINTER(PAINTSTRUCT)])
FillRect = _decl(u32, "FillRect", ctypes.c_int, [HDC, POINTER(w.RECT), HBRUSH])
DrawTextW = _decl(u32, "DrawTextW", ctypes.c_int, [HDC, LPCWSTR, ctypes.c_int, POINTER(w.RECT), UINT])
SetBkMode = _decl(g32, "SetBkMode", ctypes.c_int, [HDC, ctypes.c_int])
SetTextColor = _decl(g32, "SetTextColor", DWORD, [HDC, DWORD])
CreateSolidBrush = _decl(g32, "CreateSolidBrush", HBRUSH, [DWORD])
CreateFontW = _decl(g32, "CreateFontW", LPVOID,
                    [ctypes.c_int] * 5 + [DWORD] * 8 + [LPCWSTR])
SelectObject = _decl(g32, "SelectObject", LPVOID, [HDC, LPVOID])
DeleteObject = _decl(g32, "DeleteObject", BOOL, [LPVOID])
EnumWindows = _decl(u32, "EnumWindows", BOOL, [WNDENUMPROC, LPARAM])
GetWindowThreadProcessId = _decl(u32, "GetWindowThreadProcessId", DWORD, [HWND, POINTER(DWORD)])
IsWindowEnabled = _decl(u32, "IsWindowEnabled", BOOL, [HWND])
IsWindowVisible = _decl(u32, "IsWindowVisible", BOOL, [HWND])
GetWindowTextW = _decl(u32, "GetWindowTextW", ctypes.c_int, [HWND, LPWSTR, ctypes.c_int])
GetClassNameW = _decl(u32, "GetClassNameW", ctypes.c_int, [HWND, LPWSTR, ctypes.c_int])
GetCursorPos = _decl(u32, "GetCursorPos", BOOL, [POINTER(POINT)])
CreatePopupMenu = _decl(u32, "CreatePopupMenu", HMENU, [])
AppendMenuW = _decl(u32, "AppendMenuW", BOOL, [HMENU, UINT, ctypes.c_size_t, LPCWSTR])
DestroyMenu = _decl(u32, "DestroyMenu", BOOL, [HMENU])
TrackPopupMenu = _decl(u32, "TrackPopupMenu", ctypes.c_int,
                       [HMENU, UINT, ctypes.c_int, ctypes.c_int, ctypes.c_int, HWND, POINTER(w.RECT)])
LoadIconW = _decl(u32, "LoadIconW", HICON, [HINSTANCE, LPVOID])
RegisterHotKey = _decl(u32, "RegisterHotKey", BOOL, [HWND, ctypes.c_int, UINT, UINT])
UnregisterHotKey = _decl(u32, "UnregisterHotKey", BOOL, [HWND, ctypes.c_int])
MessageBoxW = _decl(u32, "MessageBoxW", ctypes.c_int, [HWND, LPCWSTR, LPCWSTR, UINT])
Shell_NotifyIconW = _decl(sh32, "Shell_NotifyIconW", BOOL, [DWORD, POINTER(NOTIFYICONDATAW)])
SHBrowseForFolderW = _decl(sh32, "SHBrowseForFolderW", LPVOID, [POINTER(BROWSEINFOW)])
SHGetPathFromIDListW = _decl(sh32, "SHGetPathFromIDListW", BOOL, [LPVOID, LPWSTR])
CoTaskMemFree = _decl(ol32, "CoTaskMemFree", None, [LPVOID])
GetOpenFileNameW = _decl(cm32, "GetOpenFileNameW", BOOL, [POINTER(OPENFILENAMEW)])
PlaySoundW = _decl(mm32, "PlaySoundW", BOOL, [LPCWSTR, HINSTANCE, DWORD])
EnumDisplayMonitors = _decl(u32, "EnumDisplayMonitors", BOOL,
                            [HDC, POINTER(w.RECT), MONITORENUMPROC, LPARAM])
GetMonitorInfoW = _decl(u32, "GetMonitorInfoW", BOOL, [LPVOID, POINTER(MONITORINFO)])
GetModuleHandleW = _decl(k32, "GetModuleHandleW", HINSTANCE, [LPCWSTR])
OpenProcess = _decl(k32, "OpenProcess", HANDLE, [DWORD, BOOL, DWORD])
QueryFullProcessImageNameW = _decl(k32, "QueryFullProcessImageNameW", BOOL,
                                   [HANDLE, DWORD, LPWSTR, POINTER(DWORD)])
CloseHandle = _decl(k32, "CloseHandle", BOOL, [HANDLE])
CreateMutexW = _decl(k32, "CreateMutexW", HANDLE, [LPVOID, BOOL, LPCWSTR])
GetLastError = _decl(k32, "GetLastError", DWORD, [])
GetSystemMetrics = _decl(u32, "GetSystemMetrics", ctypes.c_int, [ctypes.c_int])
FindWindowW = _decl(u32, "FindWindowW", HWND, [LPCWSTR, LPCWSTR])

HINST = GetModuleHandleW(None)

# 常量
WM_DESTROY, WM_CLOSE, WM_PAINT, WM_TIMER, WM_COMMAND, WM_KEYDOWN = 0x0002, 0x0010, 0x000F, 0x0113, 0x0111, 0x0100
WM_HOTKEY, WM_SETFONT, WM_APP = 0x0312, 0x0030, 0x8000
WM_RBUTTONUP, WM_LBUTTONDBLCLK, WM_LBUTTONUP = 0x0205, 0x0203, 0x0202
TRAY_MSG = WM_APP + 1
STOP_MSG = WM_APP + 2
RESAMPLE_MSG = WM_APP + 3
TIMER_POLL, TIMER_FLASH = 1, 2
WS_POPUP, WS_CHILD, WS_VISIBLE, WS_OVERLAPPEDWINDOW = 0x80000000, 0x40000000, 0x10000000, 0x00CF0000
WS_EX_TOPMOST, WS_EX_TOOLWINDOW, WS_EX_LAYERED = 0x00000008, 0x00000080, 0x00080000
BS_PUSHBUTTON, BS_FLAT = 0x00000000, 0x00008000
HWND_TOPMOST = ctypes.c_void_p(-1)
SWP_NOMOVE, SWP_NOSIZE, SWP_SHOWWINDOW = 0x0002, 0x0001, 0x0040
SW_SHOW, SW_HIDE = 5, 0
DT_CENTER, DT_VCENTER, DT_SINGLELINE, DT_LEFT, DT_END_ELLIPSIS = 0x0001, 0x0004, 0x0020, 0x0000, 0x8000
TRANSPARENT = 1
MF_STRING, MF_GRAYED, MF_DISABLED, MF_SEPARATOR, MF_POPUP, MF_CHECKED = 0x0000, 0x0001, 0x0002, 0x0800, 0x0010, 0x0008
TPM_RETURNCMD, TPM_RIGHTBUTTON, TPM_LEFTBUTTON = 0x0100, 0x0002, 0x0000
NIM_ADD, NIM_MODIFY, NIM_DELETE = 0, 1, 2
NIF_MESSAGE, NIF_ICON, NIF_TIP, NIF_INFO = 0x1, 0x2, 0x4, 0x10
SND_ASYNC, SND_NODEFAULT, SND_LOOP, SND_FILENAME = 0x0001, 0x0002, 0x0008, 0x00020000
MOD_ALT, MOD_CONTROL, MOD_NOREPEAT = 0x0001, 0x0002, 0x4000
BIF_RETURNONLYFSDIRS, BIF_NEWDIALOGSTYLE, BIF_EDITBOX = 0x0001, 0x0040, 0x0010
OFN_FILEMUSTEXIST, OFN_HIDEREADONLY, OFN_EXPLORER, OFN_PATHMUSTEXIST = 0x1000, 0x0004, 0x80000, 0x0800
PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
MB_OK, MB_ICONINFORMATION, MB_ICONWARNING = 0, 0x40, 0x30
IDI_EXCLAMATION = 32515

# 菜单 ID
ID_STATUS, ID_MUTE, ID_TEST, ID_PAUSE, ID_FOLDER, ID_WAV = 1000, 1001, 1002, 1003, 1004, 1005
ID_RELOAD, ID_OPENCFG, ID_ABOUT, ID_EXIT = 1006, 1007, 1008, 1009
ID_SETTLE_800, ID_SETTLE_1200, ID_SETTLE_2000 = 1100, 1101, 1102
ID_AUTO_OFF, ID_AUTO_1, ID_AUTO_3, ID_AUTO_5 = 1200, 1201, 1202, 1203
ID_SCREEN_ALL, ID_SCREEN_PRIMARY, ID_AUTOSTART, ID_HOTKEY = 1300, 1301, 1302, 1303
ID_MODE_WINDOW, ID_MODE_FILE, ID_REBIND, ID_WINSTATUS = 1500, 1501, 1502, 1503
ID_BANNER_MUTE = 2001

# 全局引用，防止 ctypes 回调被 GC
_CALLBACKS = {}


def rgb(r, g, b):
    return (b << 16) | (g << 8) | r


def lo_word(v):
    return int(v) & 0xFFFF


def safe_call(fn, *a):
    try:
        return fn(*a)
    except Exception:
        log("Win32 调用异常: %s\n%s" % (getattr(fn, "__name__", fn), traceback.format_exc()))
        return None


# ----------------------------------------------------------------------------
# 声音：PlaySound SND_LOOP|SND_ASYNC 由驱动层无缝循环（wav 已做头尾相接）
# ----------------------------------------------------------------------------
class AlarmSound(object):
    def __init__(self, cfg):
        self.cfg = cfg
        self.playing = False

    def start(self):
        path = self.cfg.get("wav_path") or DEFAULT_WAV
        if not os.path.isfile(path):
            log("报警音文件不存在: %s" % path)
            return False
        self.stop()
        ok = PlaySoundW(path, None, SND_ASYNC | SND_NODEFAULT | SND_LOOP | SND_FILENAME)
        self.playing = bool(ok)
        if not ok:
            log("PlaySound 启动失败, err=%d path=%s" % (GetLastError(), path))
        else:
            log("报警开始循环播放: %s" % path)
        return self.playing

    def stop(self):
        if self.playing:
            PlaySoundW(None, None, 0)
            self.playing = False
            log("报警停止")


# ----------------------------------------------------------------------------
# 状态机：文件变化检测 + Epson 窗口活动检测
# ----------------------------------------------------------------------------
def unlocked(path):
    """文件是否写完（可独占打开）"""
    try:
        with open(path, "r+b"):
            pass
        return True
    except OSError:
        return False
    except Exception:
        return False


class Watchdog(object):
    def __init__(self, cfg):
        self.cfg = cfg
        self.baseline = {}
        self.dirty = set()
        self.last_change = 0.0
        self.last_completed_file = ""
        self.state = "IDLE"          # IDLE / ALARM / PAUSED
        self.alarm_since = 0.0
        self.known_hwnds = set()
        self.main_enabled = None
        self.win_baseline_done = False
        self.proc_cache = {}
        self.wm = epson_monitor.EpsonMonitor(cfg, log_fn=log)
        self.rebuild_baseline()

    def set_cfg(self, cfg):
        self.cfg = cfg
        if getattr(self, "wm", None):
            self.wm.set_cfg(cfg)
        self.rebuild_baseline()

    def rebuild_baseline(self):
        self.baseline = self.snapshot()
        self.dirty.clear()
        self.last_change = 0.0

    def snapshot(self):
        d = self.cfg.get("watch_dir", "")
        exts = tuple(x.lower() for x in self.cfg.get("exts", []))
        out = {}
        if not d or not os.path.isdir(d):
            return out
        try:
            with os.scandir(d) as it:
                for e in it:
                    try:
                        if not e.is_file():
                            continue
                        if exts and not e.name.lower().endswith(exts):
                            continue
                        st = e.stat()
                        out[e.path] = (st.st_size, st.st_mtime_ns)
                    except OSError:
                        continue
        except OSError as ex:
            log("扫描目录读取失败: %s %r" % (d, ex))
        return out

    def check_files(self, now):
        """返回 (has_new_path, completed_file)"""
        cur = self.snapshot()
        exts = tuple(x.lower() for x in self.cfg.get("exts", []))
        new_paths = [p for p in cur if p not in self.baseline]
        changed = [p for p in cur if p not in self.baseline or cur[p] != self.baseline[p]]
        self.baseline = cur
        if changed:
            self.dirty.update(changed)
            self.last_change = now
        completed = ""
        if self.dirty and (now - self.last_change) * 1000.0 >= float(self.cfg.get("settle_ms", 1200)):
            minsz = int(self.cfg.get("min_size", 1024))
            ready = []
            for p in list(self.dirty):
                try:
                    sz = os.path.getsize(p)
                except OSError:
                    sz = 0
                if sz >= minsz and unlocked(p):
                    ready.append(p)
                elif not os.path.exists(p):
                    self.dirty.discard(p)
            if ready:
                completed = max(ready, key=lambda p: os.path.getmtime(p))
                self.last_completed_file = completed
                self.dirty.clear()
        return bool(new_paths), completed

    # ---- Epson 窗口活动（用于「再次按下扫描」的早期信号） ----
    def _proc_name(self, pid):
        if pid in self.proc_cache:
            return self.proc_cache[pid]
        name = ""
        h = OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        if h:
            try:
                buf = ctypes.create_unicode_buffer(1024)
                sz = DWORD(1024)
                if QueryFullProcessImageNameW(h, 0, buf, byref(sz)):
                    name = os.path.basename(buf.value).lower()
            finally:
                CloseHandle(h)
        if len(self.proc_cache) > 256:
            self.proc_cache.clear()
        self.proc_cache[pid] = name
        return name

    def scan_windows(self):
        found = []
        kws = [x.lower() for x in self.cfg.get("epson_keywords", [])]
        progs = [x.lower() for x in self.cfg.get("progress_keywords", [])]

        def cb(hwnd, lparam):
            try:
                if not IsWindowVisible(hwnd):
                    return True
                pid = DWORD(0)
                GetWindowThreadProcessId(hwnd, byref(pid))
                pname = self._proc_name(pid.value)
                tb = ctypes.create_unicode_buffer(512)
                GetWindowTextW(hwnd, tb, 512)
                title = tb.value or ""
                cb2 = ctypes.create_unicode_buffer(256)
                GetClassNameW(hwnd, cb2, 256)
                cls = cb2.value or ""
                hay = (pname + " " + title + " " + cls).lower()
                if any(k in hay for k in kws):
                    found.append((int(hwnd or 0), title, cls, bool(IsWindowEnabled(hwnd)), pname))
            except Exception:
                pass
            return True

        c = WNDENUMPROC(cb)
        _CALLBACKS["enum_windows"] = c
        try:
            EnumWindows(c, 0)
        except Exception as e:
            log("EnumWindows 异常: %r" % (e,))
        return found

    def check_windows(self):
        wins = self.scan_windows()
        handles = set(x[0] for x in wins)
        titles = " ".join(x[1].lower() for x in wins)
        progs = [x.lower() for x in self.cfg.get("progress_keywords", [])]
        started = False

        if not self.win_baseline_done:
            self.known_hwnds = handles
            enabled = [x[3] for x in wins if "epson scan 2" in (x[1].lower() + x[2].lower())]
            self.main_enabled = enabled[0] if enabled else None
            self.win_baseline_done = True
            return False

        # 1) Epson 进程出现新的顶层窗口（通常是「正在扫描」进度框）
        new = handles - self.known_hwnds
        if new:
            started = True
        # 2) 标题命中进度关键字
        if any(p in titles for p in progs):
            started = True
        # 3) 主窗口被模态进度框禁用
        enabled = [x[3] for x in wins if "epson scan 2" in (x[1].lower() + x[2].lower())]
        cur_enabled = enabled[0] if enabled else None
        if self.main_enabled is True and cur_enabled is False:
            started = True
        self.known_hwnds = handles
        self.main_enabled = cur_enabled
        return started

    def _auto_mute(self, now, events):
        auto = int(self.cfg.get("auto_mute_min", 0) or 0)
        if auto > 0 and self.state == "ALARM" and (now - self.alarm_since) >= auto * 60:
            events.append(("mute", "超时自动消音"))

    def tick(self, now=None):
        """返回事件列表: ('alarm', 说明) / ('mute', 原因)

        主模式 window：只看 Epson Scan 2 窗口状态，完全不依赖扫描文件。
        兼容模式 file：旧的文件写入检测。
        """
        now = time.time() if now is None else now
        events = []
        if self.state == "PAUSED":
            return events

        if self.cfg.get("mode", "window") == "window":
            for kind, payload in self.wm.check(now):
                if kind == "scan_started":
                    if self.state == "ALARM":
                        events.append(("mute", "检测到再次按下扫描"))
                    else:
                        log("扫描开始: %s" % payload)
                elif kind == "scan_finished":
                    log("扫描结束: %s" % payload)
                    events.append(("alarm", "Epson Scan 2 扫描结束"))
            self._auto_mute(now, events)
        else:
            has_new, completed = self.check_files(now)
            win_started = self.check_windows()
            if self.state == "ALARM":
                if win_started:
                    events.append(("mute", "检测到再次扫描"))
                elif has_new:
                    events.append(("mute", "检测到新扫描文件"))
            elif completed:
                events.append(("alarm", completed))
            self._auto_mute(now, events)
        return events

    def alarm(self, now=None):
        self.state = "ALARM"
        self.alarm_since = time.time() if now is None else now

    def mute(self):
        # 只解除报警状态，保留对「正在写入的新文件」的跟踪：
        # 换纸后按下扫描时会先消音，等这一页写完仍需再次提醒。
        self.state = "IDLE"


# ----------------------------------------------------------------------------
# 开机自启
# ----------------------------------------------------------------------------
def autostart_enabled():
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER,
                            r"Software\Microsoft\Windows\CurrentVersion\Run") as k:
            v, _ = winreg.QueryValueEx(k, APP_NAME)
            return bool(v)
    except Exception:
        return False


def set_autostart(on):
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER,
                            r"Software\Microsoft\Windows\CurrentVersion\Run",
                            0, winreg.KEY_ALL_ACCESS) as k:
            if on:
                vbs = os.path.join(APP_DIR, "启动.vbs")
                if os.path.isfile(vbs):
                    value = 'wscript.exe "%s"' % vbs
                else:
                    pyw = sys.executable
                    if pyw.lower().endswith("python.exe"):
                        cand = pyw[:-10] + "pythonw.exe"
                        if os.path.isfile(cand):
                            pyw = cand
                    value = '"%s" "%s"' % (pyw, os.path.join(APP_DIR, "scan_watchdog.py"))
                winreg.SetValueEx(k, APP_NAME, 0, winreg.REG_SZ, value)
            else:
                try:
                    winreg.DeleteValue(k, APP_NAME)
                except OSError:
                    pass
        return True
    except Exception as e:
        log("设置开机自启失败: %r" % (e,))
        return False


# ----------------------------------------------------------------------------
# 系统对话框：文件夹 / 文件选择
# ----------------------------------------------------------------------------
def pick_folder(owner, title="选择 Epson Scan 2 的扫描保存文件夹"):
    disp = ctypes.create_unicode_buffer(260)
    bi = BROWSEINFOW()
    bi.hwndOwner = owner
    bi.pidlRoot = None
    bi.pszDisplayName = ctypes.cast(disp, ctypes.c_void_p)
    bi.lpszTitle = title
    bi.ulFlags = BIF_RETURNONLYFSDIRS | BIF_NEWDIALOGSTYLE | BIF_EDITBOX
    bi.lpfn = None
    bi.lParam = 0
    bi.iImage = 0
    pidl = SHBrowseForFolderW(byref(bi))
    if not pidl:
        return None
    try:
        path = ctypes.create_unicode_buffer(1024)
        if SHGetPathFromIDListW(pidl, path):
            return path.value
    finally:
        CoTaskMemFree(pidl)
    return None


def pick_wav(owner):
    buf = ctypes.create_unicode_buffer(1024)
    ofn = OPENFILENAMEW()
    ofn.lStructSize = sizeof(OPENFILENAMEW)
    ofn.hwndOwner = owner
    ofn.lpstrFilter = "WAV 声音文件\0*.wav\0所有文件\0*.*\0\0"
    ofn.lpstrFile = ctypes.cast(buf, ctypes.c_void_p)
    ofn.nMaxFile = 1024
    ofn.lpstrTitle = "选择报警声音（WAV，需头尾相接以便无缝循环）"
    ofn.lpstrInitialDir = APP_DIR
    ofn.Flags = OFN_FILEMUSTEXIST | OFN_HIDEREADONLY | OFN_EXPLORER | OFN_PATHMUSTEXIST
    return buf.value if GetOpenFileNameW(byref(ofn)) else None


# ----------------------------------------------------------------------------
# 横幅窗口
# ----------------------------------------------------------------------------
BANNER_CLASS = "ScanPaperAlarmBanner"


def screen_rects(all_screens=True):
    rects = []

    def cb(hmon, hdc, lprc, lp):
        mi = MONITORINFO()
        mi.cbSize = sizeof(MONITORINFO)
        if GetMonitorInfoW(hmon, byref(mi)):
            r = mi.rcMonitor
            rects.append((r.left, r.top, r.right, r.bottom))
        return True

    c = MONITORENUMPROC(cb)
    _CALLBACKS["enum_monitors"] = c
    EnumDisplayMonitors(None, None, c, 0)
    if not rects:
        rects.append((0, 0, GetSystemMetrics(0), GetSystemMetrics(1)))
    if not all_screens:
        rects = [rects[0]]
    return rects


class Banner(object):
    """一块屏幕顶部的无边框置顶闪烁横幅"""
    FLASH_COLORS = [
        (rgb(211, 47, 47), rgb(255, 255, 255), rgb(255, 235, 59)),   # 红底白字
        (rgb(255, 214, 0), rgb(24, 24, 24), rgb(211, 47, 47)),       # 黄底黑字
    ]

    def __init__(self, app, rect):
        self.app = app
        self.rect = rect
        self.hwnd = None
        self.btn = None
        self.flash_index = 0
        self.font_big = None
        self.font_small = None
        self.font_btn = None
        left, top, right, bottom = rect
        scr_w = right - left
        width = min(int(scr_w * 0.94), 1500)
        height = 122
        x = left + (scr_w - width) // 2
        y = top + 10
        self.hwnd = CreateWindowExW(
            WS_EX_TOPMOST | WS_EX_TOOLWINDOW,
            BANNER_CLASS, "扫描完成 - 请换纸",
            WS_POPUP | WS_VISIBLE, x, y, width, height,
            None, None, HINST, None)
        if not self.hwnd:
            log("横幅窗口创建失败 err=%d" % GetLastError())
            return
        self.font_big = CreateFontW(-40, 0, 0, 0, 700, 0, 0, 0, 1, 0, 0, 0, 0, "Microsoft YaHei UI")
        self.font_small = CreateFontW(-18, 0, 0, 0, 400, 0, 0, 0, 1, 0, 0, 0, 0, "Microsoft YaHei UI")
        self.font_btn = CreateFontW(-20, 0, 0, 0, 700, 0, 0, 0, 1, 0, 0, 0, 0, "Microsoft YaHei UI")
        self.btn = CreateWindowExW(0, "BUTTON", "消音 (M)",
                                   WS_CHILD | WS_VISIBLE | BS_PUSHBUTTON | BS_FLAT,
                                   width - 210, 30, 180, 62,
                                   self.hwnd, ctypes.c_void_p(ID_BANNER_MUTE), HINST, None)
        if self.btn and self.font_btn:
            SendMessageW(self.btn, WM_SETFONT, self.font_btn, 1)
        app.banners[int(self.hwnd)] = self
        SetWindowPos(self.hwnd, HWND_TOPMOST, 0, 0, 0, 0, SWP_NOMOVE | SWP_NOSIZE | SWP_SHOWWINDOW)
        SetTimer(self.hwnd, TIMER_FLASH, int(app.cfg.get("flash_ms", 320)), None)
        InvalidateRect(self.hwnd, None, True)

    def flash(self):
        self.flash_index = 1 - self.flash_index
        InvalidateRect(self.hwnd, None, True)
        if self.btn:
            InvalidateRect(self.btn, None, True)

    def paint(self, hwnd):
        ps = PAINTSTRUCT()
        hdc = BeginPaint(hwnd, byref(ps))
        if not hdc:
            return
        try:
            bg, fg, accent = self.FLASH_COLORS[self.flash_index]
            rc = w.RECT()
            GetClientRect(hwnd, byref(rc))
            brush = CreateSolidBrush(bg)
            FillRect(hdc, byref(rc), brush)
            DeleteObject(brush)
            # 左侧强调条
            bar = w.RECT(0, 0, 12, rc.bottom)
            b2 = CreateSolidBrush(accent)
            FillRect(hdc, byref(bar), b2)
            DeleteObject(b2)
            SetBkMode(hdc, TRANSPARENT)
            SetTextColor(hdc, fg)

            title_rect = w.RECT(38, 8, rc.right - 230, 62)
            old = SelectObject(hdc, self.font_big)
            DrawTextW(hdc, "扫描完成 · 请换纸！", -1, byref(title_rect),
                      DT_LEFT | DT_VCENTER | DT_SINGLELINE)

            sub = self.app.subtitle
            sub_rect = w.RECT(40, 66, rc.right - 230, 110)
            SelectObject(hdc, self.font_small)
            DrawTextW(hdc, sub, -1, byref(sub_rect), DT_LEFT | DT_VCENTER | DT_SINGLELINE | DT_END_ELLIPSIS)
            SelectObject(hdc, old)
        finally:
            EndPaint(hwnd, byref(ps))

    def destroy(self):
        if self.hwnd:
            KillTimer(self.hwnd, TIMER_FLASH)
            DestroyWindow(self.hwnd)
            self.app.banners.pop(int(self.hwnd), None)
            self.hwnd = None
        for f in (self.font_big, self.font_small, self.font_btn):
            if f:
                DeleteObject(f)
        self.font_big = self.font_small = self.font_btn = None


# ----------------------------------------------------------------------------
# 主应用：隐藏消息窗口 + 托盘 + 消息循环
# ----------------------------------------------------------------------------
HIDDEN_CLASS = "ScanPaperAlarmHost"


class App(object):
    def __init__(self):
        self.cfg = load_config()
        self.watchdog = Watchdog(self.cfg)
        self.sound = AlarmSound(self.cfg)
        self.banners = {}
        self.hwnd = None
        self.subtitle = ""
        self.paused = False
        self.tray_added = False
        self.hotkey_ok = False
        self.mutex = None

    # ---------- 报警 / 消音 ----------
    def start_alarm(self, filename=""):
        if self.sound.playing:
            return
        if filename and os.path.sep in filename:
            self.subtitle = "已保存：%s   ·   换纸后按下扫描，或点右侧【消音】" % os.path.basename(filename)
        else:
            self.subtitle = "Epson Scan 2 扫描结束   ·   换纸后按扫描，或点右侧【消音】"
        self.sound.start()
        self.watchdog.alarm()
        self.show_banners()
        self.update_tray_tip("报警中：请换纸！")

    def mute(self, reason="手动消音"):
        log("消音: %s" % reason)
        self.sound.stop()
        self.watchdog.mute()
        self.hide_banners()
        self.update_tray_tip("监听中：%s" % self.cfg.get("watch_dir", ""))

    def show_banners(self):
        self.hide_banners()
        for r in screen_rects(bool(self.cfg.get("all_screens", True))):
            Banner(self, r)

    def hide_banners(self):
        for b in list(self.banners.values()):
            b.destroy()
        self.banners.clear()

    # ---------- 托盘 ----------
    def add_tray(self):
        nid = NOTIFYICONDATAW()
        nid.cbSize = sizeof(NOTIFYICONDATAW)
        nid.hWnd = self.hwnd
        nid.uID = 1
        nid.uFlags = NIF_MESSAGE | NIF_ICON | NIF_TIP
        nid.uCallbackMessage = TRAY_MSG
        nid.hIcon = LoadIconW(None, ctypes.c_void_p(IDI_EXCLAMATION))
        nid.szTip = "Epson 换纸提醒 - 监听中"
        Shell_NotifyIconW(NIM_ADD, byref(nid))
        self.tray_added = True

    def update_tray_tip(self, text):
        if not self.tray_added:
            return
        nid = NOTIFYICONDATAW()
        nid.cbSize = sizeof(NOTIFYICONDATAW)
        nid.hWnd = self.hwnd
        nid.uID = 1
        nid.uFlags = NIF_TIP
        nid.szTip = text[:127]
        Shell_NotifyIconW(NIM_MODIFY, byref(nid))

    def remove_tray(self):
        if self.tray_added:
            nid = NOTIFYICONDATAW()
            nid.cbSize = sizeof(NOTIFYICONDATAW)
            nid.hWnd = self.hwnd
            nid.uID = 1
            Shell_NotifyIconW(NIM_DELETE, byref(nid))
            self.tray_added = False

    # ---------- 菜单 ----------
    def show_menu(self):
        m = CreatePopupMenu()
        if not m:
            return
        try:
            state = "已暂停" if self.paused else ("报警中" if self.sound.playing else "监听中")
            AppendMenuW(m, MF_STRING | MF_GRAYED | MF_DISABLED, ID_STATUS, "状态：" + state)
            AppendMenuW(m, MF_STRING | MF_GRAYED | MF_DISABLED, ID_WINSTATUS,
                        "Epson 窗口：" + self.watchdog.wm.describe())
            AppendMenuW(m, MF_SEPARATOR, 0, None)
            AppendMenuW(m, MF_STRING, ID_MUTE, "立即消音")
            AppendMenuW(m, MF_STRING, ID_TEST, "测试报警 / 试听声音")
            AppendMenuW(m, MF_STRING, ID_PAUSE, "恢复监听" if self.paused else "暂停监听")
            AppendMenuW(m, MF_SEPARATOR, 0, None)

            folder = self.cfg.get("watch_dir", "")
            AppendMenuW(m, MF_STRING, ID_FOLDER, "扫描目录(仅旧文件模式)：" + (folder[-40:] or "未设置"))
            AppendMenuW(m, MF_STRING, ID_WAV, "报警声音：" + os.path.basename(self.cfg.get("wav_path", "") or "未设置"))
            AppendMenuW(m, MF_SEPARATOR, 0, None)

            sub0 = CreatePopupMenu()
            mode = self.cfg.get("mode", "window")
            AppendMenuW(sub0, MF_STRING | (MF_CHECKED if mode == "window" else 0),
                        ID_MODE_WINDOW, "窗口状态（推荐，实测）")
            AppendMenuW(sub0, MF_STRING | (MF_CHECKED if mode == "file" else 0),
                        ID_MODE_FILE, "扫描文件写入（旧方式）")
            AppendMenuW(m, MF_POPUP, sub0, "检测方式")
            AppendMenuW(m, MF_STRING, ID_REBIND, "重新识别 Epson 窗口")
            AppendMenuW(m, MF_SEPARATOR, 0, None)

            sub1 = CreatePopupMenu()
            for label, mid, val in (("0.8 秒", ID_SETTLE_800, 800), ("1.2 秒（推荐）", ID_SETTLE_1200, 1200),
                                    ("2.0 秒", ID_SETTLE_2000, 2000)):
                AppendMenuW(sub1, MF_STRING | (MF_CHECKED if int(self.cfg.get("settle_ms", 1200)) == val else 0),
                            mid, label)
            AppendMenuW(m, MF_POPUP, sub1, "写入完成判定（仅文件模式）")

            sub2 = CreatePopupMenu()
            cur = int(self.cfg.get("auto_mute_min", 0) or 0)
            for label, mid, val in (("不自动消音", ID_AUTO_OFF, 0), ("1 分钟", ID_AUTO_1, 1),
                                    ("3 分钟", ID_AUTO_3, 3), ("5 分钟", ID_AUTO_5, 5)):
                AppendMenuW(sub2, MF_STRING | (MF_CHECKED if cur == val else 0), mid, label)
            AppendMenuW(m, MF_POPUP, sub2, "超时自动消音")

            sub3 = CreatePopupMenu()
            allscr = bool(self.cfg.get("all_screens", True))
            hk = bool(self.cfg.get("hotkey", True))
            as_ = autostart_enabled()
            AppendMenuW(sub3, MF_STRING | (MF_CHECKED if allscr else 0), ID_SCREEN_ALL, "所有显示器都显示横幅")
            AppendMenuW(sub3, MF_STRING | (MF_CHECKED if not allscr else 0), ID_SCREEN_PRIMARY, "仅主显示器")
            AppendMenuW(sub3, MF_SEPARATOR, 0, None)
            AppendMenuW(sub3, MF_STRING | (MF_CHECKED if hk else 0), ID_HOTKEY, "全局热键 Ctrl+Alt+M 消音")
            AppendMenuW(sub3, MF_STRING | (MF_CHECKED if as_ else 0), ID_AUTOSTART, "开机自动启动")
            AppendMenuW(m, MF_POPUP, sub3, "选项")
            AppendMenuW(m, MF_SEPARATOR, 0, None)
            AppendMenuW(m, MF_STRING, ID_RELOAD, "重新载入配置")
            AppendMenuW(m, MF_STRING, ID_OPENCFG, "打开配置文件")
            AppendMenuW(m, MF_STRING, ID_ABOUT, "使用说明")
            AppendMenuW(m, MF_STRING, ID_EXIT, "退出")

            pt = POINT()
            GetCursorPos(byref(pt))
            SetForegroundWindow(self.hwnd)
            cmd = TrackPopupMenu(m, TPM_RETURNCMD | TPM_RIGHTBUTTON, pt.x, pt.y, 0, self.hwnd, None)
            PostMessageW(self.hwnd, 0, 0, 0)
            if cmd:
                self.on_command(int(cmd))
        finally:
            DestroyMenu(m)

    def on_command(self, cmd):
        if cmd == ID_MUTE or cmd == ID_BANNER_MUTE:
            self.mute("横幅/托盘按钮")
        elif cmd == ID_TEST:
            if self.sound.playing:
                self.mute("测试结束")
            else:
                self.mute("测试前复位")
                self.start_alarm("测试报警")
        elif cmd == ID_PAUSE:
            self.paused = not self.paused
            self.watchdog.state = "PAUSED" if self.paused else "IDLE"
            if self.paused:
                self.mute("暂停监听")
                self.watchdog.state = "PAUSED"
            else:
                self.watchdog.rebuild_baseline()
            log("监听状态: %s" % ("暂停" if self.paused else "恢复"))
        elif cmd == ID_MODE_WINDOW:
            self.cfg["mode"] = "window"
            save_config(self.cfg)
            self.watchdog.set_cfg(self.cfg)
            log("检测方式切换为：Epson 窗口状态")
        elif cmd == ID_MODE_FILE:
            self.cfg["mode"] = "file"
            save_config(self.cfg)
            self.watchdog.set_cfg(self.cfg)
            log("检测方式切换为：扫描文件写入")
        elif cmd == ID_REBIND:
            ok = self.watchdog.wm.discover()
            MessageBoxW(self.hwnd,
                        ("已重新识别：\n" + self.watchdog.wm.describe()) if ok else
                        "没找到 Epson Scan 2 主窗口。\n请先打开 Epson Scan 2，再点一次本菜单。",
                        "识别 Epson 窗口", MB_OK | (MB_ICONINFORMATION if ok else MB_ICONWARNING))
        elif cmd == ID_FOLDER:
            p = pick_folder(self.hwnd)
            if p:
                self.cfg["watch_dir"] = p
                save_config(self.cfg)
                self.watchdog.set_cfg(self.cfg)
                log("扫描目录改为: %s" % p)
                self.update_tray_tip("监听中：" + p)
        elif cmd == ID_WAV:
            p = pick_wav(self.hwnd)
            if p:
                self.cfg["wav_path"] = p
                save_config(self.cfg)
                self.sound.cfg = self.cfg
                log("报警音改为: %s" % p)
                if self.sound.playing:
                    self.sound.stop()
                    self.sound.start()
        elif cmd in (ID_SETTLE_800, ID_SETTLE_1200, ID_SETTLE_2000):
            self.cfg["settle_ms"] = {ID_SETTLE_800: 800, ID_SETTLE_1200: 1200, ID_SETTLE_2000: 2000}[cmd]
            save_config(self.cfg)
            self.watchdog.set_cfg(self.cfg)
        elif cmd in (ID_AUTO_OFF, ID_AUTO_1, ID_AUTO_3, ID_AUTO_5):
            self.cfg["auto_mute_min"] = {ID_AUTO_OFF: 0, ID_AUTO_1: 1, ID_AUTO_3: 3, ID_AUTO_5: 5}[cmd]
            save_config(self.cfg)
            self.watchdog.set_cfg(self.cfg)
        elif cmd == ID_SCREEN_ALL:
            self.cfg["all_screens"] = True
            save_config(self.cfg)
            if self.sound.playing:
                self.show_banners()
        elif cmd == ID_SCREEN_PRIMARY:
            self.cfg["all_screens"] = False
            save_config(self.cfg)
            if self.sound.playing:
                self.show_banners()
        elif cmd == ID_AUTOSTART:
            on = not autostart_enabled()
            if set_autostart(on):
                self.cfg["autostart"] = on
                save_config(self.cfg)
        elif cmd == ID_HOTKEY:
            self.cfg["hotkey"] = not bool(self.cfg.get("hotkey", True))
            save_config(self.cfg)
            self.setup_hotkey()
        elif cmd == ID_RELOAD:
            self.cfg = load_config()
            self.sound.cfg = self.cfg
            self.watchdog.set_cfg(self.cfg)
            self.setup_hotkey()
            log("配置已重载")
        elif cmd == ID_OPENCFG:
            if not os.path.isfile(CONFIG_PATH):
                save_config(self.cfg)
            os.startfile(CONFIG_PATH)
        elif cmd == ID_ABOUT:
            MessageBoxW(self.hwnd,
                        "Epson Scan 2 换纸提醒（窗口检测版）\n\n"
                        "程序直接盯着 Epson Scan 2 的窗口：\n"
                        "· 主窗口 es2launcher.exe / \"Epson Scan 2\"\n"
                        "· 点扫描后主窗口被禁用，并弹出「进程」进度框\n"
                        "· 进度框关闭、主窗口恢复 = 扫描结束 -> 立即报警\n\n"
                        "换好纸再次按下扫描、点击横幅【消音】、按 Ctrl+Alt+M\n"
                        "或在托盘点「立即消音」，报警停止。\n\n"
                        "报警音：把你的 wav 放成同目录的 alarm.wav，或用托盘菜单指定；\n"
                        "SEAMLESS 循环播放，wav 请做成头尾相接。\n\n"
                        "托盘菜单可切换检测方式、重新识别窗口、设置开机自启等。",
                        "使用说明", MB_OK | MB_ICONINFORMATION)
        elif cmd == ID_EXIT:
            self.shutdown()

    # ---------- 热键 ----------
    def setup_hotkey(self):
        if self.hotkey_ok:
            UnregisterHotKey(self.hwnd, 1)
            self.hotkey_ok = False
        if self.cfg.get("hotkey", True) and self.hwnd:
            ok = RegisterHotKey(self.hwnd, 1, MOD_CONTROL | MOD_ALT | MOD_NOREPEAT, ord("M"))
            self.hotkey_ok = bool(ok)
            if not ok:
                log("全局热键注册失败（可能被占用）")

    # ---------- 窗口过程 ----------
    def host_proc(self, hwnd, msg, wp, lp):
        try:
            if msg == TRAY_MSG:
                mouse = lo_word(lp)
                if mouse in (WM_RBUTTONUP, WM_LBUTTONUP, WM_LBUTTONDBLCLK):
                    if mouse == WM_LBUTTONDBLCLK and self.sound.playing:
                        self.mute("托盘双击")
                    else:
                        self.show_menu()
                return 0
            if msg == WM_TIMER and int(wp) == TIMER_POLL:
                self.poll()
                return 0
            if msg == WM_HOTKEY:
                self.mute("全局热键")
                return 0
            if msg == WM_COMMAND:
                cid = lo_word(wp)
                if cid in (ID_MUTE, ID_BANNER_MUTE, ID_EXIT):
                    self.on_command(cid)
                return 0
            if msg == STOP_MSG:
                self.shutdown()
                return 0
            if msg == RESAMPLE_MSG:
                # WinEvent 钩子唤醒：窗口刚创建/销毁，立即采样（限流 40ms）
                now = time.time()
                if now - getattr(self, "_last_resample", 0.0) >= 0.04:
                    self._last_resample = now
                    self.poll()
                return 0
            if msg == WM_DESTROY:
                PostQuitMessage(0)
                return 0
        except Exception:
            log("host_proc 异常:\n" + traceback.format_exc())
        return DefWindowProcW(hwnd, msg, wp, lp)

    def banner_proc(self, hwnd, msg, wp, lp):
        b = self.banners.get(int(hwnd or 0))
        try:
            if msg == WM_PAINT and b:
                b.paint(hwnd)
                return 0
            if msg == WM_TIMER and b:
                b.flash()
                return 0
            if msg == WM_COMMAND:
                if lo_word(wp) == ID_BANNER_MUTE:
                    self.mute("横幅消音按钮")
                return 0
            if msg == WM_KEYDOWN and int(wp) in (0x4D, 0x1B, 0x20):  # M / Esc / Space
                self.mute("横幅按键")
                return 0
            if msg == WM_CLOSE:
                return 0
        except Exception:
            log("banner_proc 异常:\n" + traceback.format_exc())
        return DefWindowProcW(hwnd, msg, wp, lp)

    def poll(self):
        try:
            for ev in self.watchdog.tick():
                kind, payload = ev
                if kind == "alarm":
                    log("扫描完成: %s" % payload)
                    self.start_alarm(payload)
                elif kind == "mute":
                    if self.sound.playing:
                        self.mute(payload)
                    else:
                        self.watchdog.mute()
        except Exception:
            log("poll 异常:\n" + traceback.format_exc())

    def shutdown(self):
        self.mute("退出")
        self.watchdog.wm.uninstall_hook()
        self.remove_tray()
        if self.hotkey_ok:
            UnregisterHotKey(self.hwnd, 1)
        KillTimer(self.hwnd, TIMER_POLL)
        DestroyWindow(self.hwnd)
        log("程序退出")

    # ---------- 启动 ----------
    def run(self):
        # 单实例
        self.mutex = CreateMutexW(None, False, APP_NAME + "_Singleton")
        if GetLastError() == 183:
            MessageBoxW(None, "换纸提醒已经在运行了（看右下角托盘图标）。", "提示", MB_OK | MB_ICONINFORMATION)
            return 0

        hp = WNDPROC(self.host_proc)
        bp = WNDPROC(self.banner_proc)
        _CALLBACKS["host"] = hp
        _CALLBACKS["banner"] = bp

        wc = WNDCLASSEXW()
        wc.cbSize = sizeof(WNDCLASSEXW)
        wc.lpfnWndProc = hp
        wc.hInstance = HINST
        wc.lpszClassName = HIDDEN_CLASS
        wc.hCursor = None
        wc.hbrBackground = None
        RegisterClassExW(byref(wc))

        wc2 = WNDCLASSEXW()
        wc2.cbSize = sizeof(WNDCLASSEXW)
        wc2.lpfnWndProc = bp
        wc2.hInstance = HINST
        wc2.lpszClassName = BANNER_CLASS
        wc2.hCursor = None
        wc2.hbrBackground = CreateSolidBrush(rgb(211, 47, 47))
        RegisterClassExW(byref(wc2))

        self.hwnd = CreateWindowExW(0, HIDDEN_CLASS, APP_NAME, WS_OVERLAPPEDWINDOW,
                                    0, 0, 0, 0, None, None, HINST, None)
        if not self.hwnd:
            log("宿主窗口创建失败 err=%d" % GetLastError())
            return 1
        # 不 ShowWindow：宿主窗口保持隐藏
        self.add_tray()
        self.setup_hotkey()
        self.watchdog.wm.install_hook(self.hwnd, RESAMPLE_MSG)
        SetTimer(self.hwnd, TIMER_POLL, int(self.cfg.get("poll_ms", 80)), None)
        log("启动完成: 目录=%s 声音=%s" % (self.cfg.get("watch_dir"), self.cfg.get("wav_path")))

        msg = MSG()
        while True:
            r = GetMessageW(byref(msg), None, 0, 0)
            if r == 0 or r == -1:
                break
            TranslateMessage(byref(msg))
            DispatchMessageW(byref(msg))
        return 0


# ----------------------------------------------------------------------------
# 自检 / 横幅预览
# ----------------------------------------------------------------------------
def selftest():
    import tempfile
    import shutil
    ok = True

    def check(name, cond):
        nonlocal ok
        out(("PASS  " if cond else "FAIL  ") + name)
        if not cond:
            ok = False

    d = tempfile.mkdtemp(prefix="scanwatch_test_")
    try:
        c = default_config()
        c["watch_dir"] = d
        c["settle_ms"] = 300
        c["min_size"] = 8
        c["mode"] = "file"          # 这一段测的是兼容保留的文件模式
        wd = Watchdog(c)
        wd.check_windows = lambda: False   # 与真实桌面窗口变化隔离
        t0 = 1000.0
        check("启动时旧文件不触发", len(wd.baseline) == 0)

        p = os.path.join(d, "IMG_0001.jpg")
        with open(p, "wb") as f:
            f.write(b"x" * 4096)
        check("新文件出现但尚未稳定 -> 不报警", wd.tick(t0) == [])
        ev = wd.tick(t0 + 0.40)
        check("静默期后 -> 触发报警", any(e[0] == "alarm" for e in ev))
        check("报警携带正确文件名", any(e[1] == p for e in ev))
        wd.alarm(t0 + 0.40)
        check("进入 ALARM 状态", wd.state == "ALARM")
        check("报警中无新事件不重复触发", wd.tick(t0 + 0.5) == [])

        # 再次按下扫描：新文件出现 -> 自动消音；这一页写完后仍要再次提醒
        p2 = os.path.join(d, "IMG_0002.jpg")
        with open(p2, "wb") as f:
            f.write(b"y" * 4096)
        ev = wd.tick(t0 + 0.6)
        check("再次扫描出现新文件 -> 自动消音", any(e[0] == "mute" for e in ev))
        wd.mute()
        ev = wd.tick(t0 + 1.0)
        check("新一页写完稳定后 -> 再次报警", any(e[0] == "alarm" and e[1] == p2 for e in ev))

        # 覆盖已有文件（多页 PDF 追加页的场景）
        wd.mute()
        with open(p, "ab") as f:
            f.write(b"z" * 100)
        wd.tick(t0 + 1.1)
        ev = wd.tick(t0 + 1.5)
        check("已有文件被改写也能检测", any(e[0] == "alarm" and e[1] == p for e in ev))

        wd.mute()
        check("手动消音后无新文件不重复报警", wd.tick(t0 + 2.0) == [])

        wd.alarm(t0 + 2.0)
        wd.check_windows = lambda: True
        check("检测到再次扫描窗口 -> 自动消音", any(e[0] == "mute" for e in wd.tick(t0 + 2.1)))
        wd.check_windows = lambda: False

        wd.mute()
        wd.state = "PAUSED"
        check("暂停时不产生事件", wd.tick(t0 + 3.0) == [])

        # 真实窗口枚举不崩
        w2 = Watchdog(c)
        wins = w2.scan_windows()
        check("窗口枚举可执行", isinstance(wins, list))
        check("窗口基线不误报", w2.check_windows() is False)

        # 声音文件与 API
        check("默认报警音存在", os.path.isfile(DEFAULT_WAV))
        s = AlarmSound(c)
        check("PlaySound 可加载循环", s.start() is True)
        s.stop()
        check("PlaySound 可停止", s.playing is False)

        # ---- 窗口状态机（Epson Scan 2 实测信号）----
        wc = default_config()
        wm = epson_monitor.EpsonMonitor(wc, log_fn=lambda x: None)
        wm.main_hwnd, wm.main_pid = 1, 1
        wm._main_alive = lambda: True
        wm.discover = lambda: True
        F = (False, "空闲", True, [])
        T = (True, "主窗口被禁用 + 进度框", False, [(2, "进程", "进度条")])
        seq = [F, T, T, T, F, F, T, T, T, T, F, F]
        times = [0, .1, .2, 1.0, 1.2, 1.7, 1.8, 1.9, 3.1, 3.2, 3.6, 4.1]
        got = []
        for t, s in zip(times, seq):
            wm.sample = lambda s=s: s
            for e in wm.check(1000.0 + t):
                got.append(e[0])
        check("窗口状态机 开始->结束->冷却->再次开始",
              got == ["scan_started", "scan_finished", "scan_started", "scan_finished"])

        # 真实窗口（若 Epson Scan 2 正开着）只做展示，不作为断言
        wm2 = epson_monitor.EpsonMonitor(wc, log_fn=lambda x: None)
        found = wm2.discover()
        out("真实 Epson 窗口: " + (wm2.describe() if found else "未打开"))
        if found:
            out("  当前采样: " + repr(wm2.sample()[:2]))
    finally:
        shutil.rmtree(d, ignore_errors=True)
    out("\nSELFTEST " + ("OK" if ok else "FAILED"))
    return 0 if ok else 1


def test_banner():
    app = App()
    hp = WNDPROC(app.host_proc)
    bp = WNDPROC(app.banner_proc)
    _CALLBACKS["host"], _CALLBACKS["banner"] = hp, bp
    for name, cb in ((HIDDEN_CLASS, hp), (BANNER_CLASS, bp)):
        wc = WNDCLASSEXW()
        wc.cbSize = sizeof(WNDCLASSEXW)
        wc.lpfnWndProc = cb
        wc.hInstance = HINST
        wc.lpszClassName = name
        wc.hbrBackground = CreateSolidBrush(rgb(211, 47, 47))
        RegisterClassExW(byref(wc))
    app.hwnd = CreateWindowExW(0, HIDDEN_CLASS, APP_NAME, 0, 0, 0, 0, 0, None, None, HINST, None)
    app.subtitle = "已保存：IMG_0001.jpg   ·   换纸后按下扫描，或点右侧【消音】"
    app.show_banners()
    app.sound.start()
    out("横幅已显示 5 秒 ...", flush=True)
    SetTimer(app.hwnd, 99, 5000, None)

    # 简单消息循环 + 超时退出
    deadline = time.time() + 5.0
    msg = MSG()
    while time.time() < deadline:
        r = GetMessageW(byref(msg), None, 0, 0)
        if r <= 0:
            break
        TranslateMessage(byref(msg))
        DispatchMessageW(byref(msg))
    app.sound.stop()
    app.hide_banners()
    out("预览结束", flush=True)
    return 0


def stop_running():
    h = FindWindowW(HIDDEN_CLASS, APP_NAME)
    if not h:
        out("没有正在运行的换纸提醒")
        return 1
    PostMessageW(h, STOP_MSG, 0, 0)
    out("已发送退出指令")
    return 0


def main():
    if "--selftest" in sys.argv:
        return selftest()
    if "--test-banner" in sys.argv:
        return test_banner()
    if "--stop" in sys.argv:
        return stop_running()
    if "--window-status" in sys.argv:
        m = epson_monitor.EpsonMonitor(load_config(), log_fn=lambda x: None)
        m.discover()
        out(m.describe())
        out(repr(m.sample()))
        return 0
    app = App()
    return app.run()


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception:
        log("致命异常:\n" + traceback.format_exc())
        raise
