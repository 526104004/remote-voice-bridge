"""开启 BthPort 的 ETW 完整载荷记录（EtwLogSensitiveData=1）并热生效。

Windows 11 的 bthport.sys 默认会把蓝牙 HID 通知截断成只剩 ATT 头（防键盘记录），
把 HKLM\\SYSTEM\\CurrentControlSet\\Services\\BTHPORT\\Parameters\\EtwLogSensitiveData
设为 1 后，ETW 才能拿到完整报告字节。无需重启，通过蓝牙无线电句柄的
IOCTL 0x00411008 传入 0x1000 即可让驱动重新读取参数。
"""

import ctypes
import ctypes.wintypes as wt
import winreg

PARAM_KEY = r"SYSTEM\CurrentControlSet\Services\BTHPORT\Parameters"
VALUE_NAME = "EtwLogSensitiveData"
IOCTL_BTH_SET_ETW_FLAG = 0x00411008
ETW_FLAG_SENSITIVE = 0x1000


def write_registry():
    key = winreg.CreateKeyEx(winreg.HKEY_LOCAL_MACHINE, PARAM_KEY, 0,
                             winreg.KEY_SET_VALUE | winreg.KEY_QUERY_VALUE)
    with key:
        try:
            current, _ = winreg.QueryValueEx(key, VALUE_NAME)
        except FileNotFoundError:
            current = None
        if current != 1:
            winreg.SetValueEx(key, VALUE_NAME, 0, winreg.REG_DWORD, 1)
            return True, current
        return False, current


def notify_radios():
    """枚举本地蓝牙无线电并把敏感数据标志推给驱动。"""
    bthprops = ctypes.WinDLL("bthprops.cpl", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

    class BLUETOOTH_FIND_RADIO_PARAMS(ctypes.Structure):
        _fields_ = [("dwSize", wt.DWORD)]

    bthprops.BluetoothFindFirstRadio.argtypes = [
        ctypes.POINTER(BLUETOOTH_FIND_RADIO_PARAMS), ctypes.POINTER(wt.HANDLE)]
    bthprops.BluetoothFindFirstRadio.restype = wt.HANDLE
    bthprops.BluetoothFindNextRadio.argtypes = [wt.HANDLE, ctypes.POINTER(wt.HANDLE)]
    bthprops.BluetoothFindNextRadio.restype = wt.BOOL
    bthprops.BluetoothFindRadioClose.argtypes = [wt.HANDLE]
    bthprops.BluetoothFindRadioClose.restype = wt.BOOL

    params = BLUETOOTH_FIND_RADIO_PARAMS(ctypes.sizeof(BLUETOOTH_FIND_RADIO_PARAMS))
    radio = wt.HANDLE()
    finder = bthprops.BluetoothFindFirstRadio(ctypes.byref(params), ctypes.byref(radio))
    if not finder:
        return 0, ctypes.get_last_error()

    count = 0
    try:
        while True:
            if radio.value:
                flag = wt.DWORD(ETW_FLAG_SENSITIVE)
                returned = wt.DWORD(0)
                ok = kernel32.DeviceIoControl(
                    radio, IOCTL_BTH_SET_ETW_FLAG,
                    ctypes.byref(flag), ctypes.sizeof(flag),
                    None, 0, ctypes.byref(returned), None)
                if ok:
                    count += 1
                kernel32.CloseHandle(radio)
            radio = wt.HANDLE()
            if not bthprops.BluetoothFindNextRadio(finder, ctypes.byref(radio)):
                break
    finally:
        bthprops.BluetoothFindRadioClose(finder)
    return count, 0


if __name__ == "__main__":
    changed, previous = write_registry()
    print("registry written:", changed, "previous:", previous)
    radios, err = notify_radios()
    print("radios notified:", radios, "error:", err)
