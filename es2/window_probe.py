# -*- coding: utf-8 -*-
"""
Epson Scan 2 窗口探针（开发诊断用，不参与最终换纸提醒程序）

用法：
  python window_probe.py dump                       抓当前所有顶层窗口 + Epson 窗口完整 Win32/UIA 控件树
  python window_probe.py watch --seconds 60         持续记录窗口变化（创建/销毁/禁用/标题）到 probe_watch.log
  python window_probe.py scan                      找到并点击 Epson Scan 2 的「扫描」按钮
  python window_probe.py auto --wait 300           守候 Epson 窗口出现，出现后自动 dump 并 watch 60 秒

日志：probe_dump.txt / probe_watch.log（与本脚本同目录）
UIA 控件树依赖 .probe_libs 里的 uiautomation+comtypes，缺失时自动跳过，Win32 部分照常工作。
"""
import ctypes
import ctypes.wintypes as w
import os
import sys
import time
import collections
from ctypes import POINTER, byref, sizeof

APP_DIR = os.path.dirname(os.path.abspath(__file__))
DUMP_PATH = os.path.join(APP_DIR, "probe_dump.txt")
WATCH_PATH = os.path.join(APP_DIR, "probe_watch.log")

u32 = ctypes.WinDLL("user32", use_last_error=True)
k32 = ctypes.WinDLL("kernel32", use_last_error=True)

HWND, HDC, HANDLE = w.HWND, w.HDC, w.HANDLE
DWORD, UINT, BOOL, LPVOID = w.DWORD, w.UINT, w.BOOL, ctypes.c_void_p
LPCWSTR, LPWSTR = w.LPCWSTR, w.LPWSTR
WPARAM, LPARAM, LRESULT = ctypes.c_size_t, ctypes.c_ssize_t, ctypes.c_ssize_t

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
GetWindowRect = _d(u32, "GetWindowRect", BOOL, [HWND, POINTER(w.RECT)])
GetWindowLongW = _d(u32, "GetWindowLongW", ctypes.c_long, [HWND, ctypes.c_int])
GetParent = _d(u32, "GetParent", HWND, [HWND])
GetWindow = _d(u32, "GetWindow", HWND, [HWND, UINT])
GetDlgCtrlID = _d(u32, "GetDlgCtrlID", ctypes.c_int, [HWND])
SendMessageW = _d(u32, "SendMessageW", LRESULT, [HWND, UINT, WPARAM, LPARAM])
PostMessageW = _d(u32, "PostMessageW", BOOL, [HWND, UINT, WPARAM, LPARAM])
SetForegroundWindow = _d(u32, "SetForegroundWindow", BOOL, [HWND])
GetForegroundWindow = _d(u32, "GetForegroundWindow", HWND, [])
PeekMessageW = _d(u32, "PeekMessageW", BOOL, [LPVOID, HWND, UINT, UINT, UINT])
TranslateMessage = _d(u32, "TranslateMessage", BOOL, [LPVOID])
DispatchMessageW = _d(u32, "DispatchMessageW", LRESULT, [LPVOID])
SetWinEventHook = _d(u32, "SetWinEventHook", HANDLE,
                     [DWORD, DWORD, HANDLE, WINEVENTPROC, DWORD, DWORD, DWORD])
UnhookWinEvent = _d(u32, "UnhookWinEvent", BOOL, [HANDLE])
OpenProcess = _d(k32, "OpenProcess", HANDLE, [DWORD, BOOL, DWORD])
QueryFullProcessImageNameW = _d(k32, "QueryFullProcessImageNameW", BOOL,
                                [HANDLE, DWORD, LPWSTR, POINTER(DWORD)])
CloseHandle = _d(k32, "CloseHandle", BOOL, [HANDLE])

PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
GW_OWNER = 4
GWL_STYLE, GWL_EXSTYLE = -16, -20
BM_CLICK = 0x00F5
EVENT_OBJECT_CREATE, EVENT_OBJECT_DESTROY = 0x8000, 0x8001
EVENT_OBJECT_SHOW, EVENT_OBJECT_HIDE = 0x8002, 0x8003
EVENT_OBJECT_STATECHANGE = 0x800A
WINEVENT_OUTOFCONTEXT = 0x0000
PM_REMOVE = 0x0001

