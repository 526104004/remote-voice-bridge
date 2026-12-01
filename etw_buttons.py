"""通过 BthPort ETW（Event 402）实时接收蓝牙遥控器按键。

G9N9N 的普通键走 HID over GATT，Windows 把 0x1812 服务独占，用户态
hidapi / Raw Input 都读不到。唯一可靠通道是蓝牙栈的 ETW 原始 ACL 数据。

Windows 11 默认会把 HID 通知截断成只剩 ATT 头，需要
HKLM\\SYSTEM\\CurrentControlSet\\Services\\BTHPORT\\Parameters\\EtwLogSensitiveData = 1
（见 etw_setup.py），并需要管理员权限。

本模块只负责「拿到按键」；按下/松开事件通过回调交给上层做映射。
"""

import ctypes
import ctypes.wintypes as wt
import json
import logging
import subprocess
import threading
import time

LOGGER = logging.getLogger(__name__)

PROVIDER_GUID = "{8a1f9517-3a8c-4a9e-a018-4f17a200f277}"
SESSION_NAME = "RemoteVoiceBridgeBth"
ACL_EVENT_ID = 402

EVENT_TRACE_REAL_TIME_MODE = 0x00000100
EVENT_TRACE_CONTROL_STOP = 1
EVENT_TRACE_CONTROL_FLUSH = 3
# 内核的自动 flush 只按整秒走，单次按键最多要等 1 秒。我们每 100ms 主动
# 冲一次缓冲区，按键延迟就能压到几十毫秒。
FLUSH_INTERVAL = 0.1
WNODE_FLAG_TRACED_GUID = 0x00020000
PROCESS_TRACE_MODE_REAL_TIME = 0x00000100
PROCESS_TRACE_MODE_EVENT_RECORD = 0x10000000
EVENT_CONTROL_CODE_ENABLE_PROVIDER = 1
TRACE_LEVEL_VERBOSE = 5

# HID 通知可能落在这几个 ATT 句柄上（0x1812 服务内部）。
HID_HANDLES = {0x0029, 0x0046}
# ATVV 控制特征，收到的是语音状态（如 AUDIO_STOP 00 02），必须排除。
EXCLUDED_HANDLES = {0x003C, 0x003D, 0x003E, 0x003F}

# 索引 → 按键名（8 字节 / 1 字节 / 2 字节索引报文）。
INDEX_BUTTONS = {
    0x01: "Power",
    0x02: "PlayPause",
    0x03: "Up",
    0x04: "Down",
    0x05: "Left",
    0x06: "Right",
    0x07: "Ok",
    0x08: "Mute",
    0x09: "Menu",
    0x0A: "Home",
    0x0B: "Back",
    0x0C: "VolumeUp",
    0x0D: "VolumeDown",
    0x0E: "YouTube",
    0x0F: "Netflix",
    0x10: "Custom",
    0x11: "Input",
}

# Consumer Usage → 按键名（Report 2 批次）。
USAGE_BUTTONS = {
    0x019E: "Power",
    0x00CD: "PlayPause",
    0x0042: "Up",
    0x0043: "Down",
    0x0044: "Left",
    0x0045: "Right",
    0x0041: "Ok",
    0x00E2: "Mute",
    0x0221: "Menu",
    0x0223: "Home",
    0x0224: "Back",
    0x00E9: "VolumeUp",
    0x00EA: "VolumeDown",
    0x0077: "YouTube",
    0x0078: "Netflix",
    0x0079: "Custom",
    0x0089: "Input",
    0x0189: "Input",
}

BUTTON_LABELS = {
    "Power": "电源",
    "PlayPause": "播放 / 暂停",
    "Up": "方向上",
    "Down": "方向下",
    "Left": "方向左",
    "Right": "方向右",
    "Ok": "确认 OK",
    "Mute": "静音",
    "Menu": "菜单",
    "Home": "主页",
    "Back": "返回",
    "VolumeUp": "音量 +",
    "VolumeDown": "音量 -",
    "YouTube": "YouTube",
    "Netflix": "Netflix",
    "Custom": "自定义键",
    "Input": "输入源",
}


