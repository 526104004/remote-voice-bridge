#!/usr/bin/env python3
"""遥控语音桥

一个本地网页小应用：
  · 语音键 —— 从 ATVV 语音服务取音频，解码后写入 VB-CABLE 虚拟声卡
  · 普通键 —— 通过 BthPort ETW 读取 HID 报告，按用户配置映射成电脑动作

按键映射可在界面里逐键设置（快捷键 / 音量 / 鼠标 / 启动程序 / 打开网址 / 输入文字）。
读取普通键需要管理员权限，详见 README。
"""

import json
import logging
import os
import queue
import threading
import time
import webbrowser
from collections import deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse

import sounddevice as sd

import actions
import button_map
import stt
from etw_buttons import BUTTON_LABELS, EtwButtonReceiver, is_admin
from key_repeat import DoubleTapGate, HoldRepeater
from remote_voice_bridge import RemoteVoiceBridge

BASE = Path(__file__).resolve().parent
UI_PATH = BASE / "ui.html"
CONFIG_PATH = BASE / "lite_config.json"

DEFAULT_CONFIG = {
    # 留空则在启动时自动扫描已配对的遥控器
    "address": "",
    "output_device": "CABLE Input",
    "gain": 4.0,
    # 微信输入法语音浮层的热键，按下语音键时由程序合成这组键
    "voice_hotkey": "ctrl,win",
    # hotkey：音频进虚拟麦，由输入法识别上屏（默认，不用下模型）
    # local ：音频留在本机，用 sherpa-onnx 本地模型识别后自己打字
    "voice_output": "hotkey",
    # 连点两次语音键进入免手持长对话，再按一次结束
    "long_talk": True,
    "long_talk_window": 0.9,
    # 语音键按下时自动把光标放进当前程序的输入框（省掉鼠标点一下）
    "auto_focus_input": True,
    # 按键防抖与长按连发：按住多久开始走长按动作；按键连发间隔（秒）
    "repeat_delay": 0.32,
    "repeat_interval": 0.055,
    # 长按方向键时做什么：
    #   scroll = 短按发真实方向键，按住转成鼠标滚轮平滑滚动（默认）
    #   key    = 长短都发真实方向键（按住连续翻页/移动焦点）
    #   wheel  = 短按也走滚轮（纯阅读长页面，但不会翻页、不移动焦点）
    "arrow_mode": "scroll",
    # 滚轮模式下每格滚多少（120 = 鼠标滚一格）
    "scroll_step": 100,
    # 滚轮连发间隔（秒），越小越顺越快
    "scroll_interval": 0.10,
    # 触发方式为「连按两下」的键，两次按下的最大间隔（秒）
    "double_tap_window": 0.6,
    # 诊断：把每条原始 HID 报告写进日志（排查固件重发节奏时打开）
    "report_log": False,
    "auto_start": True,
    # 本地识别的精细模型：off / funasr-nano / qwen3-asr，第二遍重识别
    "stt_refine": "off",
    # True = 等精细结果再上屏（慢一点、更准）；False = 基础结果先上屏
    "stt_refine_wait": False,
    "stt_language": "zh",
    "stt_auto_type": True,
    "stt_copy": True,
    "stt_debug_wav": False,
    # 边听边出字：说话过程中每闭合一句就先上屏，不必等松手/结束
    "stt_stream": True,
}