EVENT_NAMES = {
    0x8000: "CREATE", 0x8001: "DESTROY", 0x8002: "SHOW", 0x8003: "HIDE",
    0x8004: "REORDER", 0x8005: "FOCUS", 0x8006: "SELECTION", 0x8007: "SELECTIONADD",
    0x8008: "SELECTIONREMOVE", 0x8009: "SELECTIONWITHIN", 0x800A: "STATECHANGE",
    0x800B: "LOCATIONCHANGE", 0x800C: "NAMECHANGE", 0x800D: "DESCRIPTIONCHANGE",
    0x800E: "VALUECHANGE", 0x8010: "PARENTCHANGE",
}

_IGNORE_CLASSES = {
    "IME", "MSCTFIME UI", "tooltips_class32", "GDI+ Hook Window Class",
    "Base_PowerMessageWindow", "crashpad_SessionEndWatcher", "WorkerW",
    "DDEMLMom", "DDEMLEvent", "CicLoaderWndClass",
}

_PROC_CACHE = {}
_EVENT_QUEUE = collections.deque()
_HOOK_REFS = {}


def _exe_of(pid):
    if pid in _PROC_CACHE:
        return _PROC_CACHE[pid]
    full = ""
    h = OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if h:
        try:
            buf = ctypes.create_unicode_buffer(2048)
            sz = DWORD(2048)
            if QueryFullProcessImageNameW(h, 0, buf, byref(sz)):
                full = buf.value
        finally:
            CloseHandle(h)
    if len(_PROC_CACHE) > 512:
        _PROC_CACHE.clear()
    _PROC_CACHE[pid] = full
    return full


def _info(hwnd):
    try:
        pid = DWORD(0)
        GetWindowThreadProcessId(hwnd, byref(pid))
        tb = ctypes.create_unicode_buffer(1024)
        GetWindowTextW(hwnd, tb, 1024)
        cb = ctypes.create_unicode_buffer(512)
        GetClassNameW(hwnd, cb, 512)
        r = w.RECT()
        GetWindowRect(hwnd, byref(r))
        full = _exe_of(pid.value)
        return {
            "hwnd": int(hwnd or 0), "pid": pid.value,
            "exe": os.path.basename(full), "exe_full": full,
            "title": tb.value or "", "cls": cb.value or "",
            "visible": bool(IsWindowVisible(hwnd)),
            "enabled": bool(IsWindowEnabled(hwnd)),
            "rect": (r.left, r.top, r.right, r.bottom),
            "style": GetWindowLongW(hwnd, GWL_STYLE) & 0xFFFFFFFF,
            "exstyle": GetWindowLongW(hwnd, GWL_EXSTYLE) & 0xFFFFFFFF,
            "owner": int(GetWindow(hwnd, GW_OWNER) or 0),
            "ctrl_id": GetDlgCtrlID(hwnd),
        }
    except Exception as e:
        return {"hwnd": int(hwnd or 0), "err": repr(e)}


def top_windows(all_windows=False):
    out = []

    def cb(hwnd, lp):
        try:
            i = _info(hwnd)
            if i.get("cls") in _IGNORE_CLASSES:
                return True
            if all_windows or (i.get("visible") and (i.get("title") or i.get("cls"))):
                out.append(i)
        except Exception:
            pass
        return True

    c = WNDENUMPROC(cb)
    _HOOK_REFS["enum_top"] = c
    EnumWindows(c, 0)
    return out


def child_windows(hwnd, limit=400):
    out = []

    def cb(h, lp):
        if len(out) < limit:
            out.append(_info(h))
        return True

    c = WNDENUMPROC(cb)
    _HOOK_REFS["enum_child"] = c
    EnumChildWindows(hwnd, c, 0)
    return out


def _one_line(i, prefix=""):
    return ("%shwnd=0x%X pid=%s exe=%s cls=%r title=%r vis=%s en=%s id=%s owner=0x%X "
            "rect=%s style=0x%08X ex=0x%08X" %
            (prefix, i.get("hwnd", 0), i.get("pid"), i.get("exe"), i.get("cls"),
             i.get("title"), i.get("visible"), i.get("enabled"), i.get("ctrl_id"),
             i.get("owner", 0), i.get("rect"), i.get("style", 0), i.get("exstyle", 0)))