def decode_report(value):
    """把 ATT 通知里的 HID 报告解成 (按键名, 是否按下)。"""
    if not value:
        return None
    length = len(value)

    if length >= 8:
        code = value[0]
        if code == 0:
            return (None, False)
        return (INDEX_BUTTONS.get(code), True)

    if length == 3:
        if value[0] in (0x01, 0x02):
            code = value[1]
            if value[0] == 0x01:
                return ((INDEX_BUTTONS.get(code), True) if code else (None, False))
            usage = int.from_bytes(value[1:3], "little")
            return ((USAGE_BUTTONS.get(usage), True) if usage else (None, False))
        usage = int.from_bytes(value[0:2], "little")
        return ((USAGE_BUTTONS.get(usage), True) if usage else (None, False))

    if length == 2:
        code = value[0]
        # 00 02 是 ATVV 的 AUDIO_STOP，不是播放键。
        if code == 0x00:
            return (None, False)
        if code in INDEX_BUTTONS:
            return (INDEX_BUTTONS[code], True)
        usage = int.from_bytes(value, "little")
        return ((USAGE_BUTTONS.get(usage), True) if usage else (None, False))

    if length == 1:
        code = value[0]
        if code == 0:
            return (None, False)
        return (INDEX_BUTTONS.get(code), True)

    return None


def extract_att(user_data):
    """在 ETW 事件负载里定位 HCI ACL → L2CAP → ATT 通知，返回 (handle, value)。"""
    limit = min(len(user_data) - 11, 96)
    for offset in range(0, max(0, limit) + 1):
        l2cap_length = int.from_bytes(user_data[offset + 4:offset + 6], "little")
        if l2cap_length < 3 or l2cap_length > 64:
            continue
        if int.from_bytes(user_data[offset + 6:offset + 8], "little") != 0x0004:
            continue
        if not int.from_bytes(user_data[offset:offset + 2], "little") & 0x0FFF:
            continue
        acl_length = int.from_bytes(user_data[offset + 2:offset + 4], "little")
        if acl_length != l2cap_length + 4:
            continue
        if user_data[offset + 8] not in (0x1B, 0x1D):
            continue
        handle = int.from_bytes(user_data[offset + 9:offset + 11], "little")
        value = user_data[offset + 11:offset + 8 + l2cap_length]
        return handle, value
    return None


class _GUID(ctypes.Structure):
    _fields_ = [("Data1", wt.DWORD), ("Data2", wt.WORD), ("Data3", wt.WORD),
                ("Data4", ctypes.c_ubyte * 8)]


class _WNODE_HEADER(ctypes.Structure):
    _fields_ = [
        ("BufferSize", wt.ULONG),
        ("ProviderId", wt.ULONG),
        ("HistoricalContext", ctypes.c_ulonglong),
        ("TimeStamp", ctypes.c_longlong),
        ("Guid", _GUID),
        ("ClientContext", wt.ULONG),
        ("Flags", wt.ULONG),
    ]


class _TRACE_PROPERTIES(ctypes.Structure):
    _fields_ = [
        ("Wnode", _WNODE_HEADER),
        ("BufferSize", wt.ULONG),
        ("MinimumBuffers", wt.LONG),
        ("MaximumBuffers", wt.LONG),
        ("LogFileMode", wt.ULONG),
        ("FlushTimer", wt.ULONG),
        ("EnableFlags", wt.ULONG),
        ("AgeLimit", wt.LONG),
        ("NumberOfBuffers", wt.ULONG),
        ("FreeBuffers", wt.ULONG),
        ("EventsLost", wt.ULONG),
        ("BuffersWritten", wt.ULONG),
        ("LogBuffersLost", wt.ULONG),
        ("RealTimeBuffersLost", wt.ULONG),
        ("LoggerThreadId", wt.HANDLE),
        ("LogFileNameOffset", wt.ULONG),
        ("LoggerNameOffset", wt.ULONG),
    ]


class _EVENT_TRACE_HEADER(ctypes.Structure):
    _fields_ = [
        ("Size", wt.USHORT),
        ("FieldTypeFlags", wt.USHORT),
        ("HeaderType", wt.USHORT),
        ("Marker", wt.USHORT),
        ("ThreadId", wt.ULONG),
        ("ProcessId", wt.ULONG),
        ("TimeStamp", ctypes.c_longlong),
        ("Guid", _GUID),
        ("KernelTime", wt.ULONG),
        ("UserTime", wt.ULONG),
    ]


