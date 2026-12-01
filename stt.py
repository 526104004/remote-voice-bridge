#!/usr/bin/env python3
"""把遥控器录到的语音转成文字。

模型用 faster-whisper 在本地 CPU 上跑，不上传任何录音。
首次使用会下载模型（默认 small，约 480 MB），之后完全离线。
"""

import logging
import os
import threading
import time
import urllib.request
from pathlib import Path

BASE = Path(__file__).resolve().parent
MODEL_DIR = BASE / "models"

# Hugging Face 官方站在国内经常连不上，默认走镜像后端（ModelScope 速度更快）。
MIRROR = "https://modelscope.cn/models/pengzhendong/faster-whisper-{size}/resolve/master/{file}"
MODEL_FILES = ["config.json", "model.bin", "tokenizer.json", "vocabulary.txt",
               "preprocessor_config.json"]

os.environ.setdefault("HF_ENDPOINT", "https://hf-mirror.com")
os.environ.setdefault("HF_HUB_DISABLE_TELEMETRY", "1")

MODEL_SIZES = ["tiny", "base", "small", "medium"]
DEFAULT_MODEL = "small"
SAMPLE_RATE = 16000

# 中文场景加一句提示，能让模型输出简体并自动加标点。
INITIAL_PROMPT = "以下是普通话的句子，请使用简体中文转写。"


def model_dir_for(size):
    return MODEL_DIR / f"whisper-{size}"


def is_downloaded(size):
    target = model_dir_for(size) / "model.bin"
    return target.exists() and target.stat().st_size > 1024 * 1024


def _fetch(url, target, on_progress=None):
    tmp = target.with_suffix(target.suffix + ".part")
    request = urllib.request.Request(url, headers={"User-Agent": "RemoteVoiceBridge/1.0"})
    with urllib.request.urlopen(request, timeout=60) as response:
        total = int(response.headers.get("Content-Length") or 0)
        done = 0
        last_report = 0.0
        with open(tmp, "wb") as handle:
            while True:
                chunk = response.read(256 * 1024)
                if not chunk:
                    break
                handle.write(chunk)
                done += len(chunk)
                if on_progress and total:
                    now = time.time()
                    if now - last_report > 1.5:
                        last_report = now
                        on_progress(done, total)
    if total and tmp.stat().st_size < total:
        raise OSError(f"下载不完整：{tmp.stat().st_size}/{total}")
    tmp.replace(target)


def download_model(size, on_status=None):
    """从镜像源把指定尺寸的模型拉到本地目录。"""
    dest = model_dir_for(size)
    dest.mkdir(parents=True, exist_ok=True)
    for name in MODEL_FILES:
        target = dest / name
        if target.exists() and target.stat().st_size > 0:
            continue
        url = MIRROR.format(size=size, file=name)
        try:
            _fetch(url, target,
                   on_progress=(lambda done, total, n=name: on_status(
                       f"正在下载 {size} 模型（{n} {done // 1048576}/{total // 1048576} MB）"))
                   if on_status and name == "model.bin" else None)
        except Exception as exc:
            if name in ("config.json", "model.bin", "tokenizer.json", "vocabulary.txt"):
                raise
            logging.info("可选文件 %s 下载失败，忽略：%s", name, exc)
    return dest