class AppState:
    def __init__(self):
        self.config = self._load_config()
        self.button_map = button_map.load_map()
        self.logs = deque(maxlen=250)
        self.level = 0.0
        self.voice = None
        self.voice_thread = None
        self.etw = None
        self.voice_error = False
        self.detect_mode = False
        self.last_button = None
        self.last_button_at = 0.0
        self.last_action = ""
        self.stt = None
        self.store = stt.ModelStore(on_status=self._stt_status)
        self._stt_warn_at = 0.0
        self._lock = threading.Lock()
        self._pending_lock = threading.Lock()
        self._pending_repeat = set()
        self._report_prev = {}
        self._none_log_at = {}
        self._detect_log_at = {}
        self._hotkey_paused_until = 0.0
        self._focus_lock = threading.Lock()
        self._focus_at = 0.0
        self._focus_warn_at = 0.0
        self._action_queue = queue.Queue()
        self._action_thread = threading.Thread(target=self._action_worker, daemon=True,
                                               name="action-worker")
        self._action_thread.start()
        # 识别放到独立线程：第一次加载模型要一两秒，别卡住蓝牙回调
        self._stt_queue = queue.Queue()
        self._stt_thread = threading.Thread(target=self._stt_worker, daemon=True,
                                            name="stt-worker")
        self._stt_thread.start()
        # 边听边出字：定时看语音流里又收到了什么，句子一闭合就先上屏
        self._stream_lock = threading.Lock()
        self._stream_stop = threading.Event()
        self._stream_epoch = -1
        self._stream_consumed = 0
        self._stream_text = ""
        self._stream_seg = ""
        self._stream_prev = ""
        self._stream_thread = threading.Thread(target=self._stream_worker, daemon=True,
                                               name="stt-stream-worker")
        self._stream_thread.start()
        # 防抖 + 长按连发：遥控器按住会重发报告，这里统一成确定节奏
        self.repeater = HoldRepeater(
            self._dispatch_action,
            on_stats=self._on_hold_stats,
            repeat_delay=float(self.config.get("repeat_delay") or 0.32),
            repeat_interval=float(self.config.get("repeat_interval") or 0.055),
            scroll_interval=float(self.config.get("scroll_interval") or 0.10),
        )
        # 防误触：触发方式设成「连按两下」的键，第一下只记账，第二下才执行
        self.double_tap = DoubleTapGate(
            float(self.config.get("double_tap_window") or 0.6))
        self.add_log("遥控语音桥已启动")
        if not is_admin():
            self.add_log("当前不是管理员权限：按键映射不可用，请用 run_lite.bat 启动", "warning")

    def _load_config(self):
        if CONFIG_PATH.exists():
            try:
                data = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
                # 老配置里的键：本地识别改成 sherpa 之后不再有模型尺寸和总开关
                for legacy in ("stt_model", "stt_enabled"):
                    data.pop(legacy, None)
                return {**DEFAULT_CONFIG, **data}
            except Exception as exc:
                logging.warning("配置读取失败：%s", exc)
        return dict(DEFAULT_CONFIG)

    def save_config(self):
        CONFIG_PATH.write_text(json.dumps(self.config, ensure_ascii=False, indent=2),
                               encoding="utf-8")

    def add_log(self, text, level="info"):
        with self._lock:
            self.logs.append({"time": time.time(), "text": text, "level": level})

    # ---------- 语音 ----------

    def _voice_status(self, message):
        self.add_log(message)

    def _voice_level(self, value):
        self.level = value

    # ---------- 语音转文字 ----------

    def _stt_status(self, message, level="info"):
        self.add_log(message, "warning" if level in ("warn", "warning") else "info")

    def _ensure_stt(self, prewarm=True):
        """按当前配置准备识别引擎；语言或精细模型换了就重建。"""
        language = self.config.get("stt_language") or "zh"
        refine = self.config.get("stt_refine") or "off"
        if refine not in stt.REFINE_CHOICES:
            refine = "off"
        if self.stt and self.stt.language == language and self.stt.refine == refine:
            self.stt.refine_wait = bool(self.config.get("stt_refine_wait"))
            return self.stt
        self.stt = stt.SpeechToText(
            self.store,
            language=language,
            refine=refine,
            refine_wait=bool(self.config.get("stt_refine_wait")),
            on_status=self._stt_status,
            on_refine=self._on_refined,
            debug_wav=bool(self.config.get("stt_debug_wav")))
        if prewarm and self.config.get("voice_output", "hotkey") == "local":
            self.stt.warm_up()
        return self.stt

    def _models_missing(self):
        return [b["title"] for b in stt.BUNDLES
                if b["required"] and not self.store.have(b["id"])]

    def _warn_models_missing(self):
        """缺模型只在日志里提醒一次，别每按一下语音键就刷一条。"""
        now = time.time()
        if now - self._stt_warn_at < 30:
            return
        self._stt_warn_at = now
        missing = self._models_missing()
        if missing:
            self.add_log("本地识别还缺：%s。在「语音识别」里点下载（基础模型约 230 MB）"
                         % "、".join(missing), "warning")

    def _on_refined(self, text, first):
        """精细模型改写了结果：剪贴板跟着更新，屏幕上已经打出去的字不动。"""
        if self.config.get("stt_copy", True):
            actions.copy_text(text)
        self.add_log("精细识别结果已更新到剪贴板（基础结果：%s）" % first)

    def apply_voice_mode(self, announce=True):
        """切换识别方式（本地模型 / 输入法）：只改热键，不重启桥接。"""
        local = self.config.get("voice_output", "hotkey") == "local"
        if self.voice:
            self.voice.set_hotkey(None if local else (self.config.get("voice_hotkey") or None))
        if not announce:
            return
        if local:
            self.add_log("识别方式：本地模型（录音不出本机，识别完自己打字）")
            missing = self._models_missing()
            if missing:
                self._warn_models_missing()
                self.store.download("vad")
                self.store.download("sensevoice")
                self.add_log("开始下载基础模型（约 230 MB）")
            else:
                self._ensure_stt()
        else:
            self.add_log("识别方式：微信输入法（音频走虚拟麦，由输入法识别上屏）")

    def _on_utterance(self, samples, sample_rate):
        if self.config.get("voice_output", "hotkey") == "hotkey":
            self.add_log("语音已送入虚拟麦克风（%.1f 秒），等输入法上屏"
                         % (len(samples) / float(sample_rate)))
            return
        if self._stream_on():
            # 边听边出字模式下，句子在说话过程中就上屏了，这里只收尾
            self._stream_finish(samples, sample_rate)
            return
        self._stt_queue.put((samples, sample_rate))

    # ---------- 边听边出字 ----------

    def _stream_on(self):
        return (self.config.get("voice_output") == "local"
                and bool(self.config.get("stt_stream", True)))

    def _stream_worker(self):
        while not self._stream_stop.wait(0.35):
            try:
                self._stream_tick()
            except Exception as exc:  # noqa: BLE001 - 实时识别出错不能拖死服务
                self.add_log("实时识别出错：%s" % exc, "warning")

    def _stream_tick(self):
        """说话过程中：攒一点音频就整段复认一次，只把新增的字打出去。"""
        voice = self.voice
        if voice is None or not self._stream_on():
            return
        try:
            samples, streaming, epoch = voice.snapshot()
        except AttributeError:
            return
        if not streaming:
            return
        with self._stream_lock:
            engine = self._ensure_stt()
            if epoch != self._stream_epoch:
                engine.stream_reset()
                self._stream_epoch = epoch
                self._stream_consumed = 0
                self._stream_seg = ""
                self._stream_prev = ""
                self._stream_text = ""
            if len(samples) <= self._stream_consumed:
                return
            engine.stream_append(samples[self._stream_consumed:])
            self._stream_consumed = len(samples)
            if engine.stream_seconds() < 1.4:
                # 太短的音频模型只会瞎猜（开头一点噪声就能让它吐一句废话）
                return
            text = engine.stream_hypothesis()
            self._stream_apply(text)
            if engine.stream_seconds() > 8.0:
                # 这一截已经上屏，清空缓冲重新攒，免得越长越慢
                engine.stream_commit()
                self._stream_seg = ""
                self._stream_prev = ""

    @staticmethod
    def _common_prefix(left, right):
        limit = min(len(left), len(right))
        index = 0
        while index < limit and left[index] == right[index]:
            index += 1
        return index

    def _stream_apply(self, text):
        """只把「两次复认同意的部分」打出去。

        短音频上模型会先吐一版再改口（噪声开头尤其明显），直接上屏会闪。
        取前后两次结果的最长公共前缀，认下来的才打，过程中不再回头删字。
        """
        previous = self._stream_prev
        self._stream_prev = text
        if not previous or not text:
            return
        if not text.startswith(self._stream_seg):
            # 已上屏的字和新结果对不上了（开头噪声很容易这样），
            # 说话过程中不做回删，免得边打边删晃眼睛，等收尾一次性纠正。
            return
        stable = self._common_prefix(previous, text)
        if stable <= len(self._stream_seg):
            return
        delta = text[len(self._stream_seg):stable]
        if not delta:
            return
        self._stream_seg = text[:stable]
        self._stream_text += delta
        if self.config.get("stt_auto_type", True) and not actions.type_text(delta):
            self.add_log("输入文字失败，文本已复制到剪贴板：%s" % delta, "warning")
        if self.config.get("stt_copy", True):
            actions.copy_text(self._stream_text)
        self.add_log("边听边出字：%s" % delta)

    def _stream_finish(self, samples, sample_rate):
        """语音结束：整段再认一版，把尾巴补上，多认错的字回删掉。"""
        with self._stream_lock:
            engine = self._ensure_stt()
            if self._stream_epoch < 0:
                # 太短的一段话，实时循环还没轮到它
                engine.stream_reset()
                self._stream_consumed = 0
            elif len(samples) > self._stream_consumed:
                engine.stream_append(samples[self._stream_consumed:])
            seconds = engine.stream_seconds()
            final = engine.stream_hypothesis() if seconds >= 0.3 else ""
            if final:
                keep = self._common_prefix(self._stream_seg, final)
                drop = len(self._stream_seg) - keep
                if drop:
                    actions.backspace(drop)
                    if drop <= len(self._stream_text):
                        self._stream_text = self._stream_text[:-drop]
                delta = final[keep:]
                if delta and self.config.get("stt_auto_type", True):
                    actions.type_text(delta)
                self._stream_seg = final
                self._stream_text += delta
                if self.config.get("stt_copy", True):
                    actions.copy_text(self._stream_text)
            text = self._stream_text
            try:
                # 边听边出字不走 transcribe()，这里自己留一份录音，排查时才有东西可听
                import numpy as np

                if samples is not None and len(samples):
                    engine._save_wav(np.asarray(samples, dtype=np.float32))
            except Exception as exc:  # noqa: BLE001 - 存盘失败不影响上屏
                self.add_log("保存调试录音失败：%s" % exc, "warning")
            engine.stream_commit()
            self._stream_epoch = -1
            self._stream_consumed = 0
            self._stream_seg = ""
            self._stream_prev = ""
            self._stream_text = ""
        if text:
            self.add_log("识别完成（边听边出字）：%s" % text)
        elif len(samples) / float(sample_rate or 16000) > 0.5:
            self.add_log("这段录音没有识别出文字", "warning")

    def _stt_worker(self):
        while True:
            samples, sample_rate = self._stt_queue.get()
            try:
                self._recognize(samples, sample_rate)
            except Exception as exc:  # noqa: BLE001 - 识别出错不能拖死服务
                self.add_log("本地识别出错：%s" % exc, "error")

    def _recognize(self, samples, sample_rate):
        engine = self._ensure_stt()
        text = engine.transcribe(samples, sample_rate)
        if not text:
            if not engine.ready():
                self._warn_models_missing()
            return
        if self.config.get("stt_copy", True):
            actions.copy_text(text)
        if self.config.get("stt_auto_type", True):
            if actions.type_text(text):
                self.add_log("已把识别结果输入到当前光标位置")
            else:
                self.add_log("输入文字失败，文本已复制到剪贴板", "warning")

    SELF_TEST_SENTENCE = "你好，帮我打开记事本，然后说说今天的天气怎么样。"

    def _tts_samples(self, text):
        """用系统中文 TTS 合成一段 16 kHz 单声道音频，供自检使用。"""
        import tempfile
        import wave

        import pythoncom
        import win32com.client

        pythoncom.CoInitialize()
        try:
            voice = win32com.client.Dispatch("SAPI.SpVoice")
            voices = [v for v in voice.GetVoices()
                      if "Chinese" in v.GetDescription() or "中文" in v.GetDescription()]
            if not voices:
                raise RuntimeError("系统没有中文语音合成引擎")
            voice.Voice = voices[0]
            path = os.path.join(tempfile.gettempdir(), "remote_voice_stt_check.wav")
            stream = win32com.client.Dispatch("SAPI.SpFileStream")
            stream.Open(path, 3, False)
            voice.AudioOutputStream = stream
            voice.Speak(text)
            stream.Close()
        finally:
            pythoncom.CoUninitialize()

        with wave.open(path) as handle:
            rate = handle.getframerate()
            channels = handle.getnchannels()
            raw = handle.readframes(handle.getnframes())
        import numpy as np

        data = np.frombuffer(raw, dtype="<i2").astype("float32") / 32768.0
        if channels > 1:
            data = data.reshape(-1, channels).mean(axis=1)
        if rate != 16000:
            count = int(len(data) * 16000 / rate)
            data = np.interp(np.linspace(0, len(data) - 1, count),
                             np.arange(len(data)), data).astype("float32")
        return data

    def self_test_stt(self):
        """合成一句话跑完整识别链路，不输入到前台窗口。"""
        engine = self._ensure_stt()
        missing = self._models_missing()
        if missing:
            return {"ok": False, "error": "还缺模型：%s" % "、".join(missing)}
        if not engine.ready() and not engine._ensure_base():
            return {"ok": False, "error": engine.load_error or "模型还没准备好"}
        try:
            samples = self._tts_samples(self.SELF_TEST_SENTENCE)
        except Exception as exc:
            return {"ok": False, "error": f"语音合成失败：{exc}"}
        text = engine.transcribe(samples, wait_refine=True)
        if text:
            self.add_log(f"识别自检通过：{text}")
            if self.config.get("stt_copy", True):
                actions.copy_text(text)
        else:
            self.add_log("识别自检没有拿到文字，请检查模型或增益", "warning")
        return {"ok": bool(text), "text": text, "expected": self.SELF_TEST_SENTENCE}

    def set_stt(self, body):
        """语音识别的开关项：只改配置，不动语音桥接。"""
        rebuild = False
        if "language" in body and str(body["language"]):
            if str(body["language"]) != self.config.get("stt_language"):
                rebuild = True
            self.config["stt_language"] = str(body["language"])
        if "refine" in body:
            value = str(body["refine"] or "off")
            if value not in stt.REFINE_CHOICES:
                value = "off"
            if value != self.config.get("stt_refine"):
                rebuild = True
            self.config["stt_refine"] = value
        if "refine_wait" in body:
            self.config["stt_refine_wait"] = boolean(body["refine_wait"])
        if "auto_type" in body:
            self.config["stt_auto_type"] = boolean(body["auto_type"])
        if "copy" in body:
            self.config["stt_copy"] = boolean(body["copy"])
        if "stream" in body:
            self.config["stt_stream"] = boolean(body["stream"])
        self.save_config()

        if rebuild:
            self.stt = None
            self._ensure_stt()

        refine = self.config.get("stt_refine") or "off"
        if refine != "off":
            if not self.store.have(refine) and self.store.state(refine) == "missing":
                self.store.download(refine)
                self.add_log("开始下载精细识别模型（%s），下完后重新识别会自动用它"
                             % stt.BUNDLE_BY_ID[refine]["title"])
        if self.config.get("voice_output", "hotkey") == "local":
            missing = self._models_missing()
            if missing and self.store.state("sensevoice") != "downloading":
                self.store.download("vad")
                self.store.download("sensevoice")
                self.add_log("开始下载本地识别基础模型（约 230 MB），下完就能离线识别")
        self.add_log("语音识别设置已保存")

    def _voice_run(self):
        try:
            self.voice.run()
        except Exception as exc:
            self.voice_error = True
            self.add_log(f"语音桥接出错：{exc}", "error")
        finally:
            self.add_log("语音桥接已停止")

    # ---------- 聚焦输入框 ----------

    def _warm_focus(self):
        try:
            import focus_input
            focus_input.warmup()
        except Exception:
            pass

    def _focus_now(self, timeout=1.2):
        """把光标送进前台窗口的输入框，返回 (成功?, 说明)。

        放到子线程里跑并限时：万一某个程序卡住不响应 UIA 查询，
        也不能把按键线程或开麦流程一起拖死。
        """
        try:
            import focus_input
        except Exception as exc:
            return False, f"聚焦模块不可用：{exc}"
        box = {}

        def run():
            try:
                box["result"] = focus_input.focus_foreground()
            except Exception as exc:
                box["result"] = (False, f"聚焦出错：{exc}")

        worker = threading.Thread(target=run, daemon=True, name="focus-now")
        worker.start()
        worker.join(timeout)
        if "result" not in box:
            return False, "聚焦超时（这个程序没响应）"
        return box["result"]

    def _on_mic_pressed(self):
        """语音键按下：先把光标放进输入框，再说话，省得手动点一下。"""
        if not self.config.get("auto_focus_input", True):
            return
        with self._focus_lock:
            now = time.monotonic()
            if now - self._focus_at < 0.25:
                return
            self._focus_at = now
        # 开麦要紧，最多等 0.5 秒；找不到就先说话，别耽误录音
        ok, note = self._focus_now(timeout=0.5)
        if ok:
            self.last_action = "聚焦输入框：" + note
            return
        # 失败不刷屏：微信/企微这类自绘界面本来就看不到输入框，30 秒提示一次
        if now - self._focus_warn_at > 30:
            self._focus_warn_at = now
            self.add_log("没能自动定位输入框：" + note + "（该程序请手动点一下）",
                         "warning")

    def _toggle_hands_free_voice(self):
        """开/关免手持说话，返回 (成功?, 说明)。"""
        voice = self.voice
        if voice is None:
            return False, "语音桥接还没启动"
        try:
            if voice.hands_free:
                voice.stop_hands_free()
                return True, "已结束免手持说话"
            if not voice.start_hands_free():
                return False, "遥控器还没连上语音，暂时开不了麦"
            return True, "免手持说话中，再按一次结束"
        except Exception as exc:
            return False, f"语音切换失败：{exc}"

    # ---------- 按键 ----------

    def _on_button(self, button, down, handle, value):
        if button is None:
            # 遥控器发来「没有按键」的报告，等于所有键都松开了。
            # 没有这条也能工作，但有了它松手就能立刻停止连发。
            if self.config.get("report_log", False):
                self.add_log("报告 全部松开（没有按键）")
            self.repeater.release_all()
            return
        self.last_button = button
        self.last_button_at = time.time()
        label = BUTTON_LABELS.get(button, button)
        if self.config.get("report_log", False):
            # 诊断用：把每条原始报告都写出来，才能看清固件的重发节奏
            now = time.monotonic()
            last = self._report_prev.get(button)
            self._report_prev[button] = now
            gap = f"，距上次 {1000 * (now - last):.0f}ms" if last else ""
            self.add_log(f"报告 {label} {'按下' if down else '松开'}{gap}")
        if not down:
            self.repeater.release(button)
            return
        if self.detect_mode:
            # 测试模式把每条报告都写出来，连「按住时固件重发的节奏」也能看见
            now = time.monotonic()
            last = self._detect_log_at.get(button)
            self._detect_log_at[button] = now
            gap = f"，距上次 {now - last:.2f} 秒" if last else ""
            self.add_log(f"按键测试：{label}（handle 0x{handle:04X}{gap}，"
                         f"报告 {value.hex(' ')}）")
            return
        action = dict(self.button_map.get(button) or {"type": "none", "value": ""})
        if button_map.norm_trigger(action.get("trigger")) == "double":
            # 连按两下才触发：第一下只记账，凑成双击才派发。
            # 不进连发状态机——双击是一次性的，按住没有意义。
            if self.double_tap.press(button):
                self._dispatch_action(button, label, action)
            else:
                self.add_log(f"{label} 等第二下")
            return
        tap, hold = self._resolve_actions(action)
        # 按住是否连发由「长按动作」决定：方向键/滚轮连发，回车/返回只算一次
        self.repeater.press(button, label, tap, actions.is_repeatable(hold),
                            hold_action=hold)

    def _scroll_step(self):
        try:
            return max(20, int(float(self.config.get("scroll_step") or 100)))
        except (TypeError, ValueError):
            return 100

    def _resolve_actions(self, action):
        """方向键拆成「单击动作」和「长按动作」两套。

        短按（按下就松）给真实方向键：翻 PPT、移动列表选中都靠它。
        按住则改用鼠标滚轮：滚轮只滚页面、不动焦点，节奏我们自己控制，
        比方向键连发更顺，也不会被页面的 scroll-snap / 平滑滚动动画抢回去。

        左右键的长按仍然连发方向键——横向滚轮（HWHEEL）大部分程序不认，
        而左右长按通常是想连续翻页。
        """
        kind = (action.get("type") or "none").strip().lower()
        if kind not in ("keys", "hotkey"):
            return action, action
        value = str(action.get("value") or "").strip().lower().replace(" ", "")
        if value not in ("up", "down", "left", "right"):
            return action, action
        mode = str(self.config.get("arrow_mode") or "scroll").lower()
        scroll = {"type": "mouse",
                  "value": f"scroll_{value}:{self._scroll_step()}"}
        if mode == "wheel":
            # 纯滚轮：短按也滚，不翻页
            return scroll, scroll
        if mode == "key":
            # 全用方向键：短按单次、按住连发
            return action, action
        # 默认 scroll：短按方向键，按住上下转滚轮
        if value in ("up", "down"):
            return action, scroll
        return action, action

    def _on_hold_stats(self, button, label, seconds, reports, fired):
        """按住结束时留一行统计，用来判断固件会不会重发报告。"""
        self.add_log(f"{label} 按住 {seconds:.2f} 秒：连发 {fired} 次，"
                     f"收到 {reports} 次报告")

    def _dispatch_action(self, button, label, action, repeated=False):
        kind = (action.get("type") or "none").lower()
        if kind in ("none", ""):
            now = time.monotonic()
            if now - self._none_log_at.get(button, 0) > 1.0:
                self._none_log_at[button] = now
                self.add_log(f"{label} 未设置动作")
            return
        if repeated:
            # 连发比动作线程快时不要堆积，同一个键只保留一个待执行
            with self._pending_lock:
                if button in self._pending_repeat:
                    return
                self._pending_repeat.add(button)
        self._action_queue.put((button, label, dict(action), repeated))

    def _begin_hotkey_pause(self):
        """连发开始时松开一次输入法热键，别每 55ms 松/按一次把语音打断。"""
        if self._hotkey_paused_until or not self.voice:
            return
        try:
            if self.voice.suspend_hotkey():
                self._hotkey_paused_until = time.monotonic() + 0.35
        except Exception:
            pass

    def _extend_hotkey_pause(self):
        if self._hotkey_paused_until:
            self._hotkey_paused_until = time.monotonic() + 0.35

    def _finish_hotkey_pause(self):
        if not self._hotkey_paused_until:
            return
        if time.monotonic() < self._hotkey_paused_until:
            return
        self._hotkey_paused_until = 0.0
        voice = self.voice
        if voice:
            # 不在动作线程里 sleep，避免拖住后面的按键
            threading.Thread(target=voice.resume_hotkey, daemon=True).start()

    def _action_worker(self):
        while True:
            try:
                item = self._action_queue.get(timeout=0.05)
            except queue.Empty:
                self._finish_hotkey_pause()
                continue
            if item is None:
                return
            button, label, action, repeated = item
            try:
                if (action.get("type") or "none") in ("none", ""):
                    continue
                kind = (action.get("type") or "").lower()
                if kind in ("focus", "focus_voice"):
                    # 先把光标送进输入框，必要时顺手开麦，不走后面的按键通道
                    ok, note = self._focus_now()
                    if ok and kind == "focus_voice":
                        ok, note2 = self._toggle_hands_free_voice()
                        note = f"{note}；{note2}"
                    self.last_action = ("执行 " if ok else "执行失败 ") + note
                    self.add_log(self.last_action, "info" if ok else "warning")
                    continue
                if repeated:
                    # 连发：热键只松一次，节奏才不会被 120ms 的等待卡住
                    self._begin_hotkey_pause()
                    ok = actions.execute(action)
                    self._extend_hotkey_pause()
                else:
                    if self._hotkey_paused_until:
                        # 热键已经为连发松开，直接发键、顺便把恢复时间往后推
                        ok = actions.execute(action)
                        self._extend_hotkey_pause()
                    else:
                        # 长对话时热键是按住的，直接发键会变成 Ctrl+Win+键。
                        # 先松开热键让输入法提交文字，发完再按住。
                        paused = False
                        if kind in ("keys", "hotkey", "text") and self.voice:
                            try:
                                paused = self.voice.suspend_hotkey()
                            except Exception:
                                paused = False
                        ok = actions.execute(action)
                        if paused:
                            try:
                                self.voice.resume_hotkey()
                            except Exception:
                                pass
                self.last_action = button_map.describe(button, action)
                if not repeated:
                    self.add_log(("执行 " if ok else "执行失败 ") + self.last_action,
                                 "info" if ok else "warning")
            except Exception as exc:
                self.add_log(f"动作执行出错：{exc}", "error")
            finally:
                if repeated:
                    with self._pending_lock:
                        self._pending_repeat.discard(button)
                self._finish_hotkey_pause()

    def _start_buttons(self):
        if self.etw and self.etw.alive():
            self.etw.stop()
        self.etw = EtwButtonReceiver(self._on_button)
        if self.etw.start():
            self.add_log("按键通道已就绪（BthPort ETW）")
        else:
            self.add_log(f"按键通道启动失败：{self.etw.error}", "warning")

    def reload_buttons(self):
        self.button_map = button_map.load_map()
        self.add_log("按键映射已重新载入")

    def set_map(self, buttons):
        clean = {}
        for key in button_map.BUTTON_ORDER:
            action = buttons.get(key) or {}
            clean[key] = {
                "type": str(action.get("type") or "none"),
                "value": str(action.get("value") or ""),
                "trigger": button_map.norm_trigger(action.get("trigger")),
            }
        button_map.save_map(clean)
        self.button_map = button_map.load_map()

    def save_map_as_default(self):
        """把当前映射固化成出厂默认，换电脑拉代码即可复用。"""
        path = button_map.save_defaults(self.button_map)
        return path
        self.add_log("按键映射已保存")

    # ---------- 生命周期 ----------

    def start(self):
        if self.voice_thread and self.voice_thread.is_alive():
            self._start_buttons()
            return
        self.voice_error = False
        # 预热 UIA：第一次查 Chromium 的控件树要几百毫秒，提前做掉
        threading.Thread(target=self._warm_focus, daemon=True,
                         name="focus-warmup").start()
        if self.config.get("voice_output", "hotkey") == "local":
            engine = self._ensure_stt()
            if not engine.ready():
                self._warn_models_missing()
        self.voice = RemoteVoiceBridge(
            address=self.config["address"],
            device=self.config["output_device"],
            gain=float(self.config["gain"]),
            # 本地识别时不要再去敲输入法热键，否则浮层和自打字会撞在一起
            voice_hotkey=(self.config.get("voice_hotkey") or None
                          if self.config.get("voice_output", "hotkey") != "local" else None),
            status_cb=self._voice_status,
            level_cb=self._voice_level,
            utterance_cb=self._on_utterance,
            long_talk=bool(self.config.get("long_talk", True)),
            tap_window=float(self.config.get("long_talk_window") or 0.9),
            # 语音键按下时先把光标送进输入框，说完直接上屏
            mic_cb=self._on_mic_pressed,
        )
        self.voice_thread = threading.Thread(target=self._voice_run, daemon=True)
        self.voice_thread.start()
        self._start_buttons()
        self.add_log("已启动语音桥接与按键映射")

    def stop(self):
        if self.repeater:
            self.repeater.release_all()
        if self.voice:
            self.voice.close()
            self.voice = None
        if self.voice_thread and self.voice_thread.is_alive():
            self.voice_thread.join(timeout=3)
        if self.etw:
            self.etw.stop()
            self.etw = None
        self.level = 0.0
        self.add_log("已停止")

    def toggle_detect(self, enabled):
        self.detect_mode = bool(enabled)
        self.add_log("按键测试模式已开启（只记录不执行）" if self.detect_mode
                     else "按键测试模式已关闭")

    def _stt_payload(self):
        payload = {
            "engine": self.config.get("voice_output", "hotkey"),
            "auto_type": bool(self.config.get("stt_auto_type", True)),
            "copy": bool(self.config.get("stt_copy", True)),
            "stream": bool(self.config.get("stt_stream", True)),
            "voice_output": self.config.get("voice_output", "hotkey"),
            "hotkey": self.config.get("voice_hotkey") or "",
            "long_talk": bool(self.config.get("long_talk", True)),
            "long_talk_window": float(self.config.get("long_talk_window") or 0.9),
            "auto_focus_input": bool(self.config.get("auto_focus_input", True)),
            "language": self.config.get("stt_language") or "zh",
            "refine": self.config.get("stt_refine") or "off",
            "refine_wait": bool(self.config.get("stt_refine_wait")),
            "ready": False,
            "loading": False,
            "error": None,
            "last_text": "",
            "last_first": "",
            "last_cost": 0,
            "last_refine_cost": 0,
        }
        if self.stt:
            payload.update(self.stt.status())
            payload["engine"] = self.config.get("voice_output", "hotkey")
            payload["voice_output"] = payload["engine"]
        payload["models"] = self.store.status()
        return payload

    def status(self):
        devices = []
        try:
            for info in sd.query_devices():
                if info["max_output_channels"] > 0 and info["name"] not in devices:
                    devices.append(info["name"])
        except Exception:
            pass
        connected = False
        if self.voice and self.voice.native_device:
            try:
                connected = self.voice.native_device.connection_status == 1
            except Exception:
                connected = False
        with self._lock:
            logs = list(self.logs)
        etw_running = bool(self.etw and self.etw.alive())
        return {
            "device_connected": connected,
            "voice_running": bool(self.voice_thread and self.voice_thread.is_alive()),
            "voice_error": self.voice_error,
            "buttons_running": etw_running,
            "button_lag_ms": (self.etw.last_lag_ms
                              if self.etw and etw_running else None),
            "hands_free": bool(self.voice and self.voice.hands_free),
            "buttons_error": (self.etw.error if self.etw and not etw_running else None),
            "admin": is_admin(),
            "detect_mode": self.detect_mode,
            "level": round(self.level, 3),
            "last_button": self.last_button,
            "last_button_at": self.last_button_at,
            "last_action": self.last_action,
            "stt": self._stt_payload(),
            "logs": logs,
            "devices": devices,
            "config": self.config,
        }