class _SYSTEMTIME(ctypes.Structure):
    _fields_ = [("wYear", wt.WORD), ("wMonth", wt.WORD),
                ("wDayOfWeek", wt.WORD), ("wDay", wt.WORD),
                ("wHour", wt.WORD), ("wMinute", wt.WORD),
                ("wSecond", wt.WORD), ("wMilliseconds", wt.WORD)]


class _TIME_ZONE_INFORMATION(ctypes.Structure):
    _fields_ = [("Bias", wt.LONG), ("StandardName", wt.WCHAR * 32),
                ("StandardDate", _SYSTEMTIME), ("StandardBias", wt.LONG),
                ("DaylightName", wt.WCHAR * 32),
                ("DaylightDate", _SYSTEMTIME), ("DaylightBias", wt.LONG)]


class _EVENT_TRACE(ctypes.Structure):
    _fields_ = [
        ("Header", _EVENT_TRACE_HEADER),
        ("InstanceId", wt.ULONG),
        ("ParentInstanceId", wt.ULONG),
        ("ParentGuid", _GUID),
        ("MofData", ctypes.c_void_p),
        ("MofLength", wt.ULONG),
        ("ClientContext", wt.ULONG),
    ]


class _TRACE_LOGFILE_HEADER(ctypes.Structure):
    _fields_ = [
        ("BufferSize", wt.ULONG),
        ("Version", wt.ULONG),
        ("ProviderVersion", wt.ULONG),
        ("NumberOfProcessors", wt.ULONG),
        ("EndTime", ctypes.c_longlong),
        ("TimerResolution", wt.ULONG),
        ("MaximumFileSize", wt.ULONG),
        ("LogFileMode", wt.ULONG),
        ("BuffersWritten", wt.ULONG),
        ("LogInstanceGuid", _GUID),
        ("LoggerName", ctypes.c_void_p),
        ("LogFileName", ctypes.c_void_p),
        ("TimeZone", _TIME_ZONE_INFORMATION),
        ("BootTime", ctypes.c_longlong),
        ("PerfFreq", ctypes.c_longlong),
        ("StartTime", ctypes.c_longlong),
        ("ReservedFlags", wt.ULONG),
        ("BuffersLost", wt.ULONG),
    ]


class _EVENT_TRACE_LOGFILE(ctypes.Structure):
    _fields_ = [
        ("LogFileName", wt.LPWSTR),
        ("LoggerName", wt.LPWSTR),
        ("CurrentTime", ctypes.c_longlong),
        ("BuffersRead", wt.ULONG),
        ("ProcessTraceMode", wt.ULONG),
        ("CurrentEvent", _EVENT_TRACE),
        ("LogfileHeader", _TRACE_LOGFILE_HEADER),
        ("BufferCallback", ctypes.c_void_p),
        ("BufferSize", wt.ULONG),
        ("Filled", wt.ULONG),
        ("EventsLost", wt.ULONG),
        ("EventRecordCallback", ctypes.c_void_p),
        ("IsKernelTrace", wt.ULONG),
        ("Context", ctypes.c_void_p),
    ]


class _EVENT_HEADER(ctypes.Structure):
    _fields_ = [
        ("Size", wt.USHORT),
        ("HeaderType", wt.USHORT),
        ("Flags", wt.USHORT),
        ("EventProperty", wt.USHORT),
        ("ThreadId", wt.ULONG),
        ("ProcessId", wt.ULONG),
        ("TimeStamp", ctypes.c_longlong),
        ("ProviderId", _GUID),
        ("Id", wt.USHORT),
        ("Version", ctypes.c_ubyte),
        ("Channel", ctypes.c_ubyte),
        ("Level", ctypes.c_ubyte),
        ("Opcode", ctypes.c_ubyte),
        ("Task", wt.USHORT),
        ("Keyword", ctypes.c_ulonglong),
        ("KernelTime", wt.ULONG),
        ("UserTime", wt.ULONG),
        ("ActivityId", _GUID),
    ]


