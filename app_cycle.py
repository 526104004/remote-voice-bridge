"""按固定顺序循环切换窗口。

为什么不用 Alt+Tab：Windows 的 Alt+Tab 是「最近使用顺序」。快速按一下
（按下立刻松开）等于「切到第二近的那个」，而切换之后两个窗口的位置互换了，
所以再按一下就必然回到原来那个 —— 两个窗口之间来回跳，永远走不到第三个。
只有一直按住 Alt 才会在列表里继续前进，遥控器按一下松一下的场景用不了。

这里改成自己维护一份窗口列表和游标：每按一次游标往前走一格，绕完一圈回到
开头，跟手机的任务切换一样。
"""

import ctypes
import logging
import time
from ctypes import wintypes

LOGGER = logging.getLogger(__name__)

_user32 = ctypes.WinDLL("user32", use_last_error=True)
_kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
_dwmapi = ctypes.WinDLL("dwmapi")

_user32.GetForegroundWindow.restype = wintypes.HWND
_user32.GetForegroundWindow.argtypes = []
_user32.SetForegroundWindow.argtypes = [wintypes.HWND]
_user32.SetForegroundWindow.restype = wintypes.BOOL
_user32.BringWindowToTop.argtypes = [wintypes.HWND]
_user32.IsWindow.argtypes = [wintypes.HWND]
_user32.IsWindowVisible.argtypes = [wintypes.HWND]
_user32.IsIconic.argtypes = [wintypes.HWND]
_user32.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
_user32.GetWindowTextLengthW.argtypes = [wintypes.HWND]
_user32.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
_user32.GetClassNameW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
_user32.GetClassNameW.restype = ctypes.c_int
_user32.GetWindowLongW.argtypes = [wintypes.HWND, ctypes.c_int]
_user32.GetWindowLongW.restype = ctypes.c_long
_user32.GetWindowRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
_user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND,
                                             ctypes.POINTER(wintypes.DWORD)]
_user32.GetWindowThreadProcessId.restype = wintypes.DWORD
_user32.AttachThreadInput.argtypes = [wintypes.DWORD, wintypes.DWORD, wintypes.BOOL]
_user32.AttachThreadInput.restype = wintypes.BOOL
_user32.keybd_event.argtypes = [wintypes.BYTE, wintypes.BYTE, wintypes.DWORD,
                                ctypes.POINTER(ctypes.c_size_t)]

_WNDENUMPROC = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
_user32.EnumWindows.argtypes = [_WNDENUMPROC, wintypes.LPARAM]
_dwmapi.DwmGetWindowAttribute.argtypes = [wintypes.HWND, wintypes.DWORD,
                                          ctypes.c_void_p, wintypes.DWORD]
_dwmapi.DwmGetWindowAttribute.restype = ctypes.c_long

GWL_EXSTYLE = -20
WS_EX_TOOLWINDOW = 0x00000080
WS_EX_NOACTIVATE = 0x08000000
SW_RESTORE = 9
DWMWA_CLOAKED = 14

# 这些是系统壳窗口，不属于「应用」
SKIP_CLASSES = {
    "Shell_TrayWnd", "Shell_SecondaryTrayWnd", "Progman", "WorkerW",
    "Windows.UI.Core.CoreWindow", "ApplicationFrameWindow_Hidden",
    "SysShadow", "ForegroundStaging",
}

# 列表多久重建一次。太频繁会让顺序抖动，太久又看不到新开的窗口。
REFRESH_SECONDS = 12.0


def _title(hwnd):
    length = _user32.GetWindowTextLengthW(hwnd)
    if length <= 0:
        return ""
    buf = ctypes.create_unicode_buffer(length + 1)
    _user32.GetWindowTextW(hwnd, buf, length + 1)
    return buf.value


def _class_name(hwnd):
    buf = ctypes.create_unicode_buffer(256)
    _user32.GetClassNameW(hwnd, buf, 256)
    return buf.value


def _is_cloaked(hwnd):
    """UWP 应用会在身后留一堆隐形窗口，DWM 的 cloaked 标记能把它们滤掉。"""
    value = ctypes.c_int(0)
    try:
        _dwmapi.DwmGetWindowAttribute(wintypes.HWND(hwnd), DWMWA_CLOAKED,
                                      ctypes.byref(value), ctypes.sizeof(value))
    except Exception:
        return False
    return bool(value.value)


def _size(hwnd):
    rect = wintypes.RECT()
    if not _user32.GetWindowRect(hwnd, ctypes.byref(rect)):
        return 0, 0
    return rect.right - rect.left, rect.bottom - rect.top


