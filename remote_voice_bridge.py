#!/usr/bin/env python3
"""把蓝牙遥控器的 ATVV 语音流桥接到 Windows 虚拟声卡。

Windows 不会把 Google 遥控器注册成麦克风，但会把它识别成 BLE HID 设备。
本程序用 WinRT 原生 GATT 连接遥控器的 ATVV 服务，读取语音键触发的
IMA ADPCM 流，解码后写入 VB-CABLE 的 CABLE Input，这样 WorkBuddy 或任意
语音输入法都能从 CABLE Output 读到声音。
"""

import argparse
import logging
import signal
import struct
import sys
import threading
import time
from collections import deque

import sounddevice as sd
from winrt.windows.devices.bluetooth import BluetoothLEDevice
from winrt.windows.devices.bluetooth.genericattributeprofile import (
    GattClientCharacteristicConfigurationDescriptorValue,
)
from winrt.windows.storage.streams import DataReader

ATVV_SERVICE_PREFIX = "ab5e0001"
CHAR_TX_PREFIX = "ab5e0002"
CHAR_RX_PREFIX = "ab5e0003"
CHAR_CTL_PREFIX = "ab5e0004"

CAPS_REQUEST = bytes([0x0A, 0x01, 0x00, 0x00, 0x03, 0x03])
MIC_OPEN = bytes([0x0C, 0x00])          # 主机请求遥控器开麦（也能用于重新开麦）
MIC_CLOSE_OPCODE = 0x0D                 # 主机请求遥控器关麦
MIC_EXTEND_OPCODE = 0x0E                # 保活，防止遥控器自己关麦
SAMPLE_RATE = 16000

# ---- 长对话（免手持）----
# 轻点（按下到松开 < HOLD_SECONDS）不当作说话；连点两次就进入「长对话」：
# 程序向遥控器发 MIC_OPEN 让它持续推流，并一直按住输入法热键，说到累为止，
# 再按一次语音键结束。长按（>= HOLD_SECONDS）仍然是松手即停的对讲机模式。
HOLD_SECONDS = 0.7          # 长按阈值
TAP_WINDOW = 0.9            # 两次轻点之间的最大间隔
REOPEN_TIMEOUT = 5.0        # 请求重开麦后等音频的超时
MAX_HANDS_FREE = 300.0      # 单次长对话最长 5 分钟
MAX_REOPEN_ATTEMPTS = 3     # 遥控器自己关麦后最多自动重开几次
SUPPRESS_SECONDS = 1.5      # 结束长对话后忽略残留通知的时间

ADPCM_STEP = [
    7, 8, 9, 10, 11, 12, 13, 14, 16, 17, 19, 21, 23, 25, 28, 31,
    34, 37, 41, 45, 50, 55, 60, 66, 73, 80, 88, 97, 107, 118, 130, 143,
    157, 173, 190, 209, 230, 253, 279, 307, 337, 371, 408, 449, 494, 544,
    598, 658, 724, 796, 876, 963, 1060, 1166, 1282, 1411, 1552, 1707,
    1878, 2066, 2272, 2499, 2749, 3024, 3327, 3660, 4026, 4428, 4871,
    5358, 5894, 6484, 7132, 7845, 8630, 9493, 10442, 11487, 12635,
    13899, 15289, 16818, 18500, 20350, 22385, 24623, 27086, 29794, 32767,
]
ADPCM_INDEX = [-1, -1, -1, -1, 2, 4, 6, 8, -1, -1, -1, -1, 2, 4, 6, 8]