class _EVENT_RECORD(ctypes.Structure):
    _fields_ = [
        ("EventHeader", _EVENT_HEADER),
        ("ProcessorNumber", ctypes.c_ubyte),
        ("Alignment", ctypes.c_ubyte),
        ("LoggerId", wt.USHORT),
        ("ExtendedDataCount", wt.USHORT),
        ("UserDataLength", wt.USHORT),
        ("ExtendedData", ctypes.c_void_p),
        ("UserData", ctypes.c_void_p),
        ("UserContext", ctypes.c_void_p),
    ]


def is_admin():
    try:
        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except Exception:
        return False


_KERNEL32 = ctypes.WinDLL("kernel32", use_last_error=True)
_KERNEL32.QueryPerformanceCounter.argtypes = [ctypes.POINTER(ctypes.c_longlong)]
_KERNEL32.QueryPerformanceFrequency.argtypes = [ctypes.POINTER(ctypes.c_longlong)]


def event_lag_ms(timestamp):
    """事件时间戳 → 现在，算出「按键到我们收到」的延迟，用于验证通道是否够快。"""
    if not timestamp:
        return None
    try:
        # ClientContext=2 时是 FILETIME（100ns 起 1601，比 Unix 时间多 11644473600 秒）
        filetime_lag = ((time.time() + 11644473600) * 1e7 - timestamp) / 1e4
        if 0 <= filetime_lag <= 3000:
            return filetime_lag
        # ClientContext=1 时是 QPC 计数
        now = ctypes.c_longlong()
        freq = ctypes.c_longlong()
        _KERNEL32.QueryPerformanceCounter(ctypes.byref(now))
        _KERNEL32.QueryPerformanceFrequency(ctypes.byref(freq))
        if freq.value:
            qpc_lag = (now.value - timestamp) / float(freq.value) * 1000.0
            if 0 <= qpc_lag <= 3000:
                return qpc_lag
    except Exception:
        pass
    return None


def _api():
    """带完整参数声明的 advapi32，避免字符串被当成 ANSI 传入宽字符 API。"""
    advapi = ctypes.WinDLL("advapi32", use_last_error=True)
    advapi.StartTraceW.argtypes = [ctypes.POINTER(ctypes.c_ulonglong),
                                   ctypes.c_wchar_p, ctypes.c_void_p]
    advapi.StartTraceW.restype = ctypes.c_ulong
    advapi.ControlTraceW.argtypes = [ctypes.c_ulonglong, ctypes.c_wchar_p,
                                     ctypes.c_void_p, ctypes.c_ulong]
    advapi.ControlTraceW.restype = ctypes.c_ulong
    advapi.EnableTraceEx2.argtypes = [ctypes.c_ulonglong, ctypes.c_void_p,
                                      ctypes.c_ulong, ctypes.c_ubyte,
                                      ctypes.c_ulonglong, ctypes.c_ulonglong,
                                      ctypes.c_ulong, ctypes.c_void_p]
    advapi.EnableTraceEx2.restype = ctypes.c_ulong
    advapi.OpenTraceW.argtypes = [ctypes.c_void_p]
    advapi.OpenTraceW.restype = ctypes.c_ulonglong
    advapi.ProcessTrace.argtypes = [ctypes.POINTER(ctypes.c_ulonglong), ctypes.c_ulong,
                                    ctypes.c_void_p, ctypes.c_void_p]
    advapi.ProcessTrace.restype = ctypes.c_ulong
    advapi.CloseTrace.argtypes = [ctypes.c_ulonglong]
    advapi.CloseTrace.restype = ctypes.c_ulong
    return advapi


