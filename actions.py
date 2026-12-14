"""把遥控器按键翻译成电脑动作。

支持的动作类型：
    keys   —— 按键组合，如 "ctrl+shift+space"、"enter"、"win"、"media_play_pause"
    text   —— 直接输入一段文字
    app    —— 启动程序或打开文件
    url    —— 用默认浏览器打开网址
    volume —— 音量调节：up / down / mute
    mouse  —— 鼠标动作：scroll_up / scroll_down / click / left / right
    none   —— 不执行任何操作
"""

import ctypes
import logging
import os
import subprocess
import threading
import time
import webbrowser
from ctypes import wintypes

LOGGER = logging.getLogger(__name__)

INPUT_MOUSE = 0
INPUT_KEYBOARD = 1
KEYEVENTF_EXTENDEDKEY = 0x0001
KEYEVENTF_KEYUP = 0x0002
KEYEVENTF_UNICODE = 0x0004

MOUSEEVENTF_LEFTDOWN = 0x0002
MOUSEEVENTF_LEFTUP = 0x0004
MOUSEEVENTF_RIGHTDOWN = 0x0008
MOUSEEVENTF_RIGHTUP = 0x0010
MOUSEEVENTF_MIDDLEDOWN = 0x0020
MOUSEEVENTF_MIDDLEUP = 0x0040
MOUSEEVENTF_WHEEL = 0x0800
MOUSEEVENTF_HWHEEL = 0x01000
WHEEL_DELTA = 120


class _KEYBDINPUT(ctypes.Structure):
    _fields_ = [
        ("wVk", wintypes.WORD),
        ("wScan", wintypes.WORD),
        ("dwFlags", wintypes.DWORD),
        ("time", wintypes.DWORD),
        ("dwExtraInfo", ctypes.c_size_t),
    ]


class _MOUSEINPUT(ctypes.Structure):
    _fields_ = [
        ("dx", wintypes.LONG),
        ("dy", wintypes.LONG),
        ("mouseData", wintypes.DWORD),
        ("dwFlags", wintypes.DWORD),
        ("time", wintypes.DWORD),
        ("dwExtraInfo", ctypes.c_size_t),
    ]


class _HARDWAREINPUT(ctypes.Structure):
    _fields_ = [
        ("uMsg", wintypes.DWORD),
        ("wParamL", wintypes.WORD),
        ("wParamH", wintypes.WORD),
    ]


class _INPUTUNION(ctypes.Union):
    _fields_ = [("ki", _KEYBDINPUT), ("mi", _MOUSEINPUT), ("hi", _HARDWAREINPUT)]


class _INPUT(ctypes.Structure):
    _anonymous_ = ("u",)
    _fields_ = [("type", wintypes.DWORD), ("u", _INPUTUNION)]


_USER32 = ctypes.WinDLL("user32", use_last_error=True)
_USER32.SendInput.argtypes = [ctypes.c_uint, ctypes.POINTER(_INPUT), ctypes.c_int]
_USER32.SendInput.restype = ctypes.c_uint
_USER32.VkKeyScanW.argtypes = [ctypes.c_wchar]
_USER32.VkKeyScanW.restype = ctypes.c_short
_USER32.MapVirtualKeyW.argtypes = [ctypes.c_uint, ctypes.c_uint]
_USER32.MapVirtualKeyW.restype = ctypes.c_uint


def _send_inputs(events):
    """一次性把事件投进系统输入队列，不做任何等待。"""
    if not events:
        return True
    array = (_INPUT * len(events))(*events)
    sent = _USER32.SendInput(len(events), array, ctypes.sizeof(_INPUT))
    return sent == len(events)


def type_text(text):
    """用 SendInput 的 Unicode 通道输入文本，中文和表情都能打。"""
    payload = str(text)
    if not payload:
        return False
    units = payload.encode("utf-16-le")
    events = []
    for i in range(0, len(units), 2):
        code = int.from_bytes(units[i:i + 2], "little")
        events.append(_INPUT(type=INPUT_KEYBOARD, u=_INPUTUNION(
            ki=_KEYBDINPUT(wVk=0, wScan=code, dwFlags=KEYEVENTF_UNICODE, time=0,
                           dwExtraInfo=0))))
        events.append(_INPUT(type=INPUT_KEYBOARD, u=_INPUTUNION(
            ki=_KEYBDINPUT(wVk=0, wScan=code,
                           dwFlags=KEYEVENTF_UNICODE | KEYEVENTF_KEYUP,
                           time=0, dwExtraInfo=0))))
    # 太长时按 200 个字符一批发送，避免单次 SendInput 过大。
    for start in range(0, len(events), 400):
        if not _send_inputs(events[start:start + 400]):
            return False
        time.sleep(0.01)
    return True