def _collect():
    """按 Z 序（最上面在前）收集可以切换的顶层窗口。"""
    found = []

    def callback(hwnd, _lparam):
        if not _user32.IsWindowVisible(hwnd):
            return True
        if not _title(hwnd):
            return True
        if _class_name(hwnd) in SKIP_CLASSES:
            return True
        style = _user32.GetWindowLongW(hwnd, GWL_EXSTYLE)
        if style & WS_EX_TOOLWINDOW or style & WS_EX_NOACTIVATE:
            return True
        width, height = _size(hwnd)
        if width < 80 or height < 60:
            return True
        if _is_cloaked(hwnd):
            return True
        found.append(int(hwnd))
        return True

    _user32.EnumWindows(_WNDENUMPROC(callback), 0)
    return found


def _set_foreground(hwnd):
    """把窗口提到前台。后台进程直接调会被系统拦，先把输入队列挂到对方线程上。"""
    foreground = _user32.GetForegroundWindow()
    if foreground == hwnd:
        return True
    current = _kernel32.GetCurrentThreadId()
    attached = []
    for tid in (_user32.GetWindowThreadProcessId(foreground, None) if foreground else 0,
                _user32.GetWindowThreadProcessId(hwnd, None)):
        if tid and tid != current and tid not in attached:
            if _user32.AttachThreadInput(current, tid, True):
                attached.append(tid)
    try:
        _user32.BringWindowToTop(hwnd)
        ok = bool(_user32.SetForegroundWindow(hwnd))
    finally:
        for tid in attached:
            _user32.AttachThreadInput(current, tid, False)
    return ok


def _nudge_alt():
    """轻按一下 Alt：让系统认为本进程刚收到用户输入，前台锁才会放行。"""
    _user32.keybd_event(0x12, 0, 0, None)
    _user32.keybd_event(0x12, 0, 0x0002, None)


def _activate(hwnd):
    if _user32.IsIconic(hwnd):
        _user32.ShowWindow(hwnd, SW_RESTORE)
    if _user32.GetForegroundWindow() == hwnd:
        return True
    _set_foreground(hwnd)
    if _user32.GetForegroundWindow() == hwnd:
        return True
    # 系统前台锁偶尔还是会拦，补一次「假装刚按过键」再试
    _nudge_alt()
    _set_foreground(hwnd)
    return _user32.GetForegroundWindow() == hwnd


class AppCycler:
    """记住一份窗口顺序和当前位置，每按一次走一格。"""

    def __init__(self):
        self._order = []
        self._pos = -1
        self._built_at = 0.0

    def _rebuild(self, foreground):
        self._order = _collect()
        self._built_at = time.monotonic()
        try:
            self._pos = self._order.index(foreground)
        except ValueError:
            # 当前前台不在列表里（桌面、任务栏、弹窗），下一步从头开始
            self._pos = -1
        LOGGER.info("窗口列表已刷新：%d 个可切换窗口", len(self._order))

    def step(self, direction=1):
        """direction = 1 下一个，-1 上一个。返回 (成功?, 说明)。"""
        foreground = _user32.GetForegroundWindow()
        stale = (
            not self._order
            or time.monotonic() - self._built_at > REFRESH_SECONDS
            or any(not _user32.IsWindow(h) for h in self._order)
            or foreground not in self._order
        )
        if stale:
            self._rebuild(foreground)
        elif foreground != self._order[self._pos]:
            # 用户自己用鼠标/键盘切走了，游标跟上
            self._pos = self._order.index(foreground)

        if len(self._order) < 2:
            return False, "只有 %d 个可切换的窗口" % len(self._order)

        self._pos = (self._pos + direction) % len(self._order)
        target = self._order[self._pos]
        ok = _activate(target)
        self._built_at = time.monotonic()
        name = _title(target) or "窗口"
        if len(name) > 24:
            name = name[:24] + "…"
        arrow = "下一个" if direction > 0 else "上一个"
        return ok, "%s → %s（第 %d/%d 个）" % (arrow, name, self._pos + 1,
                                            len(self._order))


_CYCLER = AppCycler()


def cycle_next():
    return _CYCLER.step(1)


def cycle_prev():
    return _CYCLER.step(-1)


def reset():
    """清掉缓存，下次按重新收集（窗口变动很大时用）。"""
    _CYCLER._order = []
    _CYCLER._pos = -1
    _CYCLER._built_at = 0.0
