#!/usr/bin/env python3
"""新电脑环境自检：把「还缺什么」一次说清楚。

配合 setup_lite.bat 使用（装完依赖自动跑一遍），也可以单独运行：
    python setup_check.py

它只检查、不安装。缺的东西会打印出来怎么补。
"""

import json
import sys
from pathlib import Path

BASE = Path(__file__).resolve().parent
CONFIG_PATH = BASE / "lite_config.json"

YES = "  [有]   "
NO = "  [缺]   "
WARN = "  [注意] "

# 缺一个都跑不起来。第二个字段是 pip 包名，用来告诉用户装什么。
REQUIRED = [
    ("sounddevice", "sounddevice", "把声音写进虚拟声卡"),
    ("numpy", "numpy", "音频缓冲"),
    ("winrt.windows.devices.bluetooth", "winrt-runtime / winrt-Windows.Devices.Bluetooth", "连蓝牙遥控器"),
    ("winrt.windows.devices.bluetooth.genericattributeprofile",
     "winrt-Windows.Devices.Bluetooth.GenericAttributeProfile", "读遥控器的语音服务"),
    ("winrt.windows.storage.streams", "winrt-Windows.Storage.Streams", "读音频二进制流"),
    ("winrt.windows.foundation", "winrt-Windows.Foundation", "WinRT 异步调用"),
    ("comtypes", "comtypes", "把光标送进输入框"),
]

problems = []
notes = []


def line(mark, text):
    print(f"{mark}{text}")


def check_python():
    print("\n1. Python 环境")
    version = "%d.%d.%d" % sys.version_info[:3]
    if sys.version_info < (3, 9):
        line(NO, f"Python {version} 太旧，需要 3.9 以上")
        problems.append("升级 Python 到 3.9 以上（建议 3.11 / 3.12）")
        return False
    line(YES, f"Python {version}（{sys.executable}）")
    return True


def check_modules():
    print("\n2. Python 依赖")
    missing = []
    for module, package, purpose in REQUIRED:
        try:
            __import__(module)
            line(YES, f"{module}  —— {purpose}")
        except Exception as exc:
            line(NO, f"{module}  —— {purpose}（{type(exc).__name__}）")
            missing.append(package)
    if missing:
        problems.append("安装依赖：python -m pip install -r requirements.txt")
    # 本地识别是可选的，用输入法时不需要
    try:
        import warnings
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            import sherpa_onnx  # noqa: F401
        line(YES, "sherpa-onnx  —— 本地识别（已装，模型在界面里按需下载）")
    except Exception:
        line(WARN, "sherpa-onnx 未装 —— 只影响「本地模型」识别方式，"
                   "用微信输入法时不需要")
    return not missing


def check_audio():
    print("\n3. 虚拟声卡（VB-CABLE）")
    try:
        import sounddevice as sd
    except Exception:
        line(NO, "sounddevice 没装，先装上再来自检")
        problems.append("安装 sounddevice")
        return False
    try:
        devices = sd.query_devices()
    except Exception as exc:
        line(NO, f"读不到声卡列表：{exc}")
        problems.append("检查系统声音设备是否正常")
        return False

    inputs, outputs = [], []
    for info in devices:
        name = str(info.get("name") or "")
        if int(info.get("max_output_channels") or 0) > 0:
            outputs.append(name)
        if int(info.get("max_input_channels") or 0) > 0:
            inputs.append(name)

    has_in = any("cable input" in n.lower() for n in outputs)
    has_out = any("cable output" in n.lower() for n in inputs)
    if has_in and has_out:
        line(YES, "CABLE Input / CABLE Output 都在")
    else:
        if not has_in:
            line(NO, "找不到 CABLE Input（程序往这里写声音）")
        if not has_out:
            line(NO, "找不到 CABLE Output（输入法要从这里读声音）")
        problems.append("安装 VB-Audio Virtual Cable：https://vb-audio.com/Cable/ "
                        "（下载后解压，右键 VBCABLE_Setup_x64.exe → 以管理员身份运行 → Install）")
    return has_in and has_out