def backspace(times=1):
    """回删若干字符：实时识别改口时先把多余的字删掉。"""
    count = max(0, int(times))
    if not count:
        return True
    events = []
    for _ in range(count):
        events.append(_key_event(0x08))
        events.append(_key_event(0x08, True))
    for start in range(0, len(events), 400):
        if not _send_inputs(events[start:start + 400]):
            return False
        time.sleep(0.005)
    return True


def copy_text(text):
    """把文本放进剪贴板。"""
    try:
        import win32clipboard
        import win32con

        win32clipboard.OpenClipboard()
        try:
            win32clipboard.EmptyClipboard()
            win32clipboard.SetClipboardData(win32con.CF_UNICODETEXT, str(text))
        finally:
            win32clipboard.CloseClipboard()
        return True
    except Exception as exc:
        LOGGER.warning("写剪贴板失败：%s", exc)
        return False

# 虚拟键码表。用 SendInput 直接投递，比 pyautogui 快一个数量级
#（pyautogui 每次按键前后默认各停 0.1 秒，组合键要 300~400ms）。
VK_CODES = {
    "ctrl": 0x11,
    "control": 0x11,
    "alt": 0x12,
    "menu_alt": 0x12,
    "shift": 0x10,
    "win": 0x5B,
    "lwin": 0x5B,
    "rwin": 0x5C,
    "ok": 0x0D,
    "enter": 0x0D,
    "return": 0x0D,
    "back": 0x1B,
    "esc": 0x1B,
    "escape": 0x1B,
    "tab": 0x09,
    "space": 0x20,
    "backspace": 0x08,
    "delete": 0x2E,
    "del": 0x2E,
    "insert": 0x2D,
    "up": 0x26,
    "down": 0x28,
    "left": 0x25,
    "right": 0x27,
    "pageup": 0x21,
    "pagedown": 0x22,
    "home": 0x24,
    "end": 0x23,
    "apps": 0x5D,
    "capslock": 0x14,
    "printscreen": 0x2C,
    "pause": 0x13,
    "volumeup": 0xAF,
    "volumedown": 0xAE,
    "volumemute": 0xAD,
    "playpause": 0xB3,
    "nexttrack": 0xB0,
    "prevtrack": 0xB1,
    "stop": 0xB2,
    "browserback": 0xA6,
    "browserforward": 0xA7,
    "browserrefresh": 0xA8,
}

# 这些键是小键盘/方向/媒体键，Windows 要求带 EXTENDEDKEY 标志。
EXTENDED_VKS = {
    0x21, 0x22, 0x23, 0x24, 0x25, 0x26, 0x27, 0x28, 0x2D, 0x2E,
    0x5B, 0x5C, 0x5D, 0x2C, 0x90, 0xAF, 0xAE, 0xAD, 0xB0, 0xB1, 0xB2, 0xB3,
    0xA6, 0xA7, 0xA8,
}


def _vk_of(name):
    """按键名 → (虚拟键码, 是否需要 Shift)。支持 a~z、0~9、f1~f24 和符号。"""
    key = str(name).strip().lower().replace("-", "").replace("_", "")
    if not key:
        return None, False
    if key in VK_CODES:
        return VK_CODES[key], False
    if key.startswith("media"):
        key = key[5:]
        if key in VK_CODES:
            return VK_CODES[key], False
    if len(key) >= 2 and key[0] == "f" and key[1:].isdigit():
        number = int(key[1:])
        if 1 <= number <= 24:
            return 0x6F + number, False
    if len(name.strip()) == 1:
        code = _USER32.VkKeyScanW(name.strip())
        if code != -1:
            return code & 0xFF, bool((code >> 8) & 1)
        char = name.strip().upper()
        if char.isascii() and char.isalnum():
            return ord(char), False
    return None, False


def _key_event(vk, up=False):
    flags = KEYEVENTF_KEYUP if up else 0
    if vk in EXTENDED_VKS:
        flags |= KEYEVENTF_EXTENDEDKEY
    # 真实键盘的按键一定带扫描码，只给虚拟键码时部分程序（Chromium/Electron
    # 的某些滚动与快捷键路径）会认为这不是正常按键。
    scan = _USER32.MapVirtualKeyW(vk, 0) & 0xFF
    return _INPUT(type=INPUT_KEYBOARD, u=_INPUTUNION(
        ki=_KEYBDINPUT(wVk=vk, wScan=scan, dwFlags=flags, time=0,
                       dwExtraInfo=0)))


