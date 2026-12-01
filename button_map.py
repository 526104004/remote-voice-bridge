"""按键映射配置：每个实体键对应一个电脑动作。"""

import json
from pathlib import Path

BASE = Path(__file__).resolve().parent
# 本机实际生效的映射（每台机器各自一份，不入库）
MAP_PATH = BASE / "button_map.json"
# 出厂默认映射（随仓库走，换了电脑拉下来就是这个）
DEFAULT_PATH = BASE / "defaults.json"

# 按键顺序即界面显示顺序。
BUTTON_ORDER = [
    "Up", "Down", "Left", "Right", "Ok", "Back", "Home", "Menu",
    "VolumeUp", "VolumeDown", "Mute", "PlayPause",
    "Power", "YouTube", "Netflix", "Custom", "Input",
]

BUTTON_LABELS = {
    "Up": "方向上",
    "Down": "方向下",
    "Left": "方向左",
    "Right": "方向右",
    "Ok": "确认 OK",
    "Back": "返回",
    "Home": "主页",
    "Menu": "菜单",
    "VolumeUp": "音量 +",
    "VolumeDown": "音量 -",
    "Mute": "静音",
    "PlayPause": "播放 / 暂停",
    "Power": "电源",
    "YouTube": "YouTube",
    "Netflix": "Netflix",
    "Custom": "自定义键",
    "Input": "输入源",
}

DEFAULT_BUTTONS = {
    "Up": {"type": "keys", "value": "up"},
    "Down": {"type": "keys", "value": "down"},
    "Left": {"type": "keys", "value": "left"},
    "Right": {"type": "keys", "value": "right"},
    "Ok": {"type": "keys", "value": "enter"},
    "Back": {"type": "keys", "value": "esc"},
    "Home": {"type": "keys", "value": "win"},
    "Menu": {"type": "keys", "value": "apps"},
    "VolumeUp": {"type": "keys", "value": "volumeup"},
    "VolumeDown": {"type": "keys", "value": "volumedown"},
    "Mute": {"type": "keys", "value": "volumemute"},
    "PlayPause": {"type": "keys", "value": "playpause"},
    "Power": {"type": "none", "value": ""},
    "YouTube": {"type": "none", "value": ""},
    "Netflix": {"type": "none", "value": ""},
    "Custom": {"type": "focus_voice", "value": "", "trigger": "double"},
    "Input": {"type": "none", "value": ""},
}


def _read_buttons(path):
    """读取一个映射文件里的 buttons，读不到就返回 None。"""
    if not path.exists():
        return None
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return None
    buttons = raw.get("buttons") if isinstance(raw, dict) else None
    return buttons if isinstance(buttons, dict) else None


def _norm_action(action):
    return {
        "type": str(action.get("type") or "none"),
        "value": str(action.get("value") or ""),
        "trigger": norm_trigger(action.get("trigger")),
    }


def default_map():
    """默认映射。

    优先级：defaults.json（跟着仓库走，换电脑自带）> 代码里的 DEFAULT_BUTTONS。
    这样在一台机器上调好的整套按键，只要点一次「存为默认」，别的机器
    git pull 下来就自动是这套，不用重新配。
    """
    data = {}
    for key, value in DEFAULT_BUTTONS.items():
        item = dict(value)
        item.setdefault("trigger", "press")
        data[key] = item
    shipped = _read_buttons(DEFAULT_PATH)
    if shipped:
        for key, action in shipped.items():
            if key in data and isinstance(action, dict):
                data[key] = _norm_action(action)
    return data


def save_defaults(buttons):
    """把当前映射写进 defaults.json —— 之后所有电脑的默认值都是它。"""
    payload = {"version": 4, "buttons": {}}
    for key in BUTTON_ORDER:
        payload["buttons"][key] = _norm_action(
            buttons.get(key) or {"type": "none", "value": ""})
    DEFAULT_PATH.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
                            encoding="utf-8")
    return DEFAULT_PATH


# 触发方式：press = 按一下就执行；double = 连按两下才执行（防误触）
TRIGGER_LABELS = {"press": "按一下", "double": "连按两下"}


def norm_trigger(value):
    """把触发方式收敛成两个合法值，脏数据一律当「按一下」。"""
    text = str(value or "press").strip().lower()
    return text if text in TRIGGER_LABELS else "press"


def load_map():
    """本机映射覆盖默认映射，缺失的键用默认值补齐。"""
    data = default_map()
    local = _read_buttons(MAP_PATH)
    if local:
        for key, action in local.items():
            if key in data and isinstance(action, dict):
                data[key] = _norm_action(action)
    return data


def save_map(buttons):
    payload = {"version": 4, "buttons": {}}
    for key in BUTTON_ORDER:
        payload["buttons"][key] = _norm_action(
            buttons.get(key) or {"type": "none", "value": ""})
    MAP_PATH.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
                        encoding="utf-8")


def describe(button, action):
    """给界面/日志用的可读描述。"""
    label = BUTTON_LABELS.get(button, button)
    kind = (action or {}).get("type", "none")
    value = (action or {}).get("value", "")
    if norm_trigger((action or {}).get("trigger")) == "double":
        label = "%s（连按两下）" % label
    if kind in ("none", ""):
        return "%s → 不执行" % label
    return "%s → %s %s" % (label, kind, value)
