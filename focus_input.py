"""把键盘焦点送进当前窗口的输入框，省掉「先用鼠标点一下」。

做法：用 UI Automation 在前台窗口里找真正的文本输入控件，然后 SetFocus。
只找控件、不猜坐标，所以不会误点到发送按钮。

覆盖面（实测）：
    浏览器 / Electron 应用（Chrome、Edge、WorkBuddy、VS Code 网页壳）
        —— 能精确拿到页面里的输入框，耗时 100~250ms
    Win32 程序（记事本、各种对话框的文本框）
        —— 能拿到 Edit 控件
    微信、企业微信（Qt 自绘界面）
        —— UIA 里根本看不到输入框，这里会返回失败，可在设置里改用「点一下」兜底

SetFocus 不生效时（有些程序不响应 UIA 的聚焦请求），退化为在该控件中心点
一次真实鼠标左键，点完把鼠标位置还原，用户看不到指针乱跳。
"""

import ctypes
import time
from ctypes import wintypes

import comtypes.client

LOGGER_PREFIX = "[聚焦]"

_user32 = ctypes.WinDLL("user32", use_last_error=True)
_user32.GetForegroundWindow.restype = wintypes.HWND
_user32.GetCursorPos.argtypes = [ctypes.POINTER(wintypes.POINT)]
_user32.SetCursorPos.argtypes = [ctypes.c_int, ctypes.c_int]

CLSID_CUIAUTOMATION = "{ff48dba4-60ef-4201-aa87-54103eef594e}"

# UIA 属性/类型常量
UIA_CONTROL_TYPE = 30003
UIA_NAME = 30005
UIA_AUTOMATION_ID = 30011
UIA_IS_KEYBOARD_FOCUSABLE = 30009
UIA_IS_OFFSCREEN = 30022
UIA_IS_PASSWORD = 30019
UIA_VALUE_IS_READONLY = 30046
UIA_HAS_KEYBOARD_FOCUS = 30008

CT_EDIT = 50004
CT_DOCUMENT = 50030
TREE_DESCENDANTS = 4

# 输入框的最小尺寸，滤掉列表里的单格编辑项
MIN_WIDTH = 60
MIN_HEIGHT = 14
# 资源管理器的列头/属性单元格，class 固定叫这个，不是输入框
SKIP_CLASSES = {"UIProperty"}
# 浏览器自带的地址栏：页面上没有输入框时才会退而求其次选它
BROWSER_CHROME = {"OmniboxViewViews"}

# 上一次聚焦的结果，供界面日志取用
LAST_RESULT = (False, "")

_uia = None


def _client():
    """UIA 客户端创建一次就够，约 100ms。"""
    global _uia
    if _uia is None:
        # comtypes 的 gen 缓存被清过（重装依赖后常见）就没有 UIAutomationClient，
        # 先让它按 DLL 重新生成一次，再导入。
        comtypes.client.GetModule("UIAutomationCore.dll")
        from comtypes.gen import UIAutomationClient as UIA
        _uia = comtypes.client.CreateObject(CLSID_CUIAUTOMATION,
                                            interface=UIA.IUIAutomation)
    return _uia


def _rect(el):
    r = el.CurrentBoundingRectangle
    return r.left, r.top, r.right, r.bottom


def _prop(el, pid, default=None):
    try:
        return el.GetCurrentPropertyValue(pid)
    except Exception:
        return default


def _class_of(el):
    try:
        return str(el.CurrentClassName or "")
    except Exception:
        return ""


def _collect(uia, root, control_type):
    cond = uia.CreatePropertyCondition(UIA_CONTROL_TYPE, control_type)
    try:
        arr = root.FindAll(TREE_DESCENDANTS, cond)
    except Exception:
        return []
    return [arr.GetElement(i) for i in range(arr.Length)]


def _usable(uia, el, allow_document=False):
    """这个控件像不像能往里打字的输入框？"""
    try:
        if _prop(el, UIA_IS_OFFSCREEN, False):
            return False
        if _prop(el, UIA_IS_PASSWORD, False):
            return False
        if el.CurrentClassName in SKIP_CLASSES:
            return False
        left, top, right, bottom = _rect(el)
        if right - left < MIN_WIDTH or bottom - top < MIN_HEIGHT:
            return False
        readonly = _prop(el, UIA_VALUE_IS_READONLY, None)
        if readonly is True:
            return False
        if allow_document:
            return True
        if not _prop(el, UIA_IS_KEYBOARD_FOCUSABLE, False):
            return False
        return True
    except Exception:
        return False


def _same(uia, a, b):
    if a is None or b is None:
        return False
    try:
        return bool(uia.CompareElements(a, b))
    except Exception:
        return False