class AdpcmDecoder:
    """IMA ADPCM，Google 遥控器高 nibble 在前，16 kHz 单声道。"""

    def __init__(self):
        self.pred = 0
        self.idx = 0
        self.last_samples = []

    def reset(self):
        self.pred = 0
        self.idx = 0

    def sync(self, predictor, step_index):
        self.pred = predictor
        self.idx = max(0, min(88, step_index))

    def _nibble(self, n):
        step = ADPCM_STEP[self.idx]
        diff = step >> 3
        if n & 4:
            diff += step
        if n & 2:
            diff += step >> 1
        if n & 1:
            diff += step >> 2
        self.pred += -diff if (n & 8) else diff
        self.pred = max(-32768, min(32767, self.pred))
        self.idx += ADPCM_INDEX[n & 15]
        self.idx = max(0, min(88, self.idx))
        return self.pred / 32768.0

    def decode(self, data):
        out = []
        for byte in data:
            out.append(self._nibble((byte >> 4) & 15))
            out.append(self._nibble(byte & 15))
        self.last_samples = out
        return out


class Biquad:
    def __init__(self, b0, b1, b2, a1, a2):
        self.b0, self.b1, self.b2, self.a1, self.a2 = b0, b1, b2, a1, a2
        self.z1 = self.z2 = 0.0

    @staticmethod
    def highpass(f0, fs, q):
        import math
        w = 2 * math.pi * f0 / fs
        cw, al = math.cos(w), math.sin(w) / (2 * q)
        a0 = 1 + al
        return Biquad((1 + cw) / 2 / a0, -(1 + cw) / a0, (1 + cw) / 2 / a0,
                      -2 * cw / a0, (1 - al) / a0)

    def run(self, x):
        y = self.b0 * x + self.z1
        self.z1 = self.b1 * x - self.a1 * y + self.z2
        self.z2 = self.b2 * x - self.a2 * y
        return y


class VoiceDSP:
    def __init__(self, gain=4.0):
        self.hp = Biquad.highpass(80, SAMPLE_RATE, 0.707)
        self.gain = gain
        self.peak = 0.0

    def reset(self):
        self.hp.z1 = self.hp.z2 = 0.0
        self.peak = 0.0

    def process(self, samples):
        out = []
        for s in samples:
            x = self.hp.run(s if abs(s) < 1e6 else 0.0) * self.gain
            self.peak = max(abs(x), self.peak * 0.9995)
            attenuation = min(1.0, 0.95 / max(self.peak, 1e-6))
            out.append(x * attenuation)
        return out


class RingBuffer:
    def __init__(self, capacity=16000):
        self.cap = capacity
        self.buf = deque()
        self.lock = threading.Lock()

    def push(self, samples):
        with self.lock:
            for value in samples:
                if len(self.buf) >= self.cap:
                    self.buf.popleft()
                self.buf.append(value)

    def pop(self, count):
        with self.lock:
            values = [self.buf.popleft() if self.buf else 0.0 for _ in range(count)]
        return values

    def clear(self):
        with self.lock:
            self.buf.clear()


