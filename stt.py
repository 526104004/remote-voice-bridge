#!/usr/bin/env python3
"""本地语音识别（sherpa-onnx）。

两档模型，按需下载、全部在本机 CPU 上跑，录音不出本机：

  基础模型  silero VAD + SenseVoice-Small(int8)
            松手后立刻出字，约 230 MB，必装
  精细模型  Fun-ASR-Nano 或 Qwen3-ASR(int8)
            第二遍重识别，可选，约 940~960 MB

附加模型（可选，只影响提示与日志，不影响上屏）：
  说话人声纹 campplus  核对这段是不是同一个人的声音
  声学事件   CED       判断是掌声、笑声还是说话
"""

import json
import logging
import os
import threading
import time
import urllib.request
from pathlib import Path

BASE = Path(__file__).resolve().parent
MODEL_DIR = BASE / "models"

SAMPLE_RATE = 16000
UA = "RemoteVoiceBridge/1.0"

HF = "https://hf-mirror.com/{repo}/resolve/main/{file}"
HF_ORIGIN = "https://huggingface.co/{repo}/resolve/main/{file}"
MIRROR = "https://modelscope.cn/models/{repo}/resolve/master/{file}"

# 中文场景加一句提示，能让 SenseVoice 输出简体并自动加标点。
INITIAL_PROMPT = "以下是普通话的句子，请使用简体中文转写。"


def _hf(repo, name, path=None):
    """同一个文件给出多个来源，按顺序试。"""
    path = path or name
    return [
        HF.format(repo=repo, file=path),
        HF_ORIGIN.format(repo=repo, file=path),
    ]


def _ms(repo, name, path=None):
    path = path or name
    return [MIRROR.format(repo=repo, file=path)]


# ---------- 模型清单 ----------