def _describe(el):
    try:
        name = str(_prop(el, UIA_NAME, "") or "").strip()
        aid = str(_prop(el, UIA_AUTOMATION_ID, "") or "").strip()
        cls = str(el.CurrentClassName or "").strip()
        ctype = int(_prop(el, UIA_CONTROL_TYPE, 0) or 0)
        tag = "网页区域" if ctype == CT_DOCUMENT else "输入框"
        bits = [tag]
        if name:
            bits.append(f"“{name[:20]}”")
        if aid:
            bits.append(aid)
        elif cls:
            bits.append(cls)
        return " ".join(bits)
    except Exception:
        return "输入框"


def _click_center(el):
    """点控件中心，点完把鼠标位置还原，用户看不到指针乱跳。"""
    left, top, right, bottom = _rect(el)
    if right <= left or bottom <= top:
        return False
    x, y = (left + right) // 2, (top + bottom) // 2
    point = wintypes.POINT()
    _user32.GetCursorPos(ctypes.byref(point))
    _user32.SetCursorPos(x, y)
    time.sleep(0.01)
    MOUSEEVENTF_LEFTDOWN = 0x0002
    MOUSEEVENTF_LEFTUP = 0x0004
    _user32.mouse_event(MOUSEEVENTF_LEFTDOWN, 0, 0, 0, 0)
    time.sleep(0.01)
    _user32.mouse_event(MOUSEEVENTF_LEFTUP, 0, 0, 0, 0)
    time.sleep(0.02)
    _user32.SetCursorPos(point.x, point.y)
    return True


def focus_foreground(allow_document=True, click_fallback=True, hwnd=None,
                     keep_existing=True):
    """把焦点送进前台窗口的输入框。

    hwnd 留空就用当前前台窗口（正常使用时都留空，测试时才指定）。
    keep_existing=True 时光标已经在某个输入框里就不动它，避免把用户
    正在编辑的位置抢走。
    返回 (成功?, 说明文字)。
    """
    try:
        uia = _client()
    except Exception as exc:
        return _done(False, f"UIA 初始化失败：{exc}")

    if hwnd is None:
        hwnd = _user32.GetForegroundWindow()
    if not hwnd:
        return _done(False, "没有前台窗口")
    try:
        root = uia.ElementFromHandle(hwnd)
    except Exception as exc:
        return _done(False, f"读取前台窗口失败：{exc}")

    if keep_existing:
        try:
            cur = uia.GetFocusedElement()
            if (cur is not None
                    and int(_prop(cur, UIA_CONTROL_TYPE, 0) or 0) == CT_EDIT
                    and _usable(uia, cur)):
                return _done(True, "光标本来就在输入框里")
        except Exception:
            pass

    started = time.monotonic()
    edits = [el for el in _collect(uia, root, CT_EDIT) if _usable(uia, el)]
    # 页面里的输入框优先；地址栏这类浏览器自带控件排后面
    content = [el for el in edits if _class_of(el) not in BROWSER_CHROME]
    chrome = [el for el in edits if _class_of(el) in BROWSER_CHROME]
    picked = content or chrome
    target = None
    if picked:
        # 已经持有焦点的那个优先，免得把光标从正在输入的地方抢走
        for el in picked:
            if _prop(el, UIA_HAS_KEYBOARD_FOCUS, False):
                target = el
                break
        if target is None:
            # 多个候选时取最靠下的：聊天框、搜索框通常都在窗口底部
            target = max(picked, key=lambda el: _rect(el)[3])
    elif allow_document:
        docs = [el for el in _collect(uia, root, CT_DOCUMENT)
                if _usable(uia, el, allow_document=True)]
        if docs:
            target = max(docs, key=lambda el: _rect(el)[3])

    if target is None:
        return _done(False, "这个程序里没找到可输入的输入框")

    try:
        target.SetFocus()
    except Exception:
        pass
    time.sleep(0.03)
    ok = _same(uia, target, uia.GetFocusedElement())
    note = _describe(target)
    if not ok and click_fallback:
        if _click_center(target):
            time.sleep(0.03)
            ok = _same(uia, target, uia.GetFocusedElement())
            note += "（用点击补的）"
    cost = int(1000 * (time.monotonic() - started))
    if ok:
        return _done(True, f"{note}，{cost}ms")
    return _done(False, f"找到 {note} 但焦点没落上去，{cost}ms")


def warmup():
    """预热：把 UIA 客户端建起来，并让 Chromium/Electron 顺手开启无障碍树。

    第一次访问某个 Chromium 应用的 UIA 树要 300~800ms（它得现场建树），
    预热过之后每次只要 60~150ms，按语音键时不会拖慢开麦。
    只读查询，不改焦点。
    """
    try:
        uia = _client()
        hwnd = _user32.GetForegroundWindow()
        if not hwnd:
            return
        root = uia.ElementFromHandle(hwnd)
        _collect(uia, root, CT_EDIT)
    except Exception:
        pass


def _done(ok, note):
    global LAST_RESULT
    LAST_RESULT = (ok, note)
    return ok, note