STATE = AppState()


def boolean(value):
    if isinstance(value, bool):
        return value
    return str(value).lower() in ("1", "true", "yes", "on")


class Handler(BaseHTTPRequestHandler):
    server_version = "RemoteVoiceBridge/1.0"

    def log_message(self, fmt, *args):
        pass

    def _send(self, code, body, content_type="application/json; charset=utf-8"):
        if isinstance(body, (dict, list)):
            body = json.dumps(body, ensure_ascii=False).encode("utf-8")
        elif isinstance(body, str):
            body = body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        path = urlparse(self.path).path
        if path in ("/", "/index.html"):
            try:
                self._send(200, UI_PATH.read_text(encoding="utf-8"),
                           "text/html; charset=utf-8")
            except Exception as exc:
                self._send(500, f"UI 读取失败：{exc}", "text/plain; charset=utf-8")
        elif path == "/api/status":
            self._send(200, STATE.status())
        elif path == "/api/map":
            self._send(200, {
                "buttons": STATE.button_map,
                "order": button_map.BUTTON_ORDER,
                "labels": button_map.BUTTON_LABELS,
                "action_types": actions.ACTION_TYPES,
                "trigger_labels": button_map.TRIGGER_LABELS,
            })
        elif path == "/api/focus-test":
            ok, note = STATE._focus_now()
            self._send(200, {"ok": ok, "note": note})
        elif path == "/api/stt-models":
            self._send(200, {"models": STATE.store.status(),
                             "stt": STATE._stt_payload()})
        elif path == "/favicon.ico":
            self._send(204, b"", "image/x-icon")
        else:
            self._send(404, {"error": "not found"})

    def do_POST(self):
        path = urlparse(self.path).path
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length) if length else b"{}"
        try:
            body = json.loads(raw.decode("utf-8") or "{}")
        except Exception:
            body = {}

        if path == "/api/start":
            STATE.start()
        elif path == "/api/stop":
            STATE.stop()
        elif path == "/api/config":
            need_restart = False
            mode_changed = False
            hotkey_changed = False
            if "voice_output" in body:
                mode = str(body["voice_output"])
                mode = mode if mode in ("local", "hotkey") else "hotkey"
                if mode != STATE.config.get("voice_output"):
                    mode_changed = True
                STATE.config["voice_output"] = mode
            if "output_device" in body:
                device = str(body["output_device"] or "").strip()
                if device and device != STATE.config.get("output_device"):
                    need_restart = True
                if device:
                    STATE.config["output_device"] = device
            if "voice_hotkey" in body:
                key = str(body["voice_hotkey"] or "").strip()
                if key != (STATE.config.get("voice_hotkey") or ""):
                    STATE.config["voice_hotkey"] = key
                    hotkey_changed = True
            if "gain" in body:
                try:
                    gain = max(1.0, min(12.0, float(body["gain"])))
                    if abs(gain - float(STATE.config.get("gain") or 4)) > 0.01:
                        need_restart = True
                    STATE.config["gain"] = gain
                except (TypeError, ValueError):
                    pass
            if "long_talk" in body:
                STATE.config["long_talk"] = boolean(body["long_talk"])
            if "auto_focus_input" in body:
                STATE.config["auto_focus_input"] = boolean(body["auto_focus_input"])
            if "long_talk_window" in body:
                try:
                    STATE.config["long_talk_window"] = max(
                        0.3, min(2.0, float(body["long_talk_window"])))
                except (TypeError, ValueError):
                    pass
            if "arrow_mode" in body:
                mode = str(body["arrow_mode"]).lower()
                STATE.config["arrow_mode"] = mode if mode in (
                    "scroll", "key", "wheel") else "scroll"
            if "scroll_step" in body:
                try:
                    STATE.config["scroll_step"] = max(20, min(1200, int(float(body["scroll_step"]))))
                except (TypeError, ValueError):
                    pass
            if "scroll_interval" in body:
                try:
                    value = max(0.04, min(0.3, float(body["scroll_interval"])))
                    STATE.config["scroll_interval"] = value
                    if STATE.repeater:
                        STATE.repeater.set_scroll_interval(value)
                except (TypeError, ValueError):
                    pass
            if "repeat_interval" in body:
                try:
                    value = max(0.02, min(0.3, float(body["repeat_interval"])))
                    STATE.config["repeat_interval"] = value
                    if STATE.repeater:
                        STATE.repeater.set_interval(value)
                except (TypeError, ValueError):
                    pass
            STATE.save_config()
            STATE.add_log("设置已保存")
            if mode_changed:
                STATE.apply_voice_mode()
            elif hotkey_changed:
                STATE.apply_voice_mode(announce=False)
            if need_restart and STATE.voice_thread and STATE.voice_thread.is_alive():
                # 声卡和增益在音频流里固定，改了只能重连一次语音桥接
                STATE.stop()
                STATE.start()
        elif path == "/api/detect":
            STATE.toggle_detect(body.get("enabled", False))
        elif path == "/api/stt":
            STATE.set_stt(body)
        elif path == "/api/stt-models":
            self._send(200, {"models": STATE.store.status(), "stt": STATE._stt_payload()})
            return
        elif path == "/api/stt-download":
            wanted = str(body.get("id") or "").strip()
            ids = ([wanted] if wanted in stt.BUNDLE_BY_ID
                   else [b["id"] for b in stt.BUNDLES if b["required"]])
            for bundle_id in ids:
                try:
                    STATE.store.download(bundle_id)
                except Exception as exc:
                    STATE.add_log("下载 %s 失败：%s" % (bundle_id, exc), "error")
            STATE.add_log("已开始下载：%s" % "、".join(
                stt.BUNDLE_BY_ID[i]["title"] for i in ids))
            self._send(200, {"ok": True, "models": STATE.store.status()})
            return
        elif path == "/api/stt-remove":
            wanted = str(body.get("id") or "").strip()
            if wanted not in stt.BUNDLE_BY_ID:
                self._send(400, {"ok": False, "error": "未知模型"})
                return
            STATE.store.remove(wanted)
            if stt.BUNDLE_BY_ID[wanted]["kind"] == "base":
                STATE.stt = None
            STATE.add_log("已删除 %s 的模型文件" % stt.BUNDLE_BY_ID[wanted]["title"])
            self._send(200, {"ok": True, "models": STATE.store.status()})
            return
        elif path == "/api/stt-check":
            self._send(200, STATE.self_test_stt())
            return
        elif path == "/api/type-text":
            text = str(body.get("text") or "")
            if STATE.config.get("stt_copy", True) and text:
                actions.copy_text(text)
            ok = actions.type_text(text)
            STATE.add_log("测试输入成功" if ok else "测试输入失败",
                          "info" if ok else "warning")
        elif path == "/api/map":
            STATE.set_map(body.get("buttons") or {})
        elif path == "/api/test-action":
            action = {"type": body.get("type"), "value": body.get("value")}
            ok = actions.execute(action)
            STATE.add_log(("测试动作成功：" if ok else "测试动作失败：") +
                          f"{action['type']} {action['value']}".strip(),
                          "info" if ok else "warning")
        elif path == "/api/reset-map":
            STATE.set_map(button_map.default_map())
            STATE.add_log("已恢复默认按键映射")
        elif path == "/api/map/default":
            try:
                saved = STATE.save_map_as_default()
                STATE.add_log(f"当前映射已存为出厂默认：{saved.name}（换电脑拉代码即可用）")
            except Exception as exc:
                STATE.add_log(f"保存默认映射失败：{exc}", "error")
        elif path == "/api/clear-log":
            with STATE._lock:
                STATE.logs.clear()
        elif path == "/api/open-sound":
            try:
                os.startfile("ms-settings:sound")
                STATE.add_log("已打开 Windows 声音设置")
            except Exception as exc:
                STATE.add_log(f"打开声音设置失败：{exc}", "error")
        else:
            self._send(404, {"error": "not found"})
            return
        self._send(200, {"ok": True, "status": STATE.status()})