class RemoteVoiceBridge:
    def __init__(self, address=None, device=None, gain=4.0, voice_hotkey=None,
                 status_cb=None, level_cb=None, utterance_cb=None,
                 long_talk=True, tap_window=TAP_WINDOW, mic_cb=None):
        self.address = address
        self.device = device
        self.gain = gain
        self.voice_hotkey = [k.strip().lower() for k in voice_hotkey.split(",") if k.strip()] if voice_hotkey else []
        self.status_cb = status_cb
        self.level_cb = level_cb
        self.utterance_cb = utterance_cb
        # 语音键按下时回调，用来把光标先送进输入框（在后台线程里跑）
        self.mic_cb = mic_cb
        self.long_talk = bool(long_talk)
        self.tap_window = max(0.3, float(tap_window or TAP_WINDOW))
        self.capture = []
        self.capture_lock = threading.Lock()
        # 每段话（按住说话 / 一次长对话）一个编号，实时识别靠它判断换没换新的一段
        self.speech_epoch = 0
        self.ring = RingBuffer()
        self.dsp = VoiceDSP(gain)
        self.decoder = AdpcmDecoder()
        self.audio_buf = bytearray()
        self.frame_size = 160
        self.pending_sync = None
        self.sync_wait = 0
        self.streaming = False
        self.stream_id = None
        self.handshake_ready = False
        self._reset_sent = False
        self.native_device = None
        self.tx = None
        self.chars = None
        self.rx_char = None
        self.ctl_char = None
        self.notify_tokens = []
        self.audio_stream = None
        self._stop = threading.Event()          # 退出整个桥接
        self._stream_stop = threading.Event()    # 只结束保活线程
        self._keepalive_thread = None
        self._gatt_thread = None
        self._rx_count = 0
        self._rx_started = 0.0
        self._rx_ended = 0.0
        # 长对话状态
        self.hands_free = False
        self._press_at = 0.0
        self._tap_at = 0.0
        self._hands_free_started = 0.0
        self._reopen_deadline = 0.0
        self._reopen_retry_at = 0.0
        self._reopen_attempts = 0
        self._suppress_until = 0.0
        self._hotkey_down = False
        self._monitor_stop = threading.Event()
        self._monitor_thread = None

    def find_output_device(self):
        devices = sd.query_devices()
        target = (self.device or "CABLE Input").lower()
        for index, info in enumerate(devices):
            if info["max_output_channels"] > 0 and target in info["name"].lower():
                return index, info["name"]
        candidates = [f'{i}: {d["name"]}' for i, d in enumerate(devices)
                      if d["max_output_channels"] > 0]
        raise RuntimeError(f'找不到输出设备 {self.device or "CABLE Input"}；可选：' + "; ".join(candidates))

    def audio_callback(self, outdata, frames, time, status):
        if status:
            logging.warning("音频回调状态：%s", status)
        outdata[:, 0] = self.ring.pop(frames)

    def _write(self, data):
        if self.tx is None:
            return
        try:
            op = self.tx.write_value_async(data)
        except Exception as exc:
            logging.warning("写 TX 失败：%s", exc)
            return
        try:
            status = op.get()
            if status != 0:
                logging.warning("写 TX 失败，状态 %s", status)
        except RuntimeError:
            # 当前线程是单线程套间（STA），不能阻塞等待异步完成；
            # 写操作已经提交给蓝牙栈，会自己完成，这里不需要等。
            return
        except Exception as exc:
            logging.warning("写 TX 异常：%s", exc)

    @staticmethod
    def _read_buffer(value):
        reader = DataReader.from_buffer(value)
        data = bytearray(reader.unconsumed_buffer_length)
        reader.read_bytes(data)
        return bytes(data)

    def _on_rx(self, sender, args):
        try:
            if not self.streaming:
                return
            data = self._read_buffer(args.characteristic_value)
            now = time.monotonic()
            if self._rx_count == 0:
                self._rx_started = now
            self._rx_count += 1
            self._rx_ended = now
            self.audio_buf.extend(data)
            while len(self.audio_buf) >= self.frame_size:
                frame = bytes(self.audio_buf[:self.frame_size])
                del self.audio_buf[:self.frame_size]
                if self.pending_sync:
                    if self.sync_wait == 0:
                        self.decoder.sync(*self.pending_sync)
                        self.pending_sync = None
                    else:
                        self.sync_wait -= 1
                processed = self.dsp.process(self.decoder.decode(frame))
                self.ring.push(processed)
                if self.utterance_cb:
                    with self.capture_lock:
                        if len(self.capture) < SAMPLE_RATE * 90:
                            # 用处理后（高通 + 增益）的样本做识别，语音更干净
                            self.capture.extend(processed)
                self._level(processed)
        except Exception as exc:
            logging.warning("音频通知处理失败：%s: %s", type(exc).__name__, exc)

    def _on_ctl(self, sender, args):
        try:
            data = self._read_buffer(args.characteristic_value)
            if not data:
                return
            code = data[0]
            if code == 0x0B:
                if len(data) >= 7:
                    size = (data[5] << 8) | data[6]
                    if 0 < size <= 512:
                        self.frame_size = size
                self.handshake_ready = True
                self._status(f"语音握手完成（帧长 {self.frame_size} 字节），按住语音键即可说话")
                if not self._reset_sent:
                    # 上次异常退出可能让遥控器停在“麦克风未关”，先发一次关麦复位
                    self._reset_sent = True
                    self._write(bytes([MIC_CLOSE_OPCODE, 0x00]))
            elif code == 0x08:
                self._on_mic_request()
            elif code == 0x0A:
                if len(data) >= 7:
                    predictor = struct.unpack(">h", data[4:6])[0]
                    self.pending_sync = (predictor, data[6])
                    self.sync_wait = 0 if not self.audio_buf else 1
            elif code == 0x04:
                self._on_audio_start(data)
            elif code == 0x00:
                self._on_audio_stop(data)
        except Exception as exc:
            logging.warning("控制通知处理失败：%s: %s", type(exc).__name__, exc)

    def _on_mic_request(self):
        """遥控器语音键被按下（它请求主机开麦）。"""
        now = time.monotonic()
        self._press_at = now
        if now < self._suppress_until:
            # 刚结束长对话时残留的按键请求，直接忽略
            return
        if self.hands_free:
            # 长对话中再按一次 = 收麦
            self._close_hands_free()
            self._status("长对话已结束，回到按住说话")
            self._suppress_until = time.monotonic() + SUPPRESS_SECONDS
            return
        if self.mic_cb is not None:
            # 先把光标送进输入框，再开麦：输入法浮层出现时光标已经就位
            # （放到后台线程，别拖慢蓝牙通知处理）
            threading.Thread(target=self._focus_then_open, daemon=True,
                             name="mic-focus").start()
        else:
            self._status("遥控器请求开麦")
            self._write(MIC_OPEN)

    def _focus_then_open(self):
        try:
            self.mic_cb()
        except Exception as exc:
            logging.debug("mic_cb 失败：%s", exc)
        self._status("遥控器请求开麦")
        self._write(MIC_OPEN)

    def _on_audio_start(self, data):
        now = time.monotonic()
        if now < self._suppress_until:
            return
        self.stream_id = data[3] if len(data) >= 4 else None
        self.streaming = True
        self.decoder.reset()
        self.dsp.reset()
        self.audio_buf.clear()
        self.pending_sync = None
        self.sync_wait = 0
        self._rx_count = 0
        self._rx_started = self._rx_ended = now
        if not self.hands_free:
            # 长对话时遥控器会反复重开麦，不能每次都把已经收到的音频清掉
            with self.capture_lock:
                self.capture = []
            self.speech_epoch += 1
        self._start_keepalive()
        self._hotkey(True)
        if self.hands_free:
            self._reopen_deadline = now + REOPEN_TIMEOUT
            self._reopen_attempts = 0
            self._status("长对话继续：麦克风一直开着（sid=%s，报文 %s）"
                         % (self.stream_id, data.hex(" ")))
            # 立刻续一次，别等保活线程的下一个周期
            self._extend_session()
        else:
            self._status(f"开始语音流（stream ID {self.stream_id}）")

    def _extend_session(self):
        self._write(bytes([MIC_EXTEND_OPCODE,
                           self.stream_id if self.stream_id is not None else 0]))

    def _on_audio_stop(self, data=b""):
        if not self.streaming:
            return
        now = time.monotonic()
        if self.hands_free:
            # 长对话里遥控器自己关麦（超时等）：偷偷重开，别让会话断掉
            self.streaming = False
            self._reopen_deadline = now + 2.0
            self._reopen_retry_at = now + 1.2
            if self._reopen_attempts < MAX_REOPEN_ATTEMPTS:
                self._reopen_attempts += 1
                self._write(MIC_OPEN)
                self._status("长对话中遥控器关麦了（报文 %s），正在自动重开…"
                             % data.hex(" "), logging.WARNING)
            else:
                self._status("长对话重开麦失败，已结束", logging.WARNING)
                self._close_hands_free()
                self._suppress_until = now + SUPPRESS_SECONDS
            return
        held = (now - self._press_at) if self._press_at else 0.0
        if self.long_talk and self._press_at and held < HOLD_SECONDS:
            # 轻点：不算说话。连点第二次就进入长对话。
            self._stop_stream(quiet=True)
            if self._tap_at and now - self._tap_at <= self.tap_window:
                self._tap_at = 0.0
                self._enter_hands_free()
            else:
                self._tap_at = now
            return
        self._tap_at = 0.0
        self._stop_stream()

    # ---------- 给上层（按键动作）用的公开入口 ----------

    def start_hands_free(self):
        """外部请求进入免手持长对话。遥控器没握手时返回 False。"""
        if self.hands_free:
            return True
        if not self.handshake_ready:
            return False
        self._enter_hands_free()
        return True

    def stop_hands_free(self):
        if not self.hands_free:
            return False
        self._close_hands_free()
        return True

    def toggle_hands_free(self):
        """在「免手持说话」和「按住说话」之间切换，返回切换后的状态。"""
        if self.hands_free:
            self.stop_hands_free()
            return False
        return self.start_hands_free()

    def _enter_hands_free(self):
        now = time.monotonic()
        self.hands_free = True
        self._hands_free_started = now
        self._reopen_deadline = now + REOPEN_TIMEOUT
        self._reopen_retry_at = now + 1.0
        self._reopen_attempts = 0
        self.audio_buf.clear()
        self.pending_sync = None
        self.decoder.reset()
        self.dsp.reset()
        with self.capture_lock:
            self.capture = []
        self.speech_epoch += 1
        self._hotkey(True)          # 一直按住输入法热键
        self._write(MIC_OPEN)       # 请求遥控器持续推流
        self._status("长对话已开启（免手持）：直接说话，输入法会连续识别；再按一次语音键结束")
        self._ensure_monitor()

    def _close_hands_free(self):
        if not self.hands_free:
            return
        self.hands_free = False
        self.streaming = False
        self._stream_stop.set()
        stream_id = self.stream_id
        self._write(bytes([MIC_CLOSE_OPCODE, stream_id if stream_id is not None else 0]))
        self.stream_id = None
        self.audio_buf.clear()
        self.pending_sync = None
        self._hotkey(False)
        self._monitor_stop.set()
        if self.utterance_cb:
            samples = self._take_capture()
            if samples:
                threading.Thread(target=self._deliver_utterance,
                                 args=(samples,), daemon=True).start()

    def suspend_hotkey(self, settle=0.12):
        """长对话期间要按别的键：先松开热键让输入法把文字上屏。"""
        if not self.hands_free or not self.voice_hotkey:
            return False
        self._hotkey(False)
        time.sleep(settle)
        return True

    def resume_hotkey(self, gap=0.06):
        if not self.hands_free or not self.voice_hotkey:
            return
        time.sleep(gap)
        self._hotkey(True)

    def _ensure_monitor(self):
        self._monitor_stop.clear()
        if self._monitor_thread and self._monitor_thread.is_alive():
            return
        self._monitor_thread = threading.Thread(target=self._monitor_loop, daemon=True,
                                                name="hands-free-monitor")
        self._monitor_thread.start()

    def _monitor_loop(self):
        while not self._monitor_stop.wait(0.2):
            if not self.hands_free:
                return
            now = time.monotonic()
            if not self.streaming:
                if now > self._reopen_deadline:
                    self._status("长对话没能重新开麦，已自动退出", logging.WARNING)
                    self._close_hands_free()
                    self._suppress_until = now + SUPPRESS_SECONDS
                    return
                if now >= self._reopen_retry_at and self._reopen_attempts < MAX_REOPEN_ATTEMPTS:
                    self._reopen_attempts += 1
                    self._reopen_retry_at = now + 1.2
                    self._reopen_deadline = now + 1.8
                    self._write(MIC_OPEN)
                    self._status("重试开麦（第 %d 次）" % self._reopen_attempts,
                                 logging.WARNING)
                continue
            if now - self._hands_free_started > MAX_HANDS_FREE:
                self._status("长对话已到 5 分钟上限，自动结束", logging.WARNING)
                self._close_hands_free()
                self._suppress_until = now + SUPPRESS_SECONDS
                return

    def _status(self, message, level=logging.INFO):
        logging.log(level, message)
        if self.status_cb:
            try:
                self.status_cb(message)
            except Exception:
                pass

    def _level(self, samples):
        if not self.level_cb or not samples:
            return
        now = time.monotonic()
        if now - getattr(self, "_last_level_at", 0) < 0.08:
            return
        self._last_level_at = now
        peak = max(abs(s) for s in samples)
        try:
            self.level_cb(min(1.0, peak))
        except Exception:
            pass

    def set_hotkey(self, spec):
        """运行时换语音热键（识别方式切换时用），不重启桥接。

        先把可能还按着的键松开，否则清空列表后再 keyup 会被跳过，
        那几个键就永远卡在按下状态。
        """
        if self._hotkey_down and self.voice_hotkey:
            try:
                import actions

                actions.keys_up(self.voice_hotkey)
            except Exception as exc:  # noqa: BLE001
                logging.warning("松开语音热键失败：%s", exc)
        self._hotkey_down = False
        self.voice_hotkey = ([k.strip().lower() for k in spec.split(",") if k.strip()]
                             if spec else [])

    def _hotkey(self, down):
        if down == self._hotkey_down:
            return
        self._hotkey_down = down
        if not self.voice_hotkey:
            return
        try:
            import actions
            if down:
                actions.keys_down(self.voice_hotkey)
            else:
                actions.keys_up(self.voice_hotkey)
        except Exception as exc:
            logging.warning("语音热键发送失败：%s", exc)

    def _stop_stream(self, quiet=False):
        if not self.streaming:
            return
        self.streaming = False
        self._hotkey(False)
        self._stream_stop.set()
        elapsed = max(0.001, self._rx_ended - self._rx_started)
        if not quiet:
            self._status("语音结束：%d 包 / %.2f 秒（%.1f 包/秒）" % (
                self._rx_count, elapsed, self._rx_count / elapsed))
        self.stream_id = None
        if self.utterance_cb:
            samples = self._take_capture()
            if samples:
                threading.Thread(target=self._deliver_utterance,
                                 args=(samples,), daemon=True).start()

    def _deliver_utterance(self, samples):
        try:
            self.utterance_cb(samples, SAMPLE_RATE)
        except Exception as exc:
            logging.warning("语音回调失败：%s: %s", type(exc).__name__, exc)

    def snapshot(self):
        """给实时识别用：已收到的音频副本、是否还在推流、这是第几段话。"""
        with self.capture_lock:
            return list(self.capture), self.streaming, self.speech_epoch

    def _take_capture(self):
        with self.capture_lock:
            samples = self.capture
            self.capture = []
        return samples

    def _start_keepalive(self):
        """常驻保活线程：只在流开着的时候发 MIC_EXTEND。

        以前是每条流起一个线程、停流时退出，但「停流→马上重新开麦」时旧线程
        还没退干净，is_alive() 仍为真，结果新会话没有保活，遥控器 5~10 秒就关麦。
        """
        if self._keepalive_thread and self._keepalive_thread.is_alive():
            return
        self._keepalive_thread = threading.Thread(target=self._keepalive_loop,
                                                   daemon=True, name="atvv-keepalive")
        self._keepalive_thread.start()

    def _keepalive_loop(self):
        # 遥控器大约 10 秒收不到 MIC_EXTEND 就会自己关麦，2.5 秒发一次留足余量
        while not self._stop.is_set():
            time.sleep(2.5)
            if self._stop.is_set():
                break
            if not self.streaming:
                continue
            self._extend_session()

    def _connect_gatt(self):
        """在独立线程里完成 WinRT GATT 订阅，避免 COM 单元冲突。"""
        address = self.address
        if not address:
            from winrt.windows.devices.enumeration import DeviceInformation
            selector = BluetoothLEDevice.get_device_selector()
            infos = DeviceInformation.find_all_async(selector).get()
            for info in infos:
                # 遥控器在蓝牙广播里的设备名，改了就匹配不到，必须与固件一致
                if info.name and "Chromecast Remote" in info.name:
                    address = ":".join(
                        f"{BluetoothLEDevice.from_id_async(info.id).get().bluetooth_address:012X}"[i:i + 2]
                        for i in range(0, 12, 2)
                    )
                    break
        if not address:
            raise RuntimeError("没有找到遥控器，请确认已与电脑配对")

        addr_text = address.replace(":", "").upper()
        self.native_device = BluetoothLEDevice.from_bluetooth_address_async(
            int(addr_text, 16)
        ).get()
        if not self.native_device:
            raise RuntimeError(f"按地址 {address} 找不到遥控器")

        result = self.native_device.get_gatt_services_async().get()
        service = next(
            (s for s in result.services
             if str(s.uuid).lower().startswith(ATVV_SERVICE_PREFIX)), None
        )
        if not service:
            raise RuntimeError("遥控器没有 ATVV 语音服务，可能不支持语音")

        # 必须持有 GATT 特征对象引用，否则订阅会在对象回收时失效
        self.chars = service.get_characteristics_async().get().characteristics
        for ch in self.chars:
            uuid = str(ch.uuid).lower()
            if uuid.startswith(CHAR_TX_PREFIX):
                self.tx = ch
            elif uuid.startswith(CHAR_RX_PREFIX):
                self.rx_char = ch
                self.notify_tokens.append(ch.add_value_changed(self._on_rx))
                ch.write_client_characteristic_configuration_descriptor_async(
                    GattClientCharacteristicConfigurationDescriptorValue.NOTIFY
                ).get()
            elif uuid.startswith(CHAR_CTL_PREFIX):
                self.ctl_char = ch
                self.notify_tokens.append(ch.add_value_changed(self._on_ctl))
                ch.write_client_characteristic_configuration_descriptor_async(
                    GattClientCharacteristicConfigurationDescriptorValue.NOTIFY
                ).get()
        if self.tx is None:
            raise RuntimeError("ATVV 服务缺少 TX 特征")

        time.sleep(0.2)
        self._write(CAPS_REQUEST)
        self._status("已发送语音能力请求，等待遥控器应答…")

    def run(self):
        index, name = self.find_output_device()
        self._status(f"音频输出设备：{index} - {name}")
        self.audio_stream = sd.OutputStream(
            samplerate=SAMPLE_RATE, channels=1, dtype="float32", device=index,
            callback=self.audio_callback, blocksize=960,
        )
        self.audio_stream.start()

        self._gatt_thread = threading.Thread(target=self._connect_gatt, daemon=True)
        self._gatt_thread.start()
        while self._gatt_thread.is_alive():
            time.sleep(0.2)
        self._status("语音桥接已就绪，按住遥控器语音键说话即可")

        # 连接状态会短暂抖动，只有连续多次异常、且长时间收不到音频才重连
        misses = 0
        last_handshake = time.monotonic()
        handshake_rounds = 0
        if not self.handshake_ready:
            self._request_handshake()
        while not self._stop.is_set():
            time.sleep(1.0)
            if self._stop.is_set():
                break
            if not self.handshake_ready and time.monotonic() - last_handshake > 15:
                last_handshake = time.monotonic()
                handshake_rounds += 1
                if handshake_rounds >= 3:
                    # 连几轮都不应答，多半是 ATT 层卡住了，重建连接比干等有效
                    handshake_rounds = 0
                    self._status("多次没有应答语音握手，重建蓝牙连接…", logging.WARNING)
                    if self._reconnect():
                        self._request_handshake()
                else:
                    self._request_handshake()
            alive = True
            try:
                alive = self.native_device is None or self.native_device.connection_status == 1
            except Exception:
                alive = False
            recent_audio = (time.monotonic() - self._rx_ended) < 8
            misses = 0 if (alive or recent_audio) else misses + 1
            if misses < 5:
                continue
            misses = 0
            self._status("遥控器连接中断，正在重连…", logging.WARNING)
            if self._reconnect():
                self._request_handshake()
            else:
                self._status("重连失败，请检查遥控器是否开机", logging.WARNING)

    def _request_handshake(self, attempts=4):
        """反复发能力请求直到遥控器应答；GATT 刚建立时它经常第一次不理。"""
        for index in range(attempts):
            if self._stop.is_set() or self.handshake_ready:
                return self.handshake_ready
            self._write(CAPS_REQUEST)
            for _ in range(25):
                if self.handshake_ready:
                    return True
                if self._stop.is_set():
                    return False
                time.sleep(0.1)
            if index < attempts - 1:
                self._status("遥控器还没应答语音握手，重试第 %d 次…" % (index + 1),
                             logging.WARNING)
        self._status("遥控器始终没应答语音握手：请按一下遥控器任意键唤醒它", logging.WARNING)
        return False

    def _reconnect(self):
        try:
            if self.native_device:
                try:
                    self.native_device.close()
                except Exception:
                    pass
            self.native_device = None
            self.chars = None
            self.tx = None
            self.rx_char = None
            self.ctl_char = None
            self.notify_tokens = []
            self.streaming = False
            self.handshake_ready = False
            self._reset_sent = False
            thread = threading.Thread(target=self._connect_gatt, daemon=True)
            thread.start()
            while thread.is_alive():
                time.sleep(0.2)
            self._status("已重新连接遥控器")
            return True
        except Exception as exc:
            logging.warning("重连失败：%s", exc)
            return False

    def close(self):
        self._stop.set()
        self._stream_stop.set()
        self._monitor_stop.set()
        try:
            if self.hands_free:
                self.hands_free = False
                stream_id = self.stream_id
                self._write(bytes([MIC_CLOSE_OPCODE, stream_id if stream_id is not None else 0]))
        except Exception:
            pass
        self.hands_free = False
        self.streaming = False
        self._hotkey(False)
        if self.audio_stream:
            self.audio_stream.stop()
            self.audio_stream.close()
            self.audio_stream = None
        if self.native_device:
            try:
                self.native_device.close()
            except Exception:
                pass


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--address", help="遥控器 BLE 地址，默认自动查找")
    parser.add_argument("--device", help="虚拟声卡输入名，默认 CABLE Input")
    parser.add_argument("--gain", type=float, default=4.0, help="语音增益，默认 4")
    parser.add_argument("--voice-hotkey", help="语音键按下时模拟的组合键，如 ctrl,shift,space；默认不发送")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)s %(levelname)s %(message)s")
    bridge = RemoteVoiceBridge(args.address, args.device, args.gain, args.voice_hotkey)

    def on_signal(signum, frame):
        logging.info("收到退出信号，正在清理…")
        bridge.close()

    signal.signal(signal.SIGINT, on_signal)
    try:
        bridge.run()
    except KeyboardInterrupt:
        pass
    except Exception as exc:
        logging.error("运行失败：%s", exc)
        return 1
    finally:
        bridge.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