def _load_uia():
    p = os.path.join(APP_DIR, ".probe_libs")
    if os.path.isdir(p) and p not in sys.path:
        sys.path.insert(0, p)
    try:
        import uiautomation as auto
        return auto
    except Exception as e:
        return "ERR: 无法加载 uiautomation (%r)" % (e,)


def uia_tree(hwnd, max_depth=7, max_nodes=400):
    auto = _load_uia()
    if isinstance(auto, str):
        return [auto]
    lines = []
    try:
        root = auto.ControlFromHandle(hwnd)
        if not root:
            return ["UIA: ControlFromHandle 返回空"]

        def walk(c, depth, counter):
            if depth > max_depth or counter[0] > max_nodes:
                return
            counter[0] += 1
            try:
                r = c.BoundingRectangle
                rect = (r.left, r.top, r.right, r.bottom)
            except Exception:
                rect = None
            try:
                lines.append("%s- %-22s Name=%r Class=%r AutoId=%r Hwnd=0x%X En=%s Rect=%s" %
                             ("  " * depth, c.ControlTypeName, c.Name, c.ClassName,
                              c.AutomationId, c.NativeWindowHandle or 0,
                              c.IsEnabled, rect))
            except Exception as e:
                lines.append("  " * depth + "- <读取控件属性失败 %r>" % (e,))
            try:
                for ch in c.GetChildren():
                    walk(ch, depth + 1, counter)
            except Exception:
                pass

        walk(root, 0, [0])
    except Exception as e:
        lines.append("UIA 遍历失败: %r" % (e,))
    return lines


def epson_windows():
    """找出疑似 Epson Scan 2 的窗口"""
    res = []
    for i in top_windows(all_windows=True):
        hay = ("%s %s %s" % (i.get("exe", ""), i.get("cls", ""), i.get("title", ""))).lower()
        if ("epson" in hay or "escndv" in hay or "scan 2" in hay) and i.get("visible"):
            res.append(i)
    return res


def dump(out_lines=None):
    lines = out_lines if out_lines is not None else []
    now = time.strftime("%Y-%m-%d %H:%M:%S")
    lines.append("=" * 100)
    lines.append("WINDOW PROBE DUMP  %s" % now)
    lines.append("=" * 100)
    allw = top_windows(all_windows=True)
    lines.append("\n[1] 所有顶层窗口 (%d)" % len(allw))
    for i in allw:
        if i.get("visible") or "epson" in ("%s %s" % (i.get("exe", ""), i.get("title", ""))).lower():
            lines.append("  " + _one_line(i))

    eps = epson_windows()
    lines.append("\n[2] 疑似 Epson 窗口 (%d)" % len(eps))
    for i in eps:
        lines.append("  " + _one_line(i))

    targets = eps if eps else []
    if not targets:
        lines.append("\n[!] 未发现 Epson 窗口，跳过 Win32/UIA 子树。请打开 Epson Scan 2 后再运行 dump。")
    for t in targets[:5]:
        h = t["hwnd"]
        lines.append("\n[3] Win32 子窗口树 hwnd=0x%X title=%r" % (h, t.get("title")))
        ch = child_windows(h)
        lines.append("  子窗口数: %d" % len(ch))
        for c in ch[:200]:
            lines.append("  " + _one_line(c, prefix="  "))
        lines.append("\n[4] UIA 控件树 hwnd=0x%X" % h)
        for l in uia_tree(h):
            lines.append("  " + l)
    return lines


def _win_event_cb(hook, event, hwnd, id_obj, id_child, thread, ts):
    try:
        if not hwnd or id_obj != 0:
            return
        pid = DWORD(0)
        GetWindowThreadProcessId(hwnd, byref(pid))
        i = _info(hwnd)
        _EVENT_QUEUE.append((time.time(), EVENT_NAMES.get(event, hex(event)),
                             int(hwnd or 0), pid.value, i.get("exe", ""),
                             i.get("cls", ""), i.get("title", ""),
                             i.get("visible"), i.get("enabled")))
    except Exception:
        pass


def _pump():
    msg = ctypes.create_string_buffer(64)
    while PeekMessageW(msg, None, 0, 0, PM_REMOVE):
        TranslateMessage(msg)
        DispatchMessageW(msg)