BUNDLES = [
    {
        "id": "vad",
        "title": "语音活动检测",
        "desc": "silero_vad.onnx",
        "kind": "base",
        "required": True,
        "optional": False,
        "note": "自动切掉静音，说话前后空一拍也不会拖慢识别",
        "files": [
            {"path": "silero_vad.onnx", "size": 1807522,
             "urls": _hf("csukuangfj/vad", "silero_vad.onnx")},
        ],
    },
    {
        "id": "sensevoice",
        "title": "语音识别 SenseVoice-Small",
        "desc": "model.int8.onnx",
        "kind": "base",
        "required": True,
        "optional": False,
        "note": "中文、英文、日文、韩文、粤语，64 毫秒出字",
        "files": [
            {"path": "sensevoice/model.int8.onnx", "size": 239233841,
             "urls": _hf("csukuangfj/sherpa-onnx-sense-voice-zh-en-ja-ko-yue-2024-07-17",
                         "model.int8.onnx")},
            {"path": "sensevoice/tokens.txt", "size": 315894,
             "urls": _hf("csukuangfj/sherpa-onnx-sense-voice-zh-en-ja-ko-yue-2024-07-17",
                         "tokens.txt")},
        ],
    },
    {
        "id": "speaker",
        "title": "说话人声纹",
        "desc": "speaker-campplus.onnx",
        "kind": "base",
        "required": False,
        "optional": True,
        "note": "比对每句话和机主音色是否接近，只在日志里提示",
        "files": [
            {"path": "speaker/campplus.onnx", "size": 28281139,
             "urls": _hf("csukuangfj/speaker-embedding-models",
                         "3dspeaker_speech_campplus_sv_zh-cn_16k-common.onnx")},
        ],
    },
    {
        "id": "ced",
        "title": "声学事件（拍桌、掌声、笑声等）",
        "desc": "ced.int8.onnx",
        "kind": "base",
        "required": False,
        "optional": True,
        "note": "没识别出字的时候，说明白这段到底是什么声音",
        "files": [
            {"path": "ced/model.int8.onnx", "size": 10451715,
             "urls": _hf("k2-fsa/sherpa-onnx-ced-mini-audio-tagging-2024-04-19",
                         "model.int8.onnx")},
            {"path": "ced/labels.csv", "size": 14675,
             "urls": _hf("k2-fsa/sherpa-onnx-ced-mini-audio-tagging-2024-04-19",
                         "class_labels_indices.csv")},
        ],
    },
    {
        "id": "funasr-nano",
        "title": "Fun-ASR-Nano",
        "desc": "encoder_adaptor / llm / embedding · int8",
        "kind": "refine",
        "required": False,
        "optional": False,
        "badge": "推荐",
        "note": "实测改坏的少、更快，方言和专有名词明显更好",
        "files": [
            {"path": "funasr-nano/encoder_adaptor.int8.onnx", "size": 238277200,
             "urls": _ms("zengshuishui/FunASR-nano-onnx",
                         "encoder_adaptor.int8.onnx")
             + _hf("csukuangfj/sherpa-onnx-funasr-nano-int8-2025-12-30",
                   "encoder_adaptor.int8.onnx")},
            {"path": "funasr-nano/llm.int8.onnx", "size": 600025527,
             "urls": _ms("zengshuishui/FunASR-nano-onnx",
                         "llm_int8/llm.int8.onnx")
             + _hf("csukuangfj/sherpa-onnx-funasr-nano-int8-2025-12-30",
                   "llm.int8.onnx")},
            {"path": "funasr-nano/embedding.int8.onnx", "size": 155583106,
             "urls": _ms("zengshuishui/FunASR-nano-onnx",
                         "embedding.int8.onnx")
             + _hf("csukuangfj/sherpa-onnx-funasr-nano-int8-2025-12-30",
                   "embedding.int8.onnx")},
            {"path": "funasr-nano/tokenizer/tokenizer.json", "size": 11422654,
             "urls": _ms("zengshuishui/FunASR-nano-onnx",
                         "Qwen3-0.6B/tokenizer.json")
             + _hf("csukuangfj/sherpa-onnx-funasr-nano-int8-2025-12-30",
                   "Qwen3-0.6B/tokenizer.json")},
            {"path": "funasr-nano/tokenizer/vocab.json", "size": 2776833,
             "urls": _ms("zengshuishui/FunASR-nano-onnx",
                         "Qwen3-0.6B/vocab.json")
             + _hf("csukuangfj/sherpa-onnx-funasr-nano-int8-2025-12-30",
                   "Qwen3-0.6B/vocab.json")},
            # BPE 合并表：缺了它 Fun-ASR 的 tokenizer 初始化会直接报错
            {"path": "funasr-nano/tokenizer/merges.txt", "size": 1671853,
             "urls": _ms("zengshuishui/FunASR-nano-onnx",
                         "Qwen3-0.6B/merges.txt")
             + _hf("csukuangfj/sherpa-onnx-funasr-nano-int8-2025-12-30",
                   "Qwen3-0.6B/merges.txt")},
        ],
    },
    {
        "id": "qwen3-asr",
        "title": "Qwen3-ASR",
        "desc": "conv_frontend / encoder / decoder · int8",
        "kind": "refine",
        "required": False,
        "optional": True,
        "note": "会把这场的人名、术语订正当作热词，专有名词多的会议更准；稍慢一些",
        "files": [
            {"path": "qwen3-asr/conv_frontend.onnx", "size": 44148281,
             "urls": _ms("zengshuishui/Qwen3-ASR-onnx", "model_0.6B/conv_frontend.onnx")},
            {"path": "qwen3-asr/encoder.int8.onnx", "size": 182452224,
             "urls": _ms("zengshuishui/Qwen3-ASR-onnx", "model_0.6B/encoder.int8.onnx")},
            {"path": "qwen3-asr/decoder.int8.onnx", "size": 755914231,
             "urls": _ms("zengshuishui/Qwen3-ASR-onnx", "model_0.6B/decoder.int8.onnx")},
            {"path": "qwen3-asr/tokenizer/merges.txt", "size": 1671872,
             "urls": _ms("zengshuishui/Qwen3-ASR-onnx", "tokenizer/merges.txt")},
            {"path": "qwen3-asr/tokenizer/vocab.json", "size": 2776038,
             "urls": _ms("zengshuishui/Qwen3-ASR-onnx", "tokenizer/vocab.json")},
            {"path": "qwen3-asr/tokenizer/tokenizer_config.json", "size": 12493,
             "urls": _ms("zengshuishui/Qwen3-ASR-onnx", "tokenizer/tokenizer_config.json")},
            {"path": "qwen3-asr/tokenizer/config.json", "size": 6144,
             "urls": _ms("zengshuishui/Qwen3-ASR-onnx", "tokenizer/config.json")},
        ],
    },
]

BUNDLE_BY_ID = {bundle["id"]: bundle for bundle in BUNDLES}
REFINE_CHOICES = ("off", "funasr-nano", "qwen3-asr")


def bundle_size(bundle):
    return sum(item["size"] for item in bundle["files"])


def size_text(num_bytes):
    if num_bytes >= 1024 ** 3:
        return "%.2f GB" % (num_bytes / 1024 ** 3)
    return "%.1f MB" % (num_bytes / 1048576)