class EtwButtonReceiver:
    """实时 ETW 按键接收器。只在管理员权限下可用。"""

    def __init__(self, on_report=None):
        self.on_report = on_report or (lambda *a, **k: None)
        self._stop = threading.Event()
        self._flush_stop = threading.Event()
        self._flush_thread = None
        self._thread = None
        self._trace_handle = None
        self._session_handle = None
        self._callback_ref = None
        self._props_buf = None
        self._logfile = None
        self._via_logman = False
        self.error = None
        self.started = threading.Event()
        self.last_lag_ms = None

    # ---------- 对外接口 ----------

    def start(self):
        if not is_admin():
            self.error = "需要以管理员身份运行才能读取遥控器按键"
            return False
        self._thread = threading.Thread(target=self._run, daemon=True,
                                        name="etw-buttons")
        self._thread.start()
        self.started.wait(6.0)
        return self.error is None

    def stop(self):
        self._stop.set()
        self._stop_flush()
        try:
            self._stop_session()
        except Exception:
            pass
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=3)

    def alive(self):
        return bool(self._thread and self._thread.is_alive())

    # ---------- ETW 会话 ----------

    def _build_props(self):
        size = ctypes.sizeof(_TRACE_PROPERTIES)
        name = SESSION_NAME + "\0"
        buf = ctypes.create_string_buffer(size + ctypes.sizeof(ctypes.c_wchar) * len(name))
        props = ctypes.cast(buf, ctypes.POINTER(_TRACE_PROPERTIES))
        props.contents.Wnode.BufferSize = len(buf)
        props.contents.Wnode.Flags = WNODE_FLAG_TRACED_GUID
        props.contents.Wnode.ClientContext = 1
        props.contents.LogFileMode = EVENT_TRACE_REAL_TIME_MODE
        props.contents.BufferSize = 16
        props.contents.MinimumBuffers = 4
        props.contents.MaximumBuffers = 24
        props.contents.FlushTimer = 1
        props.contents.LoggerNameOffset = size
        ctypes.memmove(ctypes.addressof(buf) + size, name,
                       ctypes.sizeof(ctypes.c_wchar) * len(name))
        return buf, props

    def _start_session(self):
        advapi = _api()
        guid = _GUID()
        ctypes.windll.ole32.CLSIDFromString(ctypes.c_wchar_p(PROVIDER_GUID),
                                            ctypes.byref(guid))

        self._props_buf, props = self._build_props()
        handle = ctypes.c_ulonglong()
        result = advapi.StartTraceW(ctypes.byref(handle), SESSION_NAME, props)
        if result == 183:  # ERROR_ALREADY_EXISTS
            advapi.ControlTraceW(0, SESSION_NAME, props, EVENT_TRACE_CONTROL_STOP)
            self._props_buf, props = self._build_props()
            result = advapi.StartTraceW(ctypes.byref(handle), SESSION_NAME, props)
        if result == 0:
            self._session_handle = handle.value
            result = advapi.EnableTraceEx2(handle, ctypes.byref(guid),
                                           EVENT_CONTROL_CODE_ENABLE_PROVIDER,
                                           TRACE_LEVEL_VERBOSE, 0xFFFFFFFFFFFFFFFF,
                                           0, 0, None)
            if result != 0:
                advapi.ControlTraceW(0, SESSION_NAME, props, EVENT_TRACE_CONTROL_STOP)
                self._props_buf = None
                raise OSError("EnableTraceEx2 失败：%d" % result)
            self._start_flush()
            return

        # 部分系统上用户态 StartTrace 实时模式不可用（返回 161），退回 logman 建会话。
        self._start_via_logman()

    def _start_via_logman(self):
        self._run_logman("stop")
        flags = ["start", SESSION_NAME, "-p", PROVIDER_GUID,
                 "0xFFFFFFFFFFFFFFFF", str(TRACE_LEVEL_VERBOSE), "-rt", "-ets"]
        completed = subprocess.run(["logman"] + flags, capture_output=True,
                                   creationflags=0x08000000)
        if completed.returncode != 0:
            detail = (completed.stderr or completed.stdout).decode("mbcs", "ignore").strip()
            raise OSError("无法创建 ETW 实时会话：%s" % (detail or completed.returncode))
        self._via_logman = True
        self._session_handle = None
        time.sleep(0.2)
        self._start_flush()

    def _run_logman(self, action):
        try:
            subprocess.run(["logman", action, SESSION_NAME, "-ets"],
                           capture_output=True, creationflags=0x08000000, timeout=10)
        except Exception:
            pass

    # ---------- 主动 flush ----------

    def _start_flush(self):
        if self._flush_thread and self._flush_thread.is_alive():
            return
        self._flush_stop.clear()
        self._flush_thread = threading.Thread(target=self._flush_loop, daemon=True,
                                              name="etw-flush")
        self._flush_thread.start()

    def _stop_flush(self):
        self._flush_stop.set()
        if self._flush_thread and self._flush_thread.is_alive():
            self._flush_thread.join(timeout=2)
        self._flush_thread = None

    def _flush_loop(self):
        advapi = _api()
        props_buffer, props = self._build_props()
        while not self._flush_stop.wait(FLUSH_INTERVAL):
            try:
                advapi.ControlTraceW(0, SESSION_NAME, props,
                                     EVENT_TRACE_CONTROL_FLUSH)
            except Exception:
                pass
        self._flush_buffer = props_buffer

    def _open_trace(self):
        advapi = _api()
        logfile = _EVENT_TRACE_LOGFILE()
        logfile.LoggerName = SESSION_NAME
        logfile.ProcessTraceMode = (PROCESS_TRACE_MODE_REAL_TIME |
                                    PROCESS_TRACE_MODE_EVENT_RECORD)
        self._callback = ctypes.WINFUNCTYPE(None, ctypes.c_void_p)(self._on_event)
        logfile.EventRecordCallback = ctypes.cast(self._callback, ctypes.c_void_p)
        self._logfile = logfile
        handle = advapi.OpenTraceW(ctypes.byref(logfile))
        if handle == ctypes.c_ulonglong(-1).value or handle is None:
            raise OSError("OpenTrace 失败：%d" % ctypes.get_last_error())
        self._trace_handle = handle
        return handle

    def _stop_session(self):
        advapi = _api()
        if self._trace_handle:
            advapi.CloseTrace(ctypes.c_ulonglong(self._trace_handle))
            self._trace_handle = None
        if self._via_logman:
            self._run_logman("stop")
            self._via_logman = False
        if self._props_buf is not None:
            props = ctypes.cast(self._props_buf, ctypes.POINTER(_TRACE_PROPERTIES))
            advapi.ControlTraceW(0, SESSION_NAME, props, EVENT_TRACE_CONTROL_STOP)
            self._props_buf = None

    def _run(self):
        try:
            self._start_session()
            handle = self._open_trace()
            self.started.set()
            advapi = _api()
            handles = (ctypes.c_ulonglong * 1)(handle)
            advapi.ProcessTrace(handles, 1, None, None)
        except Exception as exc:
            self.error = str(exc)
            LOGGER.warning("ETW 按键通道启动失败：%s", exc)
            self.started.set()
        finally:
            self._stop_flush()
            try:
                self._stop_session()
            except Exception:
                pass

    # ---------- 事件处理 ----------

    def _on_event(self, record_ptr):
        try:
            if not record_ptr or self._stop.is_set():
                return
            record = ctypes.cast(record_ptr, ctypes.POINTER(_EVENT_RECORD)).contents
            if record.EventHeader.Id != ACL_EVENT_ID:
                return
            data = ctypes.string_at(record.UserData, record.UserDataLength)
            att = extract_att(data)
            if not att:
                return
            handle, value = att
            if handle in EXCLUDED_HANDLES:
                return
            if HID_HANDLES and handle not in HID_HANDLES:
                return
            parsed = decode_report(value)
            if not parsed:
                return
            button, down = parsed
            lag = event_lag_ms(record.EventHeader.TimeStamp)
            if lag is not None:
                self.last_lag_ms = round(lag, 1)
            self.on_report(button, down, handle, value)
        except Exception:
            pass


def main():
    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)s %(levelname)s %(message)s")
    if not is_admin():
        print("请以管理员身份运行")
        return 1

    def report(button, down, handle, value):
        print("%s  %-10s %s  handle=0x%04X  %s" % (
            time.strftime("%H:%M:%S"),
            button or "(松开/未知)",
            "按下" if down else "松开",
            handle, value.hex(" ")), flush=True)

    receiver = EtwButtonReceiver(report)
    if not receiver.start():
        print("启动失败：", receiver.error)
        return 1
    print("ETW 按键监听中，按 Ctrl+C 结束……", flush=True)
    try:
        while True:
            time.sleep(0.5)
    except KeyboardInterrupt:
        pass
    receiver.stop()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