def _snapshot(match):
    out = {}
    for i in top_windows(all_windows=True):
        if not i.get("visible"):
            continue
        hay = ("%s %s %s" % (i.get("exe", ""), i.get("cls", ""), i.get("title", ""))).lower()
        if match and match not in hay:
            continue
        if i.get("cls") in _IGNORE_CLASSES:
            continue
        out[i["hwnd"]] = (i.get("title"), i.get("cls"), i.get("exe"), i.get("pid"),
                          i.get("enabled"), i.get("rect"), i.get("owner"))
    return out


def _fmt_sig(sig):
    return "title=%r cls=%r exe=%s pid=%s en=%s rect=%s owner=0x%X" % (
        sig[0], sig[1], sig[2], sig[3], sig[4], sig[5], sig[6] or 0)


def watch(seconds, match="epson", out_path=WATCH_PATH, quiet=False):
    lines = []
    hook = None
    cb = WINEVENTPROC(_win_event_cb)
    _HOOK_REFS["winevent"] = cb
    try:
        hook = SetWinEventHook(EVENT_OBJECT_CREATE, EVENT_OBJECT_HIDE, None, cb,
                               0, 0, WINEVENT_OUTOFCONTEXT)
        if not hook and not quiet:
            lines.append("[!] SetWinEventHook 失败 err=%d，退化为纯轮询" % ctypes.get_last_error())
    except Exception as e:
        lines.append("[!] WinEvent Hook 异常: %r" % (e,))

    prev = _snapshot(match)
    lines.append("=== WATCH START %s  match=%r  seconds=%s ===" %
                 (time.strftime("%H:%M:%S"), match, seconds))
    for h, s in sorted(prev.items()):
        lines.append("[INIT] 0x%X %s" % (h, _fmt_sig(s)))
    lines.append("-" * 100)

    start = time.time()
    last_flush = start
    try:
        while time.time() - start < seconds:
            _pump()
            cur = _snapshot(match)
            for h in sorted(set(prev) | set(cur)):
                a, b = prev.get(h), cur.get(h)
                if a is None:
                    lines.append("[%s] ADDED   0x%X %s" % (_ts(), h, _fmt_sig(b)))
                elif b is None:
                    lines.append("[%s] REMOVED 0x%X %s" % (_ts(), h, _fmt_sig(a)))
                elif a != b:
                    changes = []
                    names = ("title", "cls", "exe", "pid", "enabled", "rect", "owner")
                    for n, x, y in zip(names, a, b):
                        if x != y:
                            changes.append("%s: %r -> %r" % (n, x, y))
                    lines.append("[%s] CHANGED 0x%X %s | %s" %
                                 (_ts(), h, _fmt_sig(b), "; ".join(changes)))
            prev = cur
            while _EVENT_QUEUE:
                t, ev, h, pid, exe, cls, title, vis, en = _EVENT_QUEUE.popleft()
                hay = ("%s %s %s" % (exe, cls, title)).lower()
                if match and match not in hay:
                    continue
                lines.append("[%s] WINEVENT %-12s 0x%X pid=%s exe=%s cls=%r title=%r vis=%s en=%s" %
                             (_ts_t(t), ev, h, pid, exe, cls, title, vis, en))
            if time.time() - last_flush > 0.5:
                _write(out_path, lines, append=True)
                lines = []
                last_flush = time.time()
            time.sleep(0.05)
    finally:
        if hook:
            UnhookWinEvent(hook)
    lines.append("=== WATCH END ===")
    _write(out_path, lines, append=True)
    return out_path


def _ts():
    return time.strftime("%H:%M:%S") + ".%03d" % (int(time.time() * 1000) % 1000)


def _ts_t(t):
    return time.strftime("%H:%M:%S", time.localtime(t)) + ".%03d" % (int(t * 1000) % 1000)


def _write(path, lines, append=False):
    if not lines:
        return
    try:
        with open(path, "a" if append else "w", encoding="utf-8") as f:
            f.write("\n".join(lines) + "\n")
    except Exception as e:
        print("写日志失败: %r" % (e,))