# ---------- 下载 ----------

def _fetch(url, part, expected, report):
    """把 url 续传进 part 文件；report(have, total) 用于进度。

    返回 (已写入字节, 服务器声明的总长)。总长以服务器为准——
    清单里写的体积只是给人看的估计值，不能拿来当校验依据。
    """
    have = part.stat().st_size if part.exists() else 0
    if expected and have >= expected:
        return have, expected
    request = urllib.request.Request(url, headers={"User-Agent": UA})
    if have:
        request.add_header("Range", "bytes=%d-" % have)
    with urllib.request.urlopen(request, timeout=30) as response:
        if have and getattr(response, "status", 200) != 206:
            # 服务器不支持续传，只能从头来
            have = 0
        total = int(response.headers.get("Content-Length") or 0) + have
        mode = "ab" if have else "wb"
        last = 0.0
        with open(part, mode) as handle:
            while True:
                chunk = response.read(262144)
                if not chunk:
                    break
                handle.write(chunk)
                have += len(chunk)
                now = time.time()
                if report and now - last > 0.4:
                    last = now
                    report(have, total or expected)
        return have, (total or expected)


def download_bundle(bundle, report=None, log=None):
    """按清单顺序下载一个包，单文件失败会换镜像重试。"""
    for item in bundle["files"]:
        target = MODEL_DIR / item["path"]
        target.parent.mkdir(parents=True, exist_ok=True)
        expected = item["size"]
        if target.exists() and target.stat().st_size >= expected * 0.97:
            if report:
                report(expected, expected)
            continue
        part = target.with_name(target.name + ".part")
        errors = []
        for url in item["urls"]:
            try:
                if log:
                    log("正在下载 %s（约 %s）" % (item["path"], size_text(expected)))
                got, total = _fetch(url, part, expected, report)
                if total and got < total * 0.99:
                    raise OSError("只下到 %s / %s" % (size_text(got), size_text(total)))
                if total and abs(total - expected) > max(20480, expected * 0.02):
                    # 清单里的估计值和实际不符，按实际值修正，续传和校验才准
                    item["size"] = total
                part.replace(target)
                errors = []
                break
            except Exception as exc:  # noqa: BLE001 - 换下一个源重试
                errors.append("%s -> %s" % (url.split("/")[2], exc))
                if part.exists() and part.stat().st_size > 0 and expected and \
                        part.stat().st_size >= expected * 0.97:
                    part.replace(target)
                    errors = []
                    break
        if errors:
            raise RuntimeError("；".join(errors[-2:]))