def check_wechat_ime():
    print("\n4. 微信输入法")
    try:
        import winreg
    except Exception:
        line(WARN, "读不了注册表，跳过检查")
        return True
    keywords = ("微信输入法", "微信键盘", "wechatime", "weixinime", "wechat ime")
    found = []
    roots = [
        (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall"),
        (winreg.HKEY_LOCAL_MACHINE,
         r"SOFTWARE\WOW6432Node\Microsoft\Windows\CurrentVersion\Uninstall"),
        (winreg.HKEY_CURRENT_USER, r"SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall"),
    ]
    for root, path in roots:
        try:
            with winreg.OpenKey(root, path) as key:
                for i in range(winreg.QueryInfoKey(key)[0]):
                    try:
                        name = winreg.EnumKey(key, i)
                        with winreg.OpenKey(key, name) as sub:
                            display = str(winreg.QueryValueEx(sub, "DisplayName")[0])
                        lowered = display.lower()
                        if any(k in lowered for k in keywords):
                            found.append(display)
                    except Exception:
                        continue
        except Exception:
            continue

    if found:
        line(YES, "已安装：" + "、".join(sorted(set(found))[:2]))
        notes.append("微信输入法里把麦克风改成 CABLE Output，否则它收到的是你真实麦克风的声音")
    else:
        line(NO, "没检测到微信输入法")
        problems.append("安装微信输入法：https://z.weixin.qq.com/ "
                        "（装完在设置里把麦克风选成 CABLE Output）")
    return bool(found)


def check_admin():
    print("\n5. 权限")
    try:
        import ctypes
        is_admin = bool(ctypes.windll.shell32.IsUserAnAdult() if False
                        else ctypes.windll.shell32.IsUserAnAdmin())
    except Exception:
        is_admin = False
    if is_admin:
        line(YES, "当前是管理员")
    else:
        line(WARN, "当前不是管理员 —— 运行 run_lite.bat 时会自动请求提权")
        notes.append("按键捕获需要管理员权限，run_lite.bat 会自动弹 UAC，点「是」即可")
    return True


def check_etw_flag():
    """检查 BthPort 的脱敏开关。

    Windows 11 默认把蓝牙 HID 通知截断成只剩 ATT 头，ETW 拿不到按键字节，
    表现就是「按键通道启动失败」或「按了没反应」。改注册表才能拿到完整报告。
    """
    print("\n6. 蓝牙按键数据（bthport 脱敏开关）")
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE,
                            r"SYSTEM\CurrentControlSet\Services\BTHPORT\Parameters") as key:
            value = winreg.QueryValueEx(key, "EtwLogSensitiveData")[0]
    except FileNotFoundError:
        value = 0
    except Exception as exc:
        line(WARN, f"读不了注册表（{type(exc).__name__}），跳过这项检查")
        return True
    if int(value or 0) == 1:
        line(YES, "EtwLogSensitiveData = 1，能拿到完整按键报告")
        return True
    line(NO, "EtwLogSensitiveData 没开 —— 按键会收不到或被截断")
    problems.append("开启按键数据（管理员）：python etw_setup.py")
    return False


def check_remote():
    """看遥控器配对没有。

    不用 WinRT 查（套间限制会报「single-threaded apartment」），
    直接读注册表：配对过的 BLE 设备一定会在这里留下一个设备键。
    """
    print("\n7. 遥控器")
    address = None
    if CONFIG_PATH.exists():
        try:
            address = json.loads(CONFIG_PATH.read_text(encoding="utf-8")).get("address")
        except Exception:
            address = None
    if not address:
        line(WARN, "配置里没有遥控器地址，程序启动时会自己扫描")
        return True

    mac = address.replace(":", "").replace("-", "").upper()
    try:
        import winreg
    except Exception:
        line(WARN, "读不了注册表，配对情况请自己确认")
        return True

    path = rf"SYSTEM\CurrentControlSet\Enum\BTHLE\Dev_{mac}"
    try:
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, path) as key:
            count = winreg.QueryInfoKey(key)[0]
            name = ""
            for i in range(count):
                try:
                    with winreg.OpenKey(key, winreg.EnumKey(key, i)) as sub:
                        name = str(winreg.QueryValueEx(sub, "FriendlyName")[0])
                except Exception:
                    continue
    except FileNotFoundError:
        line(NO, f"按地址 {address} 没找到已配对的设备 —— 遥控器还没配对")
        problems.append("配对遥控器：设置 → 蓝牙和其他设备 → 添加设备 →"
                        " 选列表里的遥控器（配对时按住「返回」+「主页」不放）")
        return False
    except PermissionError:
        line(WARN, "没权限读蓝牙设备表（用管理员再跑一次能查），请自己确认已配对")
        return True

    line(YES, f"已配对：{name or '设备已登记'}（{address}）")
    return True


def ensure_config():
    """没有配置文件就生成一份「走微信输入法」的，免得上来自动跑本地模型。"""
    print("\n8. 配置文件")
    if CONFIG_PATH.exists():
        line(YES, "lite_config.json 已存在，不动它")
        return
    address = ""  # 留空，由程序启动时自动扫描已配对设备
    try:
        import button_map
        del button_map
    except Exception:
        pass
    payload = {
        "address": address,
        "output_device": "CABLE Input",
        "gain": 4.0,
        "voice_hotkey": "ctrl,win",
        "voice_output": "hotkey",
        "long_talk": True,
        "long_talk_window": 0.9,
        "auto_focus_input": True,
        "repeat_delay": 0.32,
        "repeat_interval": 0.055,
        "arrow_mode": "scroll",
        "scroll_step": 100,
        "scroll_interval": 0.1,
        "double_tap_window": 0.6,
        "stt_refine": "off",
        "stt_refine_wait": False,
        "stt_language": "zh",
        "stt_auto_type": True,
        "stt_copy": True,
        "report_log": False,
        "auto_start": True,
    }
    CONFIG_PATH.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
                           encoding="utf-8")
    line(YES, "已生成 lite_config.json（语音走微信输入法，不需要本地模型）")


def main():
    print("=" * 58)
    print("  遥控语音桥 · 新电脑环境自检")
    print("=" * 58)

    check_python()
    check_modules()
    check_audio()
    check_wechat_ime()
    check_admin()
    check_etw_flag()
    check_remote()
    ensure_config()

    print("\n" + "=" * 58)
    if problems:
        print("还差这些，补完就能用：")
        for i, item in enumerate(problems, 1):
            print(f"  {i}. {item}")
    else:
        print("环境齐全，可以启动了。")
    if notes:
        print("\n顺手的提醒：")
        for item in notes:
            print(f"  · {item}")
    print("\n启动方式：右键 run_lite.bat → 以管理员身份运行")
    print("界面上打开 http://127.0.0.1:8765/")
    print("=" * 58)
    return 0 if not problems else 1


if __name__ == "__main__":
    sys.exit(main())