def find_scan_button(hwnd, keywords=None):
    """返回 [(方式, 描述, 可调用对象)]"""
    kws = [x.lower() for x in (keywords or ["扫描", "scan", "スキャン", "start"])]
    res = []
    auto = _load_uia()
    if not isinstance(auto, str):
        try:
            root = auto.ControlFromHandle(hwnd)
            for c, depth in auto.WalkControl(root, includeTop=True, maxDepth=10):
                try:
                    name = (c.Name or "").strip()
                    ctype = c.ControlTypeName
                    if not name or "button" not in ctype.lower():
                        continue
                    if any(k in name.lower() for k in kws):
                        res.append(("UIA", "Name=%r Type=%s Class=%r Hwnd=0x%X" %
                                    (name, ctype, c.ClassName, c.NativeWindowHandle or 0), c))
                except Exception:
                    pass
        except Exception as e:
            res.append(("UIA-ERR", repr(e), None))
    for c in child_windows(hwnd):
        name = (c.get("title") or "").strip()
        cls = (c.get("cls") or "").lower()
        if name and any(k in name.lower() for k in kws) and ("button" in cls or cls == "button"):
            res.append(("WIN32", "hwnd=0x%X title=%r cls=%r id=%s" %
                        (c["hwnd"], name, c.get("cls"), c.get("ctrl_id")), c["hwnd"]))
    return res


def click_scan(match="epson"):
    eps = epson_windows()
    if not eps:
        return "未找到 Epson 窗口；请先打开 Epson Scan 2"
    msgs = []
    for e in eps:
        h = e["hwnd"]
        msgs.append("检查窗口 0x%X title=%r cls=%r" % (h, e["title"], e["cls"]))
        cands = find_scan_button(h)
        if not cands:
            msgs.append("  未找到扫描按钮候选")
            continue
        for how, desc, target in cands:
            msgs.append("  候选 [%s] %s" % (how, desc))
        for how, desc, target in cands:
            if target is None:
                continue
            try:
                if how == "UIA":
                    try:
                        target.GetInvokePattern().Invoke()
                    except Exception:
                        target.Click()
                else:
                    SendMessageW(target, BM_CLICK, 0, 0)
                msgs.append("  ==> 已点击 [%s] %s" % (how, desc))
                return "\n".join(msgs)
            except Exception as ex:
                msgs.append("  点击失败: %r" % (ex,))
    return "\n".join(msgs)


def auto_wait(wait_seconds, watch_seconds=60):
    print("等待 Epson Scan 2 窗口出现（最多 %s 秒）..." % wait_seconds, flush=True)
    start = time.time()
    while time.time() - start < wait_seconds:
        eps = epson_windows()
        if eps:
            print("发现 %d 个 Epson 窗口，立即 dump" % len(eps), flush=True)
            _write(DUMP_PATH, dump(), append=False)
            print("dump -> %s" % DUMP_PATH, flush=True)
            print("开始记录窗口变化 %s 秒；现在请按一次『扫描』" % watch_seconds, flush=True)
            if os.path.isfile(WATCH_PATH):
                os.remove(WATCH_PATH)
            watch(watch_seconds, match="epson", out_path=WATCH_PATH, quiet=True)
            print("watch -> %s" % WATCH_PATH, flush=True)
            return True
        time.sleep(0.5)
    print("超时：没有等到 Epson 窗口", flush=True)
    return False


def main():
    args = sys.argv[1:]
    cmd = args[0] if args else "dump"

    def opt(name, default=None):
        if name in args:
            i = args.index(name)
            if i + 1 < len(args):
                return args[i + 1]
        return default

    if cmd == "dump":
        lines = dump()
        _write(DUMP_PATH, lines, append=False)
        print("\n".join(lines[:80]))
        print("\n[完整结果 -> %s，共 %d 行]" % (DUMP_PATH, len(lines)))
        return 0
    if cmd == "watch":
        secs = float(opt("--seconds", 60))
        match = opt("--match", "epson")
        if os.path.isfile(WATCH_PATH):
            os.remove(WATCH_PATH)
        p = watch(secs, match=match, quiet=True)
        print("watch 完成 -> %s" % p)
        return 0
    if cmd == "scan":
        print(click_scan())
        return 0
    if cmd == "auto":
        wait = float(opt("--wait", 300))
        secs = float(opt("--seconds", 60))
        return 0 if auto_wait(wait, secs) else 1
    print(__doc__)
    return 1


if __name__ == "__main__":
    sys.exit(main())