class ModelStore:
    """管理 models/ 下的模型文件与下载状态。"""

    def __init__(self, on_status=None):
        self.on_status = on_status
        self._lock = threading.Lock()
        self._progress = {}
        self._state = {}
        self._threads = {}

    # ---- 查询 ----

    def have(self, bundle_id):
        bundle = BUNDLE_BY_ID.get(bundle_id)
        if not bundle:
            return False
        for item in bundle["files"]:
            target = MODEL_DIR / item["path"]
            if not target.exists():
                return False
            if target.stat().st_size < item["size"] * 0.97:
                return False
        return True

    def path(self, rel):
        return MODEL_DIR / rel

    def state(self, bundle_id):
        with self._lock:
            state = self._state.get(bundle_id)
        if state == "downloading":
            return "downloading"
        if state == "error":
            return "error"
        return "ready" if self.have(bundle_id) else "missing"

    def progress(self, bundle_id):
        with self._lock:
            return self._progress.get(bundle_id)

    def status(self):
        rows = []
        for bundle in BUNDLES:
            state = self.state(bundle["id"])
            have, total = 0, bundle_size(bundle)
            if state == "ready":
                have = total
            else:
                have = sum(
                    (MODEL_DIR / item["path"]).stat().st_size
                    if (MODEL_DIR / item["path"]).exists() else 0
                    for item in bundle["files"])
                got = self.progress(bundle["id"])
                if got:
                    have = max(have, got[0])
                    total = got[1] or total
            rows.append({
                "id": bundle["id"],
                "title": bundle["title"],
                "desc": bundle["desc"],
                "kind": bundle["kind"],
                "required": bundle["required"],
                "optional": bundle["optional"],
                "badge": bundle.get("badge", ""),
                "note": bundle.get("note", ""),
                "size": bundle_size(bundle),
                "size_text": size_text(bundle_size(bundle)),
                "have": have,
                "percent": round(min(100.0, have * 100.0 / total), 1) if total else 0.0,
                "state": state,
                "detail": self._detail(bundle["id"]),
            })
        return rows

    def _detail(self, bundle_id):
        with self._lock:
            return self._state.get(bundle_id + ":msg")

    # ---- 下载 ----

    def download(self, bundle_id):
        bundle = BUNDLE_BY_ID.get(bundle_id)
        if not bundle:
            raise KeyError(bundle_id)
        with self._lock:
            if self._state.get(bundle_id) == "downloading":
                return
            self._state[bundle_id] = "downloading"
            self._progress[bundle_id] = (0, bundle_size(bundle))
        thread = threading.Thread(target=self._run, args=(bundle,), daemon=True,
                                  name="model-download-" + bundle_id)
        self._threads[bundle_id] = thread
        thread.start()

    def _run(self, bundle):
        bid = bundle["id"]
        total = bundle_size(bundle)
        done_before = 0
        try:
            for item in bundle["files"]:
                download_bundle(
                    {**bundle, "files": [item]},
                    report=lambda have, _expected, base=done_before: self._progress.__setitem__(
                        bid, (base + have, total)),
                    log=self.on_status)
                done_before += item["size"]
            with self._lock:
                self._state[bid] = "ready"
            self._progress.pop(bid, None)
            if self.on_status:
                self.on_status("%s 已就绪（%s）" % (bundle["title"], size_text(total)))
        except Exception as exc:  # noqa: BLE001 - 失败要显示在界面上
            with self._lock:
                self._state[bid] = "error"
                self._state[bid + ":msg"] = str(exc)[:200]
            if self.on_status:
                self.on_status("%s 下载失败：%s" % (bundle["title"], exc), "warn")
        finally:
            self._progress.pop(bid, None)

    def remove(self, bundle_id):
        bundle = BUNDLE_BY_ID.get(bundle_id)
        if not bundle:
            return
        for item in bundle["files"]:
            target = MODEL_DIR / item["path"]
            for path in (target, target.with_name(target.name + ".part")):
                try:
                    if path.exists():
                        path.unlink()
                except Exception as exc:  # noqa: BLE001
                    logging.warning("删除 %s 失败：%s", path, exc)
        with self._lock:
            self._state.pop(bundle_id, None)


# ---------- 识别 ----------

