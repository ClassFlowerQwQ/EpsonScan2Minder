# -*- coding: utf-8 -*-
"""
Epson Scan 2 窗口状态检测（换纸提醒的主信号）

实测（中文版 Epson Scan 2）：
  主窗口   es2launcher.exe  class=#32770  title="Epson Scan 2"  hwnd=0x4062E
  扫描按钮 Button  title="扫描"  ctrl_id=3003
  点扫描 -> 主窗口 IsWindowEnabled: True -> False
            同时新建顶层窗口 title="进程" class=#32770 owner=主窗口
            内含 msctls_progress32(id=3276) / Static "正在扫描。1/1"(id=3079) / Button "取消"(id=3305)
  扫描结束 -> 进度窗口销毁，主窗口恢复 enabled=True

检测：主窗口被禁用 或 出现「进度对话框」= 扫描中；两者恢复 = 扫描结束。
另装 WinEvent 钩子，窗口一创建/销毁立刻唤醒主程序采样，不靠轮询碰运气。
"""
import ctypes
import ctypes.wintypes as w
import os
import time
from ctypes import POINTER, byref

u32 = ctypes.WinDLL("user32", use_last_error=True)
k32 = ctypes.WinDLL("kernel32", use_last_error=True)

HWND, HANDLE, HINSTANCE = w.HWND, w.HANDLE, w.HINSTANCE
DWORD, UINT, BOOL, LPVOID = w.DWORD, w.UINT, w.BOOL, ctypes.c_void_p
LPWSTR = w.LPWSTR
WPARAM, LPARAM = ctypes.c_size_t, ctypes.c_ssize_t
WNDENUMPROC = ctypes.WINFUNCTYPE(BOOL, HWND, LPARAM)
WINEVENTPROC = ctypes.WINFUNCTYPE(None, HANDLE, DWORD, HWND, ctypes.c_long,
                                  ctypes.c_long, DWORD, DWORD)


def _d(dll, name, restype, argtypes):
    f = getattr(dll, name)
    f.restype, f.argtypes = restype, argtypes
    return f


EnumWindows = _d(u32, "EnumWindows", BOOL, [WNDENUMPROC, LPARAM])
EnumChildWindows = _d(u32, "EnumChildWindows", BOOL, [HWND, WNDENUMPROC, LPARAM])
GetWindowThreadProcessId = _d(u32, "GetWindowThreadProcessId", DWORD, [HWND, POINTER(DWORD)])
GetWindowTextW = _d(u32, "GetWindowTextW", ctypes.c_int, [HWND, LPWSTR, ctypes.c_int])
GetClassNameW = _d(u32, "GetClassNameW", ctypes.c_int, [HWND, LPWSTR, ctypes.c_int])
IsWindowVisible = _d(u32, "IsWindowVisible", BOOL, [HWND])
IsWindowEnabled = _d(u32, "IsWindowEnabled", BOOL, [HWND])
GetWindow = _d(u32, "GetWindow", HWND, [HWND, UINT])
PostMessageW = _d(u32, "PostMessageW", BOOL, [HWND, UINT, WPARAM, LPARAM])
SetWinEventHook = _d(u32, "SetWinEventHook", HANDLE,
                     [DWORD, DWORD, HANDLE, WINEVENTPROC, DWORD, DWORD, DWORD])
UnhookWinEvent = _d(u32, "UnhookWinEvent", BOOL, [HANDLE])
OpenProcess = _d(k32, "OpenProcess", HANDLE, [DWORD, BOOL, DWORD])
QueryFullProcessImageNameW = _d(k32, "QueryFullProcessImageNameW", BOOL,
                                [HANDLE, DWORD, LPWSTR, POINTER(DWORD)])
CloseHandle = _d(k32, "CloseHandle", BOOL, [HANDLE])

PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
GW_OWNER = 4
EVENT_OBJECT_CREATE, EVENT_OBJECT_HIDE = 0x8000, 0x8003
WINEVENT_OUTOFCONTEXT = 0x0000

_IGNORE_CLASSES = {"IME", "MSCTFIME UI", "tooltips_class32", "GDI+ Hook Window Class",
                   "Base_PowerMessageWindow", "crashpad_SessionEndWatcher", "WorkerW"}

_CALLBACKS = {}


def _proc_exe(pid):
    if pid in _PROC:
        return _PROC[pid]
    name = ""
    h = OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if h:
        try:
            b = ctypes.create_unicode_buffer(1024)
            n = DWORD(1024)
            if QueryFullProcessImageNameW(h, 0, b, byref(n)):
                name = os.path.basename(b.value)
        finally:
            CloseHandle(h)
    if len(_PROC) > 256:
        _PROC.clear()
    _PROC[pid] = name
    return name


_PROC = {}


def _winfo(hwnd):
    try:
        pid = DWORD(0)
        GetWindowThreadProcessId(hwnd, byref(pid))
        t = ctypes.create_unicode_buffer(512)
        GetWindowTextW(hwnd, t, 512)
        c = ctypes.create_unicode_buffer(256)
        GetClassNameW(hwnd, c, 256)
        return {
            "hwnd": int(hwnd or 0), "pid": pid.value,
            "exe": _proc_exe(pid.value).lower(),
            "title": t.value or "", "cls": c.value or "",
            "visible": bool(IsWindowVisible(hwnd)),
            "enabled": bool(IsWindowEnabled(hwnd)),
            "owner": int(GetWindow(hwnd, GW_OWNER) or 0),
        }
    except Exception:
        return None


def _all_top_windows():
    out = []

    def cb(h, lp):
        i = _winfo(h)
        if i and i["cls"] not in _IGNORE_CLASSES:
            out.append(i)
        return True

    c = WNDENUMPROC(cb)
    _CALLBACKS["enum"] = c
    EnumWindows(c, 0)
    return out


def _child_classes(hwnd, limit=120):
    out = []

    def cb(h, lp):
        if len(out) < limit:
            c = ctypes.create_unicode_buffer(256)
            GetClassNameW(h, c, 256)
            t = ctypes.create_unicode_buffer(512)
            GetWindowTextW(h, t, 512)
            out.append((c.value or "", t.value or ""))
        return True

    c = WNDENUMPROC(cb)
    _CALLBACKS["child"] = c
    EnumChildWindows(hwnd, c, 0)
    return out