def _tap_keys(vks, shift=False):
    """按下再松开一组键，全部一次 SendInput 投递，耗时不到 1ms。"""
    events = []
    if shift and 0x10 not in vks:
        events.append(_key_event(0x10))
    for vk in vks:
        events.append(_key_event(vk))
    for vk in reversed(vks):
        events.append(_key_event(vk, True))
    if shift and 0x10 not in vks:
        events.append(_key_event(0x10, True))
    return _send_inputs(events)


def _parse_vks(names):
    vks = []
    for name in names:
        vk, _ = _vk_of(name)
        if vk is None:
            LOGGER.warning("无法识别的按键名：%s", name)
            return None
        vks.append(vk)
    return vks


def keys_down(names):
    """按住一组键不松开（用于按住说话的热键）。"""
    vks = _parse_vks(names)
    if vks is None:
        return False
    return _send_inputs([_key_event(vk) for vk in vks])


def keys_up(names):
    """松开一组键，顺序与按下时相反。"""
    vks = _parse_vks(names)
    if vks is None:
        return False
    return _send_inputs([_key_event(vk, True) for vk in reversed(vks)])


def _apply_keys(value):
    parts = [p for p in str(value).replace("+", " ").split() if p]
    if not parts:
        return False
    vks = []
    shift = False
    for part in parts:
        vk, need_shift = _vk_of(part)
        if vk is None:
            LOGGER.warning("无法识别的按键名：%s", part)
            return False
        vks.append(vk)
        shift = shift or need_shift
    return _tap_keys(vks, shift)


def _apply_volume(value):
    """直接用系统音量键，立即生效且会弹出 Windows 原生音量条。"""
    mode = str(value).strip().lower()
    vk = {"up": 0xAF, "down": 0xAE, "mute": 0xAD,
          "volumeup": 0xAF, "volumedown": 0xAE, "volumemute": 0xAD}.get(mode)
    if vk is None:
        return False
    return _tap_keys([vk])


def _mouse_events(flags, data=0):
    events = []
    for flag in (flags if isinstance(flags, (list, tuple)) else [flags]):
        events.append(_INPUT(type=INPUT_MOUSE, u=_INPUTUNION(
            mi=_MOUSEINPUT(dx=0, dy=0, mouseData=data,
                           dwFlags=flag, time=0, dwExtraInfo=0))))
    return _send_inputs(events)


def _scroll(name, amount=WHEEL_DELTA):
    """发滚轮事件。amount 是滚轮单位，120 等于鼠标滚一格。"""
    if name.endswith("up"):
        return _mouse_events(MOUSEEVENTF_WHEEL, amount)
    if name.endswith("down"):
        return _mouse_events(MOUSEEVENTF_WHEEL, -amount)
    if name.endswith("left"):
        return _mouse_events(MOUSEEVENTF_HWHEEL, -amount)
    if name.endswith("right"):
        return _mouse_events(MOUSEEVENTF_HWHEEL, amount)
    return False


def _apply_mouse(value):
    mode = str(value).strip().lower()
    # 支持 scroll_down:100 —— 冒号后是滚轮单位，用来做小步平滑滚动
    amount = WHEEL_DELTA
    if ":" in mode:
        mode, _, raw = mode.partition(":")
        try:
            amount = max(1, min(2400, int(float(raw))))
        except ValueError:
            amount = WHEEL_DELTA
    if mode.startswith("scroll_"):
        return _scroll(mode, amount)
    if mode in ("scroll_up", "up"):
        return _scroll("scroll_up", amount)
    if mode in ("scroll_down", "down"):
        return _scroll("scroll_down", amount)
    if mode in ("click", "left"):
        return _mouse_events([MOUSEEVENTF_LEFTDOWN, MOUSEEVENTF_LEFTUP])
    if mode == "right":
        return _mouse_events([MOUSEEVENTF_RIGHTDOWN, MOUSEEVENTF_RIGHTUP])
    if mode == "middle":
        return _mouse_events([MOUSEEVENTF_MIDDLEDOWN, MOUSEEVENTF_MIDDLEUP])
    if mode == "double":
        return all(_mouse_events([MOUSEEVENTF_LEFTDOWN, MOUSEEVENTF_LEFTUP])
                   for _ in range(2))
    return False


def _apply_focus(value=""):
    """把光标送进当前程序的输入框，不用鼠标点。"""
    try:
        import focus_input
    except Exception as exc:
        LOGGER.warning("聚焦模块不可用：%s", exc)
        return False
    ok, note = focus_input.focus_foreground()
    LOGGER.info("聚焦输入框：%s", note)
    return ok