class SpeechToText:
    """sherpa-onnx 本地识别：VAD 切句 + SenseVoice，可选精细模型二次识别。"""

    def __init__(self, store, language="zh", refine="off", refine_wait=False,
                 on_status=None, on_refine=None, debug_wav=False):
        self.store = store
        self.language = language or "zh"
        self.refine = refine if refine in REFINE_CHOICES else "off"
        self.refine_wait = bool(refine_wait)
        self.on_status = on_status
        self.on_refine = on_refine
        self.debug_wav = debug_wav

        self._vad = None
        self._vad_window = 512
        # 边收边认：还没上屏的那一截音频
        self._stream_audio = None
        self._asr = None
        self._tagging = None
        self._speaker = None
        self._refine_model = None
        self._refine_loaded = ""

        self.loading = False
        self.load_error = None
        self.last_text = ""
        self.last_first = ""
        self.last_cost = 0.0
        self.last_refine_cost = 0.0

        self._asr_lock = threading.Lock()
        self._stream_lock = threading.Lock()
        self._vad_lock = threading.Lock()
        self._refine_lock = threading.Lock()
        self._aux_lock = threading.Lock()
        self._load_lock = threading.Lock()

    # ---- 状态 ----

    def ready(self):
        return self._asr is not None

    def refine_ready(self):
        return self._refine_model is not None

    def status(self):
        return {
            "ready": self.ready(),
            "loading": self.loading,
            "error": self.load_error,
            "language": self.language,
            "refine": self.refine,
            "refine_wait": self.refine_wait,
            "refine_ready": self.refine_ready(),
            "refine_loaded": self._refine_loaded,
            "last_text": self.last_text,
            "last_first": self.last_first,
            "last_cost": round(self.last_cost, 2),
            "last_refine_cost": round(self.last_refine_cost, 2),
        }

    def _status(self, message, level="info"):
        logging.log(logging.INFO if level == "info" else logging.WARNING, message)
        if self.on_status:
            try:
                self.on_status(message, level)
            except TypeError:
                self.on_status(message)
            except Exception:  # noqa: BLE001
                pass

    # ---- 加载 ----

    def warm_up(self):
        threading.Thread(target=self._ensure_base, daemon=True).start()

    def _ensure_base(self):
        with self._load_lock:
            if self._asr is not None:
                return True
            if self.loading:
                return self._asr is not None
            self.loading = True
            started = time.time()
            try:
                try:
                    import sherpa_onnx as so
                except ImportError:
                    self.load_error = "sherpa-onnx 未安装：python -m pip install sherpa-onnx"
                    self._status(self.load_error, "warn")
                    return False

                if not self.store.have("vad") or not self.store.have("sensevoice"):
                    self.load_error = "基础模型还没下载完整"
                    self._status("本地识别还缺基础模型，先在上面点「下载」", "warn")
                    return False

                self._status("正在加载本地识别模型（SenseVoice-Small）…")
                config = so.VadModelConfig()
                config.silero_vad.model = str(self.store.path("silero_vad.onnx"))
                config.silero_vad.threshold = 0.5
                config.silero_vad.min_silence_duration = 0.35
                config.silero_vad.min_speech_duration = 0.15
                config.silero_vad.max_speech_duration = 20
                config.sample_rate = SAMPLE_RATE
                config.num_threads = 1
                config.provider = "cpu"
                self._vad = so.VoiceActivityDetector(config, buffer_size_in_seconds=120)
                self._vad_window = config.silero_vad.window_size or 512

                threads = max(2, min(4, (os.cpu_count() or 4) // 2))
                self._asr = so.OfflineRecognizer.from_sense_voice(
                    model=str(self.store.path("sensevoice/model.int8.onnx")),
                    tokens=str(self.store.path("sensevoice/tokens.txt")),
                    num_threads=threads,
                    use_itn=True,
                    language=self.language if self.language in ("zh", "en", "ja", "ko", "yue") else "auto",
                    debug=False,
                    provider="cpu",
                )
                self.load_error = None
                self._status("本地识别已就绪（%.1f 秒），松手就出字" % (time.time() - started))
                if self.refine != "off":
                    threading.Thread(target=self._ensure_refine, daemon=True).start()
                return True
            except Exception as exc:  # noqa: BLE001
                self.load_error = "%s: %s" % (type(exc).__name__, exc)
                self._status("本地识别加载失败：%s" % self.load_error, "warn")
                return False
            finally:
                self.loading = False

    def _ensure_refine(self):
        if self.refine == "off":
            return None
        if self._refine_model is not None and self._refine_loaded == self.refine:
            return self._refine_model
        with self._load_lock:
            if self._refine_model is not None and self._refine_loaded == self.refine:
                return self._refine_model
            if not self.store.have(self.refine):
                self._status("精细识别模型还没下载，先用基础结果" , "warn")
                return None
            started = time.time()
            try:
                try:
                    import sherpa_onnx as so
                except ImportError:
                    self._status("sherpa-onnx 未安装，精细识别用不了", "warn")
                    return None

                threads = max(2, min(4, (os.cpu_count() or 4) // 2))
                if self.refine == "funasr-nano":
                    self._status("正在加载精细识别模型（Fun-ASR-Nano，约 960 MB）…")
                    self._refine_model = so.OfflineRecognizer.from_funasr_nano(
                        encoder_adaptor=str(self.store.path("funasr-nano/encoder_adaptor.int8.onnx")),
                        llm=str(self.store.path("funasr-nano/llm.int8.onnx")),
                        embedding=str(self.store.path("funasr-nano/embedding.int8.onnx")),
                        tokenizer=str(self.store.path("funasr-nano/tokenizer")),
                        num_threads=threads,
                        language=self.language if self.language in ("zh", "en", "ja") else "zh",
                        itn=True,
                        debug=False,
                        provider="cpu",
                    )
                else:
                    self._status("正在加载精细识别模型（Qwen3-ASR 0.6B，约 940 MB）…")
                    self._refine_model = so.OfflineRecognizer.from_qwen3_asr(
                        conv_frontend=str(self.store.path("qwen3-asr/conv_frontend.onnx")),
                        encoder=str(self.store.path("qwen3-asr/encoder.int8.onnx")),
                        decoder=str(self.store.path("qwen3-asr/decoder.int8.onnx")),
                        tokenizer=str(self.store.path("qwen3-asr/tokenizer")),
                        num_threads=threads,
                        debug=False,
                        provider="cpu",
                    )
                self._refine_loaded = self.refine
                self._status("精细识别已就绪（%.1f 秒）" % (time.time() - started))
                return self._refine_model
            except Exception as exc:  # noqa: BLE001
                self._refine_model = None
                self._status("精细识别加载失败：%s: %s" % (type(exc).__name__, exc), "warn")
                return None

    def _ensure_tagging(self):
        if self._tagging is not None:
            return self._tagging
        if not self.store.have("ced"):
            return None
        with self._aux_lock:
            if self._tagging is not None:
                return self._tagging
            try:
                import sherpa_onnx as so

                config = so.AudioTaggingConfig(
                    model=so.AudioTaggingModelConfig(
                        zipformer=so.OfflineZipformerAudioTaggingModelConfig(
                            model=str(self.store.path("ced/model.int8.onnx"))),
                        num_threads=1, debug=False, provider="cpu"),
                    labels=str(self.store.path("ced/labels.csv")),
                    top_k=3,
                )
                self._tagging = so.AudioTagging(config)
            except Exception as exc:  # noqa: BLE001
                logging.warning("声学事件模型加载失败：%s", exc)
                self._tagging = False
        return self._tagging or None

    def _ensure_speaker(self):
        if self._speaker is not None:
            return self._speaker
        if not self.store.have("speaker"):
            return None
        with self._aux_lock:
            if self._speaker is not None:
                return self._speaker
            try:
                import sherpa_onnx as so

                self._speaker = so.SpeakerEmbeddingExtractor(
                    so.SpeakerEmbeddingExtractorConfig(
                        model=str(self.store.path("speaker/campplus.onnx")),
                        num_threads=1, debug=False, provider="cpu"))
            except Exception as exc:  # noqa: BLE001
                logging.warning("声纹模型加载失败：%s", exc)
                self._speaker = False
        return self._speaker or None

    # ---- 切句 ----

    def _split(self, audio):
        """用 VAD 把一段话切成若干句子；切不出来就整段当一句。"""
        if self._vad is None:
            return [audio]
        import numpy as np

        segments = []
        try:
            with self._vad_lock:
                self._vad.reset()
                window = int(self._vad_window or 512)
                for start in range(0, len(audio), window):
                    chunk = audio[start:start + window]
                    if len(chunk) < window:
                        chunk = np.pad(chunk, (0, window - len(chunk)))
                    self._vad.accept_waveform(np.asarray(chunk, dtype=np.float32))
                    while not self._vad.empty():
                        segments.append(np.asarray(self._vad.front.samples, dtype=np.float32))
                        self._vad.pop()
                self._vad.flush()
                while not self._vad.empty():
                    segments.append(np.asarray(self._vad.front.samples, dtype=np.float32))
                    self._vad.pop()
        except Exception as exc:  # noqa: BLE001
            logging.warning("VAD 切句失败，整段识别：%s", exc)
            return [audio]
        segments = [seg for seg in segments if seg.size >= SAMPLE_RATE * 0.1]
        return segments or [audio]

    # ---- 边收边认：边说话边出字 ----
    #
    # 不靠 VAD 切句：这台遥控器的音频偏轻，silero 经常一整天都判定「没人说话」，
    # 拿 VAD 决定什么时候出字会变成一直不出字。改成「缓冲累积 + 反复整段认」：
    # 每次把还没上屏的音频整段认一遍，只打这次新增的部分，改口了就回删几位。

    def stream_reset(self):
        """开始一段新的语音流。"""
        with self._stream_lock:
            self._stream_audio = None

    def stream_append(self, samples):
        """追加新收到的音频，返回缓冲里现在有多少秒。"""
        import numpy as np

        audio = np.asarray(samples, dtype=np.float32)
        if audio.size == 0:
            return self.stream_seconds()
        with self._stream_lock:
            if self._stream_audio is None or not self._stream_audio.size:
                self._stream_audio = audio
            else:
                self._stream_audio = np.concatenate([self._stream_audio, audio])
            return self._stream_audio.size / float(SAMPLE_RATE)

    def stream_seconds(self):
        with self._stream_lock:
            if self._stream_audio is None:
                return 0.0
            return self._stream_audio.size / float(SAMPLE_RATE)

    def stream_commit(self):
        """这一截已经上屏，清空缓冲（长对话里防止越滚越慢）。"""
        with self._stream_lock:
            self._stream_audio = None

    def stream_hypothesis(self):
        """把当前缓冲整段认一遍，返回目前的文字（给前端做增量上屏）。"""
        import numpy as np

        with self._stream_lock:
            audio = None if self._stream_audio is None else self._stream_audio.copy()
        if audio is None or audio.size < SAMPLE_RATE * 0.25:
            return ""
        if not self._ensure_base():
            return ""
        peak = float(np.max(np.abs(audio))) or 1.0
        if peak < 0.01:
            return ""
        audio = audio * min(8.0, 0.9 / peak)
        with self._asr_lock:
            stream = self._asr.create_stream()
            stream.accept_waveform(SAMPLE_RATE, audio)
            self._asr.decode_stream(stream)
            text = (stream.result.text or "").strip()
        return self._clean(text)

    # ---- 推理 ----

    def transcribe(self, samples, sample_rate=SAMPLE_RATE, wait_refine=None):
        """samples: float32 单声道，返回识别文本（可能为空）。"""
        if samples is None or len(samples) == 0:
            return ""
        import numpy as np

        audio = np.asarray(samples, dtype=np.float32)
        if sample_rate and sample_rate != SAMPLE_RATE:
            count = int(len(audio) * SAMPLE_RATE / sample_rate)
            audio = np.interp(np.linspace(0, len(audio) - 1, count),
                              np.arange(len(audio)), audio).astype(np.float32)
        duration = len(audio) / float(SAMPLE_RATE)
        if duration < 0.25:
            return ""

        audio = self._trim_silence(audio)
        if audio.size < SAMPLE_RATE * 0.2:
            return ""
        peak = float(np.max(np.abs(audio))) or 1.0
        rms = float(np.sqrt(np.mean(audio ** 2)))
        if self.debug_wav:
            self._save_wav(audio)
        if peak < 0.01:
            self._status("这段录音几乎没声音，可能没按到语音键", "warn")
            return ""
        audio = audio * min(8.0, 0.9 / peak)

        if not self._ensure_base():
            return ""

        started = time.time()
        segments = self._split(audio)
        pieces = []
        with self._asr_lock:
            for segment in segments:
                stream = self._asr.create_stream()
                stream.accept_waveform(SAMPLE_RATE, segment)
                self._asr.decode_stream(stream)
                text = (stream.result.text or "").strip()
                if text:
                    pieces.append(text)
        raw = "".join(pieces)
        first = self._clean(raw)
        self.last_cost = time.time() - started
        self.last_first = first
        self.last_text = first

        self._inspect(audio, first)

        if not first:
            if duration > 0.5:
                heard = raw.strip()
                if heard:
                    # 模型只吐了标点/符号，这种没法上屏
                    self._status("模型只输出了符号「%s」，已忽略（%.1f 秒 / 峰值 %.2f / RMS %.3f）"
                                 % (heard[:20], duration, peak, rms), "warn")
                else:
                    self._status("这段录音没有识别出文字（%.1f 秒 / 峰值 %.2f / RMS %.3f）"
                                 % (duration, peak, rms), "warn")
            return ""

        self._status("识别完成（%.1f 秒音频 / %.1f 秒 / 峰值 %.2f / RMS %.3f）：%s"
                     % (duration, self.last_cost, peak, rms, first))

        if self.refine == "off":
            return first

        if wait_refine is None:
            wait_refine = self.refine_wait
        if wait_refine:
            refined = self._refine_text(audio)
            if refined:
                self.last_text = refined
                if refined != first:
                    self._status("精细识别改写：%s" % refined)
                return refined
            return first

        threading.Thread(target=self._refine_async, args=(audio, first), daemon=True,
                         name="stt-refine").start()
        return first

    def _refine_text(self, audio):
        if self.refine == "off":
            return ""
        model = self._ensure_refine()
        if model is None:
            return ""
        started = time.time()
        pieces = []
        segments = self._split(audio)
        try:
            with self._refine_lock:
                for segment in segments:
                    stream = model.create_stream()
                    stream.accept_waveform(SAMPLE_RATE, segment)
                    model.decode_stream(stream)
                    text = (stream.result.text or "").strip()
                    if text:
                        pieces.append(text)
        except Exception as exc:  # noqa: BLE001
            self._status("精细识别出错，保留基础结果：%s" % exc, "warn")
            return ""
        self.last_refine_cost = time.time() - started
        text = self._clean("".join(pieces))
        return text

    def _refine_async(self, audio, first):
        refined = self._refine_text(audio)
        if not refined:
            return
        self.last_text = refined
        if refined == first:
            return
        self._status("精细识别在 %.1f 秒后改写：%s" % (self.last_refine_cost, refined))
        if self.on_refine:
            try:
                self.on_refine(refined, first)
            except Exception:  # noqa: BLE001
                pass

    # ---- 旁路检查：声纹 / 声学事件 ----

    def _inspect(self, audio, text):
        tagger = self._ensure_tagging()
        if tagger:
            try:
                import sherpa_onnx  # noqa: F401

                stream = tagger.create_stream()
                stream.accept_waveform(SAMPLE_RATE, audio)
                events = tagger.compute(stream, 3)
                names = ["%s(%.0f%%)" % (e.name, e.prob * 100) for e in events]
                if names:
                    if text:
                        logging.info("声学事件：%s", "、".join(names))
                    elif events and events[0].prob > 0.3:
                        self._status("这段更像「%s」，不是说话" % events[0].name, "warn")
            except Exception as exc:  # noqa: BLE001
                logging.info("声学事件识别失败：%s", exc)

        speaker = self._ensure_speaker()
        if speaker and text:
            try:
                stream = speaker.create_stream()
                stream.accept_waveform(SAMPLE_RATE, audio)
                stream.input_finished()
                if speaker.is_ready(stream):
                    vector = list(speaker.compute(stream))
                    similarity = self._speaker_similarity(vector)
                    if similarity is not None:
                        logging.info("声纹相似度：%.2f", similarity)
                        if similarity < 0.25:
                            self._status("这段音色和机主差别较大（相似度 %.2f）" % similarity)
            except Exception as exc:  # noqa: BLE001
                logging.info("声纹比对失败：%s", exc)

    ANCHOR_PATH = "speaker/anchor.json"

    def _speaker_similarity(self, vector):
        anchor_path = self.store.path(self.ANCHOR_PATH)
        anchor = None
        if anchor_path.exists():
            try:
                anchor = json.loads(anchor_path.read_text(encoding="utf-8"))
            except Exception:  # noqa: BLE001
                anchor = None
        if not anchor:
            anchor_path.parent.mkdir(parents=True, exist_ok=True)
            anchor_path.write_text(json.dumps(vector), encoding="utf-8")
            self._status("已记下机主声纹基准，之后每句会比对音色")
            return None
        if len(anchor) != len(vector):
            anchor_path.write_text(json.dumps(vector), encoding="utf-8")
            return None
        dot = sum(a * b for a, b in zip(anchor, vector))
        na = sum(a * a for a in anchor) ** 0.5
        nb = sum(b * b for b in vector) ** 0.5
        if not na or not nb:
            return None
        return dot / (na * nb)

    # ---- 文本整理 ----

    def _clean(self, text):
        """只做排版整理。

        以前这里会把「你好，你好，你好」这类重复句当噪声幻觉清掉，
        但用户真的会重复说同一句（测试连说五遍就整条被吞了）。
        宁可多打几个字，也不能把说过的话丢掉。
        """
        text = self._polish(text)
        # 只有一种情况仍然要清掉：模型把提示词本身回显出来（那不是用户说的话）
        return "" if text.strip() == INITIAL_PROMPT else text

    @staticmethod
    def _polish(text):
        """中文里不该有空格，顺手把半角标点换成全角。"""
        import re

        if not text:
            return ""
        text = re.sub(r"\s+(?=[\u4e00-\u9fff])|(?<=[\u4e00-\u9fff])\s+", "", text)
        table = {",": "，", "?": "？", "!": "！", ":": "：", ";": "；",
                 "(": "（", ")": "）"}
        text = re.sub(r"(?<=[\u4e00-\u9fff])\.", "。", text)
        return "".join(table.get(ch, ch) for ch in text).strip()

    @staticmethod
    def _trim_silence(audio, threshold=0.008, pad=0.12):
        import numpy as np

        if audio.size == 0:
            return audio
        loud = np.abs(audio) > threshold
        if not loud.any():
            return audio[:0]
        first = int(np.argmax(loud))
        last = len(audio) - int(np.argmax(loud[::-1]))
        margin = int(SAMPLE_RATE * pad)
        return audio[max(0, first - margin):min(len(audio), last + margin)]

    @staticmethod
    def _save_wav(audio):
        import time
        import wave

        try:
            data = (audio * 32767).clip(-32768, 32767).astype("<i2").tobytes()
            keep = BASE / ".scratch" / "wav"
            keep.mkdir(parents=True, exist_ok=True)
            targets = [BASE / "_last_utterance.wav",
                       keep / ("%s_%.1fs.wav" % (time.strftime("%H%M%S"),
                                                 len(audio) / float(SAMPLE_RATE)))]
            for path in targets:
                with wave.open(str(path), "wb") as handle:
                    handle.setnchannels(1)
                    handle.setsampwidth(2)
                    handle.setframerate(SAMPLE_RATE)
                    handle.writeframes(data)
            # 只留最近 40 段，别让调试录音把目录撑大
            for old in sorted(keep.glob("*.wav"))[:-40]:
                old.unlink(missing_ok=True)
        except Exception as exc:  # noqa: BLE001
            logging.warning("保存调试音频失败：%s", exc)