class EpsonMonitor(object):
    """返回事件：('scan_started', 原因) / ('scan_finished', 原因)"""

    def __init__(self, cfg, log_fn=None):
        self.cfg = cfg
        self.log = log_fn or (lambda s: None)
        self.main_hwnd = 0
        self.main_pid = 0
        self.main_exe = ""
        self.main_title = ""
        self.main_cls = ""
        self.state = "IDLE"
        self.scanning = False
        self.reason = ""
        self.scan_since = 0.0
        self.idle_since = 0.0
        self.last_finish = 0.0
        self.votes = 0
        self.hook = None
        self.host_hwnd = 0
        self.resample_msg = 0
        self.last_diag = ""
        self.hook_events = 0
        self.set_cfg(cfg)

    def set_cfg(self, cfg):
        self.cfg = cfg
        old_keys = (getattr(self, "_k_exe", None), getattr(self, "_k_main", None),
                    getattr(self, "_k_titles", None), getattr(self, "_k_text", None))
        self._k_main = [x.lower() for x in cfg.get("main_title_keywords", ["epson scan 2"])]
        self._k_exe = [x.lower() for x in cfg.get("target_exes",
                        ["es2launcher", "epsonscan2", "epson scan 2", "escndv", "eeventmanager"])]
        self._k_titles = [x.lower() for x in cfg.get("progress_titles",
                          ["进程", "progress", "scanning", "正在扫描", "扫描中", "読み取り"])]
        self._k_text = [x.lower() for x in cfg.get("progress_texts",
                        ["正在扫描", "scanning", "扫描中", "読み取り"])]
        self._min_scan = float(cfg.get("min_scan_ms", 250)) / 1000.0
        self._hold = float(cfg.get("finish_hold_ms", 400)) / 1000.0
        self._cooldown = float(cfg.get("start_cooldown_ms", 1200)) / 1000.0
        new_keys = (self._k_exe, self._k_main, self._k_titles, self._k_text)
        if old_keys != new_keys:      # 仅识别规则变化时才重新发现窗口
            self.main_hwnd = 0
            self.main_pid = 0

    # ---------------- 发现 / 绑定 ----------------
    def discover(self):
        """自动定位 Epson Scan 2 主窗口"""
        best, best_score = None, -1
        for i in _all_top_windows():
            if not i["visible"] or not i["title"]:
                continue
            exe_hit = any(k in i["exe"] for k in self._k_exe)
            title_hit = any(k in i["title"].lower() for k in self._k_main)
            if not (exe_hit or title_hit):
                continue
            # 打分：标题匹配 +4，无 owner +2，exe 匹配 +1；进度框(owner 指向主窗口)不会被选中
            score = (4 if title_hit else 0) + (2 if i["owner"] == 0 else 0) + (1 if exe_hit else 0)
            if any(k in i["title"].lower() for k in self._k_titles):
                score -= 6
            if score > best_score:
                best, best_score = i, score
        if not best or best_score <= 0:
            return False
        self._bind(best)
        self.log("已识别 Epson Scan 2 主窗口: hwnd=0x%X pid=%s exe=%s cls=%r title=%r" %
                 (best["hwnd"], best["pid"], best["exe"], best["cls"], best["title"]))
        return True

    def bind_hwnd(self, hwnd):
        i = _winfo(hwnd)
        if not i:
            return False
        self._bind(i)
        self.log("手动绑定主窗口: hwnd=0x%X pid=%s exe=%s cls=%r title=%r" %
                 (i["hwnd"], i["pid"], i["exe"], i["cls"], i["title"]))
        return True

    def _bind(self, i):
        self.main_hwnd = i["hwnd"]
        self.main_pid = i["pid"]
        self.main_exe = i["exe"]
        self.main_title = i["title"]
        self.main_cls = i["cls"]
        self.state = "IDLE"
        self.scanning = False
        self.votes = 0
        self.idle_since = 0.0

    def describe(self):
        if not self.main_hwnd:
            return "未找到 Epson Scan 2 窗口"
        return "%s (pid %s) %s" % (self.main_title or self.main_exe, self.main_pid,
                                   "扫描中" if self.scanning else "空闲")

    # ---------------- 采样 ----------------
    def _main_alive(self):
        if not self.main_hwnd:
            return False
        i = _winfo(self.main_hwnd)
        return bool(i and i["pid"] == self.main_pid)

    def sample(self):
        """返回 (scanning, reason, main_enabled, progress_hwnds)"""
        if not self.main_hwnd or not self._main_alive():
            if not self.discover():
                return False, "未找到主窗口", None, []
        wins = [i for i in _all_top_windows() if i["pid"] == self.main_pid and i["visible"]]
        main = None
        for i in wins:
            if i["hwnd"] == self.main_hwnd:
                main = i
                break
        if not main:
            self.main_hwnd = 0
            return False, "主窗口消失", None, []
        main_enabled = main["enabled"]

        progress = []
        for i in wins:
            if i["hwnd"] == self.main_hwnd:
                continue
            # 进度对话框：owner 指向主窗口，且标题命中 或 内含进度条/扫描文字
            if i["owner"] != self.main_hwnd:
                continue
            title_low = i["title"].lower()
            hit_title = any(k in title_low for k in self._k_titles)
            hit_child = False
            detail = ""
            for cls, txt in _child_classes(i["hwnd"]):
                if "progress" in cls.lower():
                    hit_child = True
                    detail = "进度条 " + cls
                    break
                if any(k in txt.lower() for k in self._k_text):
                    hit_child = True
                    detail = "文本 " + txt
                    break
            if hit_title or hit_child:
                progress.append((i["hwnd"], i["title"], detail))

        if not main_enabled and progress:
            return True, "主窗口被禁用 + 进度框 %r" % (progress[0][1],), main_enabled, progress
        if not main_enabled:
            return True, "主窗口被模态禁用", main_enabled, progress
        if progress:
            return True, "进度框 %r" % (progress[0][1],), main_enabled, progress
        return False, "空闲", main_enabled, []

    # ---------------- 状态机 ----------------
    def check(self, now=None):
        now = time.time() if now is None else now
        events = []
        scanning, reason, en, prog = self.sample()
        diag = "scanning=%s en=%s progress=%s reason=%s" % (scanning, en, prog, reason)
        if diag != self.last_diag:
            self.log("窗口状态: " + diag)
            self.last_diag = diag

        # 连续 2 次采样一致才确认，滤掉窗口闪烁
        if scanning:
            self.votes += 1
        else:
            self.votes = 0
        confirmed = scanning and self.votes >= 2

        if confirmed and self.state != "SCANNING":
            if now - self.last_finish >= self._cooldown or self.last_finish == 0:
                self.state = "SCANNING"
                self.scan_since = now
                self.idle_since = 0.0
                events.append(("scan_started", reason))
            else:
                # 刚结束，忽略紧随其后的其它 owned 窗口
                self.votes = 0

        elif not scanning and self.state == "SCANNING":
            if now - self.scan_since < self._min_scan:
                # 太短，视为抖动，不算一次扫描
                self.state = "IDLE"
                self.idle_since = 0.0
            else:
                if self.idle_since == 0.0:
                    self.idle_since = now
                elif now - self.idle_since >= self._hold:
                    self.state = "IDLE"
                    self.last_finish = now
                    self.idle_since = 0.0
                    self.votes = 0
                    events.append(("scan_finished", "进度窗口关闭 / 主窗口恢复"))
        else:
            self.idle_since = 0.0
        self.scanning = scanning
        self.reason = reason
        return events

    # ---------------- WinEvent 钩子（即时唤醒） ----------------
    def install_hook(self, host_hwnd, resample_msg):
        self.uninstall_hook()
        self.host_hwnd = host_hwnd
        self.resample_msg = resample_msg
        if not self.cfg.get("win_event_hook", True):
            return False
        def cb(hook, event, hwnd, id_obj, id_child, thread, ts):
            try:
                if not hwnd or id_obj != 0:
                    return
                pid = DWORD(0)
                GetWindowThreadProcessId(hwnd, byref(pid))
                target = self.main_pid
                if target and pid.value != target:
                    return
                self.hook_events += 1
                PostMessageW(host_hwnd, resample_msg, 0, 0)
            except Exception:
                pass

        c = WINEVENTPROC(cb)
        _CALLBACKS["winevent"] = c
        try:
            self.hook = SetWinEventHook(EVENT_OBJECT_CREATE, EVENT_OBJECT_HIDE, None, c,
                                        0, 0, WINEVENT_OUTOFCONTEXT)
        except Exception as e:
            self.log("WinEvent 钩子安装失败: %r" % (e,))
            self.hook = None
        if not self.hook:
            self.log("WinEvent 钩子未启用，使用纯轮询")
        return bool(self.hook)

    def refresh_hook_pid(self):
        """主窗口重新识别后，回调里的目标 pid 通过列表引用自动更新"""
        pass

    def uninstall_hook(self):
        if self.hook:
            try:
                UnhookWinEvent(self.hook)
            except Exception:
                pass
            self.hook = None