def _apply_switch(value):
    """按自己的顺序切换窗口：next = 下一个应用，prev = 上一个应用。

    不走 Alt+Tab —— 那个是「最近使用顺序」，按一下松一下会在两个窗口之间
    来回跳。详见 app_cycle.py 开头。
    """
    try:
        import app_cycle
    except Exception as exc:
        LOGGER.warning("切换模块不可用：%s", exc)
        return False
    direction = str(value).strip().lower()
    if direction in ("prev", "previous", "back", "up", "-1", "last"):
        ok, note = app_cycle.cycle_prev()
    else:
        ok, note = app_cycle.cycle_next()
    LOGGER.info("切换窗口：%s", note)
    return ok


def _apply_app(value):
    target = os.path.expandvars(str(value).strip())
    if not target:
        return False

    def launch():
        try:
            subprocess.Popen(["cmd", "/c", "start", "", target], shell=False,
                             creationflags=0x08000000)
        except Exception as exc:
            LOGGER.warning("启动程序失败：%s", exc)

    # 启动程序可能要几百毫秒，放到后台，别挡住下一个按键
    threading.Thread(target=launch, daemon=True).start()
    return True


def _apply_url(value):
    url = str(value).strip()
    if not url:
        return False
    threading.Thread(target=webbrowser.open, args=(url,), daemon=True).start()
    return True


# 按住可以连续触发的按键：方向、翻页、音量、切歌。
# 其余按键（回车、ESC、退格、开关类）按住只算一次，避免误触发一串。
REPEATABLE_KEYS = {
    "up", "down", "left", "right", "pageup", "pagedown",
    "volumeup", "volumedown", "nexttrack", "prevtrack",
}


def is_repeatable(action):
    """这个动作按住时该不该连发？"""
    if not isinstance(action, dict):
        return False
    kind = (action.get("type") or "none").strip().lower()
    value = str(action.get("value") or "").strip().lower()
    if kind == "volume":
        return value not in ("mute", "volumemute")
    if kind == "mouse":
        name = value.split(":", 1)[0]
        return name in ("scroll_up", "scroll_down", "scroll_left", "scroll_right")
    if kind in ("keys", "hotkey"):
        parts = [p for p in value.replace("+", " ").split() if p]
        if len(parts) != 1:
            return False
        key = parts[0].replace("-", "").replace("_", "")
        return key in REPEATABLE_KEYS
    return False


def execute(action):
    """执行一个动作配置，返回是否成功。"""
    if not isinstance(action, dict):
        return False
    kind = (action.get("type") or "none").strip().lower()
    value = action.get("value", "")
    try:
        if kind in ("none", "", "disabled"):
            return False
        if kind == "keys":
            return _apply_keys(value)
        if kind == "text":
            return type_text(value)
        if kind == "volume":
            return _apply_volume(value)
        if kind == "mouse":
            return _apply_mouse(value)
        if kind == "focus":
            return _apply_focus(value)
        if kind in ("app_next", "next_app", "switch_next"):
            return _apply_switch("next")
        if kind in ("app_prev", "prev_app", "switch_prev"):
            return _apply_switch("prev")
        if kind == "app":
            return _apply_app(value)
        if kind == "url":
            return _apply_url(value)
        if kind == "hotkey":
            return _apply_keys(value)
        LOGGER.warning("未知动作类型：%s", kind)
        return False
    except Exception as exc:
        LOGGER.warning("执行动作失败（%s / %s）：%s", kind, value, exc)
        return False


ACTION_TYPES = [
    {"type": "keys", "label": "按键组合", "hint": "例如 enter、esc、ctrl+shift+space、alt+tab"},
    {"type": "focus", "label": "聚焦输入框", "hint": "把光标自动放进当前程序的输入框，省掉用鼠标点一下"},
    {"type": "focus_voice", "label": "聚焦并开始说话", "hint": "先聚焦输入框，再开启免手持语音；再按一次结束"},
    {"type": "app_next", "label": "下一个应用", "hint": "按一下切到下一个窗口，连续按依次轮转（不是 Alt+Tab 的来回跳）"},
    {"type": "app_prev", "label": "上一个应用", "hint": "按一下切到上一个窗口，方向与「下一个」相反"},
    {"type": "volume", "label": "音量", "hint": "填 up / down / mute"},
    {"type": "mouse", "label": "鼠标", "hint": "填 scroll_up / scroll_down / click / right"},
    {"type": "app", "label": "启动程序", "hint": "例如 notepad、C:\\path\\app.exe"},
    {"type": "url", "label": "打开网址", "hint": "例如 https://www.bing.com"},
    {"type": "text", "label": "输入文字", "hint": "按下按键时直接键入这段文字"},
    {"type": "none", "label": "不执行", "hint": "该键忽略"},
]