class SpeechToText:
    """懒加载的本地语音识别器，线程安全地串行推理。"""

    def __init__(self, model_size=DEFAULT_MODEL, language="zh", on_status=None,
                 debug_wav=False):
        self.model_size = model_size if model_size in MODEL_SIZES else DEFAULT_MODEL
        self.language = language or "zh"
        self.on_status = on_status
        self.debug_wav = debug_wav
        self.model = None
        self.load_error = None
        self.loading = False
        self._lock = threading.Lock()
        self._load_lock = threading.Lock()
        self.last_text = ""
        self.last_cost = 0.0

    # ---------- 状态 ----------

    def ready(self):
        return self.model is not None

    def status(self):
        return {
            "model": self.model_size,
            "language": self.language,
            "ready": self.ready(),
            "loading": self.loading,
            "error": self.load_error,
            "last_text": self.last_text,
            "last_cost": round(self.last_cost, 2),
        }

    def _status(self, message, level="info"):
        logging.log(logging.INFO if level == "info" else logging.WARNING, message)
        if self.on_status:
            try:
                self.on_status(message, level)
            except TypeError:
                self.on_status(message)
            except Exception:
                pass

    # ---------- 模型 ----------

    def warm_up(self):
        """后台线程加载模型，避免第一次说话时干等。"""
        threading.Thread(target=self._ensure_model, daemon=True).start()

    def _ensure_model(self):
        with self._load_lock:
            if self.model is not None or self.loading:
                return self.model is not None
            self.loading = True
            started = time.time()
            try:
                from faster_whisper import WhisperModel

                MODEL_DIR.mkdir(exist_ok=True)
                if not is_downloaded(self.model_size):
                    self._status(f"首次使用，开始下载语音模型 {self.model_size}…")
                    download_model(self.model_size, self._status)
                source = (str(model_dir_for(self.model_size))
                          if is_downloaded(self.model_size) else self.model_size)
                self._status(f"正在加载语音模型 {self.model_size}…")
                self.model = WhisperModel(
                    source,
                    device="cpu",
                    compute_type="int8",
                    download_root=None if source != self.model_size else str(MODEL_DIR),
                    cpu_threads=min(8, os.cpu_count() or 4),
                )
                self.load_error = None
                self._status("语音模型已就绪（%.1f 秒），按住语音键说话即可转文字"
                             % (time.time() - started))
                return True
            except Exception as exc:
                self.load_error = f"{type(exc).__name__}: {exc}"
                self._status(f"语音模型加载失败：{self.load_error}", "warn")
                return False
            finally:
                self.loading = False

    # ---------- 推理 ----------

    def transcribe(self, samples, sample_rate=SAMPLE_RATE):
        """samples: 16 kHz 单声道 float 列表/数组，返回识别文本（可能为空）。"""
        if samples is None or len(samples) == 0:
            return ""
        duration = len(samples) / float(sample_rate)
        if duration < 0.25:
            return ""
        if not self._ensure_model():
            return ""

        import numpy as np

        audio = np.asarray(samples, dtype=np.float32)
        audio = self._trim_silence(audio, sample_rate)
        if audio.size < sample_rate * 0.2:
            return ""
        peak = float(np.max(np.abs(audio))) or 1.0
        rms = float(np.sqrt(np.mean(audio ** 2)))
        if self.debug_wav:
            self._save_wav(audio, sample_rate)
        self._status("音频 %.1f 秒 / 峰值 %.2f / RMS %.3f" % (duration, peak, rms))
        if peak < 0.01:
            self._status("这段录音几乎没声音，可能没按到语音键", "warn")
            return ""
        audio = audio * min(8.0, 0.9 / peak)

        started = time.time()
        with self._lock:
            segments, _info = self.model.transcribe(
                audio,
                language=None if self.language == "auto" else self.language,
                beam_size=5,
                # 这台机器上 onnxruntime 一导入就崩，VAD 关掉，改用 _trim_silence 预处理。
                vad_filter=False,
                initial_prompt=INITIAL_PROMPT if self.language in ("zh", "auto") else None,
                condition_on_previous_text=False,
            )
            segments = [seg for seg in segments
                        if seg.no_speech_prob < 0.6 and seg.avg_logprob > -1.0]
            text = "".join(seg.text for seg in segments).strip()
        # 纯噪声时模型偶尔会复读提示词，直接判为无效。
        if text and text.strip("。！？ ") in INITIAL_PROMPT:
            text = ""
        text = self._drop_loops(self._polish(text))
        self.last_cost = time.time() - started
        self.last_text = text
        if text:
            self._status("识别完成（%.1f 秒音频 / 用时 %.1f 秒）：%s"
                         % (duration, self.last_cost, text))
        else:
            self._status("这段录音没有识别出文字", "warn")
        return text

    @staticmethod
    def _drop_loops(text):
        """去掉 whisper 在噪声上常见的「你好，你好，你好」式复读。"""
        import re

        if not text:
            return ""
        parts = [p for p in re.split(r"(?<=[，。！？])", text) if p]
        kept = []
        for part in parts:
            if len(kept) >= 2 and kept[-1].strip() == part.strip() and kept[-2].strip() == part.strip():
                continue
            kept.append(part)
        cleaned = "".join(kept).strip()
        core = cleaned.strip("，。！？ ")
        if len(core) >= 6 and len(set(core)) <= 3:
            return ""
        return cleaned

    @staticmethod
    def _save_wav(audio, sample_rate):
        import wave

        try:
            data = (audio * 32767).clip(-32768, 32767).astype("<i2").tobytes()
            with wave.open(str(BASE / "_last_utterance.wav"), "wb") as handle:
                handle.setnchannels(1)
                handle.setsampwidth(2)
                handle.setframerate(sample_rate)
                handle.writeframes(data)
        except Exception as exc:
            logging.warning("保存调试音频失败：%s", exc)

    @staticmethod
    def _polish(text):
        """Whisper 的中文标点常是半角，这里统一成中文标点并去掉多余空格。"""
        import re

        if not text:
            return ""
        text = re.sub(r"\s+(?=[\u4e00-\u9fff])|(?<=[\u4e00-\u9fff])\s+", "", text)
        table = {",": "，", "?": "？", "!": "！", ":": "：", ";": "；",
                 "(": "（", ")": "）"}
        text = re.sub(r"(?<=[\u4e00-\u9fff])\.", "。", text)
        return "".join(table.get(ch, ch) for ch in text).strip()

    @staticmethod
    def _trim_silence(audio, sample_rate, threshold=0.008, pad=0.12):
        import numpy as np

        if audio.size == 0:
            return audio
        loud = np.abs(audio) > threshold
        if not loud.any():
            return audio[:0]
        first = int(np.argmax(loud))
        last = len(audio) - int(np.argmax(loud[::-1]))
        margin = int(sample_rate * pad)
        return audio[max(0, first - margin):min(len(audio), last + margin)]