class _SingleServer(ThreadingHTTPServer):
    # Windows 上 SO_REUSEADDR 允许两个进程绑同一个端口，谁收到连接看运气。
    # 关掉它，端口被占了就老老实实报错，别偷偷起第二个实例。
    allow_reuse_address = False


def bind_port(preferred=8765):
    """绑定控制台端口。

    端口被占用只有一个含义：**已经有一个在跑了**。这时候必须退出，
    不能再起第二个 —— 第二个会去抢同一个 ETW 会话，把先启动那个的
    按键通道顶掉，症状是「网页能打开，但遥控器按键完全没反应」，
    非常难查（今天就踩了一次）。
    """
    try:
        return _SingleServer(("127.0.0.1", preferred), Handler), preferred
    except OSError:
        print("")
        print(f"端口 {preferred} 已经被占用：很可能已经有一个遥控语音桥在运行。")
        print(f"  · 想用那个：直接打开 http://127.0.0.1:{preferred}/")
        print("  · 想重启：先把旧的关掉（任务管理器结束 python.exe，"
              "或命令行 taskkill /IM python.exe /F）")
        print("")
        raise SystemExit(1)


def main():
    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)s %(levelname)s %(message)s")
    server, port = bind_port()
    url = f"http://127.0.0.1:{port}/"
    if STATE.config.get("auto_start", True):
        STATE.start()
    threading.Timer(0.8, lambda: webbrowser.open(url)).start()
    print(f"遥控语音桥已启动：{url}")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        STATE.stop()
        server.server_close()


if __name__ == "__main__":
    main()
