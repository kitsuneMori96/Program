#!/usr/bin/env python3
"""
flac_and_wav_to_mkv_with_gpu.py

GUI tool: single image + folder of audio files (.flac/.wav/.mp3/.m4a/.ogg/.wma/.opus/.aiff)
  -> for each audio file, ONE ffmpeg command produces the .mkv directly:
     video track copied out of a full-length reference video (or encoded from the
     image when the reference is unavailable) + audio resampled/encoded to FLAC
     (or stream-copied when it is already the target format) + matroska mux
  - the short reference video is encoded once (GPU accelerated, CPU fallback) and
    loop-copied into a full-length one, so no per-file intermediate files are written
  - audio track disposition is set to default so players auto-play it

Requirements:
- Python 3.8+
- PyQt5
- ffmpeg & ffprobe on PATH (or selected in the GUI)
- Optional: NVIDIA (NVENC) / AMD (AMF) / Intel (QSV) hardware encoder
"""
import csv
import json
import math
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import traceback
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from PyQt5.QtCore import Qt, QThread, pyqtSignal
from PyQt5.QtGui import QPixmap
from PyQt5.QtWidgets import (
    QApplication, QButtonGroup, QCheckBox, QComboBox, QFileDialog, QGroupBox,
    QHBoxLayout, QLabel, QMainWindow, QMessageBox, QPlainTextEdit,
    QProgressBar, QPushButton, QRadioButton, QVBoxLayout, QWidget,
)

CONFIG_PATH = Path.home() / ".flac_to_mkv_config.json"
DEFAULT_OUTPUT_DIR = Path(r"D:\Video\目标文件夹") if os.name == "nt" else Path.home() / "Videos" / "mkv_output"
CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
SCALE_FILTER = "scale=w='min(3840,trunc(iw/2)*2)':h=-2"
MAX_LOG_BLOCKS = 5000

PROBE_TIMEOUT = 60
AUDIO_TIMEOUT = 1800
MUX_TIMEOUT = 900
ENCODE_TIMEOUT = 3600
REFERENCE_SECONDS = 4.0
PROBE_WORKERS = 8


def default_max_workers():
    """FLAC 编码是 CPU 密集且各文件独立，按核心数给一个保守的并行默认值"""
    cores = os.cpu_count() or 4
    return min(8, max(2, cores // 2))

AUDIO_EXTENSIONS = {
    "flac": [".flac"],
    "wav": [".wav", ".wave"],
    "mp3": [".mp3"],
    "m4a": [".m4a", ".aac"],
    "ogg": [".ogg", ".oga"],
    "wma": [".wma"],
    "opus": [".opus"],
    "aiff": [".aiff", ".aif"],
}

GPU_ENCODERS = {
    "cpu": {
        "h264": "libx264",
        "h265": "libx265",
        "presets": ["ultrafast", "superfast", "veryfast", "faster", "fast", "medium", "slow", "slower", "veryslow"],
        "option": "-preset",
    },
    "nvidia": {
        "h264": "h264_nvenc",
        "h265": "hevc_nvenc",
        "presets": ["p1", "p2", "p3", "p4", "p5", "p6", "p7"],
        "option": "-preset",
    },
    "amd": {
        "h264": "h264_amf",
        "h265": "hevc_amf",
        "presets": ["speed", "balanced", "quality"],
        "option": "-quality",
    },
    "intel": {
        "h264": "h264_qsv",
        "h265": "hevc_qsv",
        "presets": ["veryfast", "faster", "fast", "medium", "slow", "slower", "veryslow"],
        "option": "-preset",
    },
}
DEFAULT_PRESETS = {"cpu": "medium", "nvidia": "p4", "amd": "balanced", "intel": "medium"}
GPU_LABELS = {"cpu": "CPU", "nvidia": "NVIDIA", "amd": "AMD", "intel": "Intel"}


# -------------------------
# Utilities
# -------------------------
def which_bin(name: str):
    return shutil.which(name)


def resolve_bin(user_path: str, name: str):
    """配置里的路径仍然存在才用，否则回退到 PATH；都没有则返回 None"""
    if user_path and Path(user_path).is_file():
        return user_path
    return which_bin(name)


def load_config():
    if CONFIG_PATH.exists():
        try:
            return json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
        except Exception:
            return {}
    return {}


def save_config(cfg: dict):
    try:
        CONFIG_PATH.write_text(json.dumps(cfg, indent=2, ensure_ascii=False), encoding="utf-8")
    except OSError:
        pass


@dataclass
class ProcResult:
    returncode: int
    stdout: bytes = b""
    stderr: bytes = b""


def run_cmd(cmd, timeout=None):
    """Run a subprocess with captured output; never pops a console window on Windows."""
    try:
        p = subprocess.run(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            stdin=subprocess.DEVNULL,
            timeout=timeout,
            text=False,
            creationflags=CREATE_NO_WINDOW,
        )
        return ProcResult(p.returncode, p.stdout or b"", p.stderr or b"")
    except subprocess.TimeoutExpired as e:
        stdout = e.stdout or b""
        stderr = e.stderr or b""
        if isinstance(stdout, str):
            stdout = stdout.encode("utf-8", "ignore")
        if isinstance(stderr, str):
            stderr = stderr.encode("utf-8", "ignore")
        return ProcResult(-2, stdout, stderr + b"\n(command timed out)")
    except OSError as e:
        return ProcResult(-3, b"", str(e).encode("utf-8", "ignore"))


def error_text(res: ProcResult, limit=800):
    text = (res.stderr or b"").decode("utf-8", "ignore").strip()
    return text[:limit] if text else "(无 stderr 输出)"


def _int_or(value, default=0):
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _float_or(value, default=0.0):
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def ffprobe_audio_info(path: Path, ffprobe_bin=None):
    """一次 ffprobe 调用获取时长、是否有音频流、采样率、位深、编码器名称"""
    ffprobe = ffprobe_bin or which_bin("ffprobe") or "ffprobe"
    cmd = [
        ffprobe, "-v", "error",
        "-show_entries", "format=duration",
        "-show_streams",
        "-of", "json",
        str(path),
    ]
    res = run_cmd(cmd, timeout=PROBE_TIMEOUT)
    if res.returncode != 0 or not res.stdout:
        raise RuntimeError(f"ffprobe failed: {error_text(res, 200)}")

    data = json.loads(res.stdout.decode("utf-8", errors="ignore"))
    duration = _float_or(data.get("format", {}).get("duration"), 0.0)
    audio_stream = None
    for st in data.get("streams", []):
        if st.get("codec_type") == "audio":
            audio_stream = st
            break
    if audio_stream is None:
        return {"duration": duration, "has_audio": False}
    return {
        "duration": duration,
        "has_audio": True,
        "sample_rate": _int_or(audio_stream.get("sample_rate"), 0),
        "bits_per_sample": _int_or(
            audio_stream.get("bits_per_raw_sample") or audio_stream.get("bits_per_sample"), 0
        ),
        "codec_name": audio_stream.get("codec_name", ""),
        "channels": _int_or(audio_stream.get("channels"), 0),
    }


# -------------------------
# Encoder helpers
# -------------------------
def encoder_name(gpu_type, video_codec):
    cfg = GPU_ENCODERS.get(gpu_type, GPU_ENCODERS["cpu"])
    return cfg.get(video_codec) or cfg["h264"]


def video_encode_args(gpu_type, video_codec, preset):
    cfg = GPU_ENCODERS.get(gpu_type, GPU_ENCODERS["cpu"])
    args = ["-c:v", encoder_name(gpu_type, video_codec)]
    option = cfg.get("option")
    if option and preset:
        args += [option, preset]
    if gpu_type == "nvidia":
        args += ["-rc", "vbr", "-cq", "23" if video_codec == "h264" else "28", "-b:v", "0"]
    elif gpu_type == "amd":
        args += ["-usage", "transcoding"]
    elif gpu_type == "cpu":
        args += ["-crf", "18"]
    args += ["-pix_fmt", "yuv420p"]
    return args


def build_image_video_cmd(ffmpeg, image, output, duration, fps, gpu_type, video_codec, preset):
    return [
        ffmpeg, "-y", "-hide_banner", "-loglevel", "warning", "-nostdin",
        "-loop", "1", "-framerate", str(fps),
        "-i", str(image),
        "-vf", SCALE_FILTER,
        "-r", str(fps),
        "-t", f"{duration:.6f}",
    ] + video_encode_args(gpu_type, video_codec, preset) + [str(output)]


def probe_encoder(ffmpeg, gpu_type, video_codec):
    """真实试编码一次，确认硬件编码器在当前机器上真的可用"""
    preset = DEFAULT_PRESETS.get(gpu_type, "medium")
    cmd = [
        ffmpeg, "-hide_banner", "-loglevel", "error", "-nostdin",
        "-f", "lavfi", "-i", "color=c=black:s=320x240:r=10:d=0.2",
        "-r", "10",
    ] + video_encode_args(gpu_type, video_codec, preset) + ["-f", "null", "-"]
    return run_cmd(cmd, timeout=PROBE_TIMEOUT).returncode == 0


# -------------------------
# Worker
# -------------------------
class Worker(QThread):
    log = pyqtSignal(str)
    progress = pyqtSignal(int)
    done = pyqtSignal(object)

    def __init__(self, image_path, folder_path, output_dir, file_types,
                 ffmpeg_path=None, ffprobe_path=None, fps=24,
                 sample_rate=48000, bit_depth=24,
                 gpu_type="cpu", video_codec="h264", preset="medium",
                 auto_jpg_to_png_fallback=True, max_workers=None,
                 skip_existing=True):
        super().__init__()
        self.image_path = Path(image_path).resolve()
        self.folder_path = Path(folder_path).resolve()
        self.output_dir = Path(output_dir).resolve()
        self.ffmpeg = ffmpeg_path or which_bin("ffmpeg") or "ffmpeg"
        self.ffprobe = ffprobe_path or which_bin("ffprobe") or "ffprobe"
        self.fps = max(1, int(fps))
        self.sample_rate = int(sample_rate)
        self.bit_depth = bit_depth if bit_depth in (16, 24) else 24
        self.file_types = file_types
        self.gpu_type = gpu_type
        self.video_codec = video_codec
        # 预设必须在所选编码器的取值范围内，否则 ffmpeg 直接报错、整条流水线退化
        valid_presets = GPU_ENCODERS.get(gpu_type, GPU_ENCODERS["cpu"]).get("presets", [])
        self.preset = preset if preset in valid_presets else DEFAULT_PRESETS.get(
            gpu_type, DEFAULT_PRESETS["cpu"])
        self.auto_jpg_to_png_fallback = auto_jpg_to_png_fallback
        self.max_workers = max(1, int(max_workers or default_max_workers()))
        self.skip_existing = skip_existing

        self._temp_dir = None
        self._image_for_video = self.image_path
        self.reference_video = None
        self.long_reference = None

        self._stop_event = threading.Event()
        self._state_lock = threading.Lock()
        self._proc_lock = threading.Lock()
        self._procs = set()
        self._file_fractions = {}
        self._reserved_outputs = set()
        self._results = []
        self._cpu_fallback_logged = False
        self._last_progress = -1

    # ---------------- logging / progress ----------------
    def _log(self, s):
        self.log.emit(s)

    def _stopped(self):
        return self._stop_event.is_set()

    def _emit_progress(self, value):
        """只在百分比真正变化时发信号，避免高频进度写满事件队列"""
        value = max(0, min(100, int(value)))
        with self._state_lock:
            if value == self._last_progress:
                return
            self._last_progress = value
        self.progress.emit(value)

    def _set_fraction(self, idx, frac):
        with self._state_lock:
            if idx not in self._file_fractions:
                return
            self._file_fractions[idx] = max(0.0, min(1.0, frac))
            avg = sum(self._file_fractions.values()) / len(self._file_fractions)
        self._emit_progress(10 + int(avg * 90))

    def _announce_cpu_fallback(self, failed_gpu):
        with self._state_lock:
            if self._cpu_fallback_logged:
                return
            self._cpu_fallback_logged = True
        self._log(f"  {GPU_LABELS.get(failed_gpu, failed_gpu.upper())} 编码不可用，已自动回退到 CPU 编码")

    def _display(self, path):
        try:
            return str(path.relative_to(self.folder_path))
        except ValueError:
            return path.name

    # ---------------- cancel ----------------
    @staticmethod
    def _kill(proc):
        try:
            proc.kill()
        except OSError:
            pass

    def stop(self):
        self._stop_event.set()
        with self._proc_lock:
            procs = list(self._procs)
        for proc in procs:
            self._kill(proc)

    # ---------------- subprocess helpers ----------------
    def _run_ffmpeg_progress(self, cmd, duration, err_path, on_fraction=None,
                             timeout=ENCODE_TIMEOUT):
        """运行 ffmpeg 并按 -progress 的 out_time_us 回报细粒度进度，可随时中断"""
        full = cmd + ["-nostats", "-progress", "pipe:1"]
        rc = -1
        with open(err_path, "wb") as err_file:
            proc = subprocess.Popen(
                full, stdout=subprocess.PIPE, stderr=err_file,
                stdin=subprocess.DEVNULL, creationflags=CREATE_NO_WINDOW,
            )
            with self._proc_lock:
                self._procs.add(proc)
            timer = threading.Timer(timeout, self._kill, args=(proc,))
            timer.daemon = True
            timer.start()
            try:
                for raw in proc.stdout:
                    if self._stopped():
                        self._kill(proc)
                        break
                    line = raw.decode("utf-8", "ignore").strip()
                    if on_fraction and line.startswith("out_time_us="):
                        value = line.split("=", 1)[1]
                        if value.isdigit() and duration > 0:
                            on_fraction(min(0.99, int(value) / 1_000_000.0 / duration))
                rc = proc.wait()
            finally:
                timer.cancel()
                with self._proc_lock:
                    self._procs.discard(proc)
        try:
            stderr = Path(err_path).read_bytes()
        except OSError:
            stderr = b""
        return ProcResult(rc, b"", stderr)

    # ---------------- file discovery / naming ----------------
    def _get_audio_files(self):
        exts = set()
        for file_type in self.file_types:
            exts.update(AUDIO_EXTENSIONS.get(file_type, [f".{file_type}"]))
        # 只有输出目录位于输入目录内部时，才需要排除输出目录里的文件
        output_inside = self.folder_path in self.output_dir.parents
        root = str(self.folder_path)
        out_root = str(self.output_dir)
        files = []

        stack = [root]
        while stack:
            current = stack.pop()
            try:
                with os.scandir(current) as entries:
                    for entry in entries:
                        try:
                            if entry.is_dir(follow_symlinks=False):
                                if output_inside and os.path.normcase(entry.path) == os.path.normcase(out_root):
                                    continue
                                stack.append(entry.path)
                            elif entry.is_file(follow_symlinks=False):
                                if os.path.splitext(entry.name)[1].lower() in exts:
                                    files.append(Path(entry.path))
                        except OSError:
                            continue
            except OSError:
                continue
        return sorted(files)

    def _reserve_output(self, audio_file):
        """输出镜像输入的子目录结构；同名冲突时追加序号，避免互相覆盖"""
        try:
            rel = audio_file.relative_to(self.folder_path)
        except ValueError:
            rel = Path(audio_file.name)
        out_path = self.output_dir / rel.with_suffix(".mkv")

        with self._state_lock:
            if self.skip_existing and out_path.exists():
                return None
            candidate = out_path
            counter = 1
            while candidate in self._reserved_outputs:
                candidate = out_path.with_name(f"{out_path.stem} ({counter}){out_path.suffix}")
                counter += 1
            self._reserved_outputs.add(candidate)

        candidate.parent.mkdir(parents=True, exist_ok=True)
        return candidate

    # ---------------- audio / command builders ----------------
    def _audio_is_target(self, audio_file, info):
        return (
            audio_file.suffix.lower() == ".flac"
            and info.get("codec_name") == "flac"
            and info.get("sample_rate") == self.sample_rate
            and info.get("bits_per_sample") == self.bit_depth
        )

    def _audio_encode_args(self, info):
        source_bits = _int_or(info.get("bits_per_sample"), 0)
        if self.bit_depth <= 16 and source_bits > 16:
            filter_chain = (
                f"aresample={self.sample_rate}:out_sample_fmt=s16:dither_method=triangular_hp"
            )
            sample_fmt = "s16"
        else:
            filter_chain = f"aresample={self.sample_rate}"
            sample_fmt = "s32" if self.bit_depth >= 24 else "s16"
        return [
            "-af", filter_chain,
            "-c:a", "flac",
            "-sample_fmt", sample_fmt,
            "-bits_per_raw_sample", str(self.bit_depth),
            "-compression_level", "5",
        ]

    def _video_margin(self):
        """视频轨比音频略长，多出的部分由 -shortest 裁掉；
        有损源的解码时长可能大于容器时长，所以至少留 0.25s"""
        return max(2.0 / self.fps, 0.25)

    def _build_output_cmd(self, out_path, audio_file, info, video_duration, frames,
                          gpu_type=None, preset=None):
        """一条 ffmpeg 完成「视频轨 + 音频转码 + 封装」，不产生任何中间文件

        gpu_type 为 None：从整长基准视频 copy 视频轨；
        否则：用图片现场编码视频轨（基准视频不可用时的兜底）。
        """
        cmd = [self.ffmpeg, "-y", "-hide_banner", "-loglevel", "warning", "-nostdin"]
        if gpu_type is None:
            cmd += ["-i", str(self.long_reference)]
        else:
            cmd += ["-loop", "1", "-framerate", str(self.fps), "-i", str(self._image_for_video)]
        cmd += ["-i", str(audio_file), "-map", "0:v:0", "-map", "1:a:0"]

        if gpu_type is None:
            cmd += ["-c:v", "copy"]
        else:
            cmd += ["-vf", SCALE_FILTER, "-r", str(self.fps)]
            cmd += video_encode_args(gpu_type, self.video_codec, preset)

        cmd += ["-t", f"{video_duration:.6f}", "-frames:v", str(frames)]
        cmd += (["-c:a", "copy"] if self._audio_is_target(audio_file, info)
                else self._audio_encode_args(info))
        # 注意：这里不能加 -avoid_negative_ts，任何取值都会把基准视频自带的
        # 起始偏移保留下来，导致成品整体多出一段延迟
        cmd += [
            "-shortest",
            "-metadata", f"title={audio_file.stem}",
            "-disposition:a:0", "default",
            str(out_path),
        ]
        return cmd

    # ---------------- video ----------------
    def _encode_still(self, output_path, duration, err_path, on_fraction=None):
        attempts = [(self.gpu_type, self.preset)]
        if self.gpu_type != "cpu":
            attempts.append(("cpu", DEFAULT_PRESETS["cpu"]))

        last_error = ""
        for attempt, (gpu_type, preset) in enumerate(attempts):
            try:
                output_path.unlink()
            except OSError:
                pass
            cmd = build_image_video_cmd(
                self.ffmpeg, self._image_for_video, output_path,
                duration, self.fps, gpu_type, self.video_codec, preset,
            )
            res = self._run_ffmpeg_progress(cmd, duration, err_path, on_fraction)
            if res.returncode == 0 and output_path.exists() and output_path.stat().st_size > 0:
                if attempt > 0:
                    self._announce_cpu_fallback(attempts[0][0])
                return True, ""
            last_error = error_text(res)
            self._log(f"  编码失败（{encoder_name(gpu_type, self.video_codec)}）：{last_error}")
            if self._stopped():
                return False, "已取消"
        return False, last_error

    def _build_long_reference(self, target_duration):
        """把短基准视频 loop-copy 成覆盖最长音频的一条视频（纯拷贝，一次开销）

        之后每个文件都能在自己的命令里直接 copy 视频轨，
        不再需要中间 video.mp4 / audio.flac。
        """
        if self.reference_video is None:
            return None
        out = self._temp_dir / "reference_full.mp4"
        cmd = [
            self.ffmpeg, "-y", "-hide_banner", "-loglevel", "warning", "-nostdin",
            "-stream_loop", "-1", "-i", str(self.reference_video),
            "-t", f"{target_duration:.6f}",
            "-c", "copy",
            "-avoid_negative_ts", "1",
            str(out),
        ]
        started = time.time()
        res = run_cmd(cmd, timeout=MUX_TIMEOUT)
        if res.returncode != 0 or not out.exists() or out.stat().st_size == 0:
            self._log(f"  整长基准视频生成失败：{error_text(res, 300)}")
            try:
                out.unlink()
            except OSError:
                pass
            return None
        self._log(
            f"  整长基准视频：{target_duration:.0f}s / "
            f"{out.stat().st_size / 2 ** 20:.0f}MB，耗时 {time.time() - started:.2f}s"
        )
        return out

    # ---------------- per-file pipeline ----------------
    @staticmethod
    def _discard(path):
        try:
            path.unlink()
        except OSError:
            pass

    def _process_one_file(self, idx, audio_file, info):
        if self._stopped():
            return "cancelled", None, "已取消"

        source_label = self._display(audio_file)
        self._log(f"处理：{source_label}")
        try:
            out_mkv = self._reserve_output(audio_file)
            if out_mkv is None:
                self._log(f"  跳过（已存在）：{source_label}")
                self._set_fraction(idx, 1.0)
                return "skipped", None, "已存在"

            audio_duration = _float_or(info.get("duration"), 0.0)
            if audio_duration <= 0:
                return "failed", None, "无法获取音频时长"

            video_duration = audio_duration + self._video_margin()
            frames = max(1, math.ceil(video_duration * self.fps))
            log_path = self._temp_dir / f"job_{idx:05d}.log"

            # 一条命令搞定：优先从整长基准视频 copy 视频轨，
            # 基准不可用时退化为用图片现场编码视频轨
            attempts = []
            if self.long_reference is not None:
                attempts.append(None)
            if self.gpu_type != "cpu":
                attempts.append((self.gpu_type, self.preset))
            attempts.append(("cpu", DEFAULT_PRESETS["cpu"]))

            last_error = ""
            for attempt, video_mode in enumerate(attempts):
                if self._stopped():
                    self._discard(out_mkv)
                    return "cancelled", None, "已取消"

                if video_mode is None:
                    self._log("  单条命令：裁剪基准视频 + 转换音频 + 封装 ...")
                    cmd = self._build_output_cmd(
                        out_mkv, audio_file, info, video_duration, frames)
                else:
                    gpu_type, preset = video_mode
                    self._log(
                        f"  单条命令：编码视频轨（{encoder_name(gpu_type, self.video_codec)}）"
                        " + 转换音频 + 封装 ...")
                    cmd = self._build_output_cmd(
                        out_mkv, audio_file, info, video_duration, frames, gpu_type, preset)

                res = self._run_ffmpeg_progress(
                    cmd, video_duration, log_path,
                    lambda f, i=idx: self._set_fraction(i, 0.05 + 0.9 * f),
                )
                if res.returncode == 0 and out_mkv.exists() and out_mkv.stat().st_size > 0:
                    previous = attempts[attempt - 1] if attempt > 0 else None
                    if video_mode is not None and video_mode[0] == "cpu" \
                            and previous is not None and previous != video_mode:
                        self._announce_cpu_fallback(self.gpu_type)
                    self._set_fraction(idx, 1.0)
                    self._log(f"  ✓ 已生成：{self._display(out_mkv)}")
                    return "ok", out_mkv, ""

                last_error = error_text(res)
                self._discard(out_mkv)
                if self._stopped():
                    return "cancelled", None, "已取消"
                if video_mode is None:
                    # 整长基准视频不可用：本次改走现场编码，后续文件也直接跳过 copy 方案
                    self.long_reference = None
                    self.reference_video = None
                    self._log(f"  基准视频裁剪失败，改为现场编码视频轨：{last_error}")
                else:
                    self._log(f"  生成失败（{encoder_name(video_mode[0], self.video_codec)}）：{last_error}")

            return "failed", None, last_error

        except Exception as e:
            self._log(f"  {source_label} 异常: {e}")
            self._log(f"  {traceback.format_exc()[:500]}")
            return "failed", None, str(e)

    # ---------------- image prep ----------------
    def _prepare_image(self):
        image_path = self.image_path
        if not image_path.is_file():
            raise RuntimeError(f"图片不存在：{image_path}")

        suffix = image_path.suffix.lower()
        convert = suffix == ".webp" or (
            self.auto_jpg_to_png_fallback and suffix in {".jpg", ".jpeg"}
        )
        if not convert:
            return image_path

        temp_png = self._temp_dir / "image_converted.png"
        cmd = [
            self.ffmpeg, "-y", "-hide_banner", "-loglevel", "warning", "-nostdin",
            "-i", str(image_path),
            "-frames:v", "1",
            str(temp_png),
        ]
        self._log(f"=== 阶段 1.5/4: 转换 {suffix.upper()} -> PNG ===")
        res = run_cmd(cmd, timeout=AUDIO_TIMEOUT)
        if res.returncode == 0 and temp_png.exists():
            self._log("  转换成功")
            return temp_png
        self._log(f"  转换失败，使用原始图片：{error_text(res, 300)}")
        return image_path

    # ---------------- scan / orchestration ----------------
    def _execute(self):
        files = self._get_audio_files()
        if not files:
            self._log("未找到支持的音频文件（请检查所选文件类型和文件夹路径）。")
            return self._empty_summary()

        self.output_dir.mkdir(parents=True, exist_ok=True)
        total = len(files)
        self._temp_dir = Path(tempfile.mkdtemp(prefix="flac2mkv_"))

        # ==== Phase 1: 扫描（并行 ffprobe） ====
        scan_started = time.time()
        self._log(f"=== 阶段 1/4: 扫描音频文件信息（{min(PROBE_WORKERS, total)} 路并行） ===")
        probed = {}
        finished = 0
        with ThreadPoolExecutor(max_workers=min(PROBE_WORKERS, total)) as executor:
            futures = {
                executor.submit(ffprobe_audio_info, path, self.ffprobe): (i, path)
                for i, path in enumerate(files)
            }
            for future in as_completed(futures):
                i, path = futures[future]
                if not future.cancelled():
                    try:
                        probed[i] = future.result()
                    except Exception as e:
                        self._log(f"  读取失败：{self._display(path)} - {e}")
                finished += 1
                self._emit_progress(5 * finished // total)
                if self._stopped():
                    for pending in futures:
                        pending.cancel()

        audio_infos = []
        for i, path in enumerate(files):
            info = probed.get(i)
            if not info:
                continue
            if info.get("has_audio") and info.get("duration", 0) > 0:
                audio_infos.append((path, info))
            else:
                self._log(f"  跳过（无音频或时长为 0）：{self._display(path)}")

        scan_seconds = time.time() - scan_started
        self._log(f"  有效音频: {len(audio_infos)}/{total}，扫描耗时 {scan_seconds:.2f}s")
        if not audio_infos:
            self._log("没有有效的音频文件。")
            return self._empty_summary(total)
        if self._stopped():
            return self._empty_summary(total, cancelled=True)

        # ==== Phase 1.5: 图片 ====
        self._image_for_video = self._prepare_image()
        self._emit_progress(8)

        # ==== Phase 2: 短基准视频 ====
        ref_started = time.time()
        self._log(f"=== 阶段 2/4: 生成基准视频（{REFERENCE_SECONDS:.0f}s，用于循环裁剪） ===")
        self._log(f"  编码器: {encoder_name(self.gpu_type, self.video_codec)}, 预设: {self.preset}")
        reference = self._temp_dir / "reference.mp4"
        ok, err = self._encode_still(reference, REFERENCE_SECONDS, self._temp_dir / "reference.log")
        if ok:
            self.reference_video = reference
            self._log(f"  基准视频生成成功（{time.time() - ref_started:.2f}s）")
        else:
            self.reference_video = None
            self._log(f"  基准视频生成失败，改为逐文件编码（{err}）")
        # ==== Phase 2.5: 整长基准视频 ====
        max_duration = max(_float_or(info.get("duration"), 0.0) for _, info in audio_infos)
        if self.reference_video is not None:
            self._log("=== 阶段 2.5/4: 生成整长基准视频（纯拷贝，供所有文件裁剪视频轨） ===")
            self.long_reference = self._build_long_reference(
                max_duration + self._video_margin() + 1.0)
        self._emit_progress(10)

        if self._stopped():
            return self._empty_summary(total, cancelled=True)

        # ==== Phase 3: 并发处理 ====
        mode_label = "单条命令（视频 copy + 音频转码 + 封装）" if self.long_reference is not None \
            else "单条命令（视频现场编码 + 音频转码 + 封装）"
        self._log(f"=== 阶段 3/4: 处理文件（{self.max_workers} 路并发，{mode_label}） ===")
        self._file_fractions = {i: 0.0 for i in range(len(audio_infos))}

        summary = self._empty_summary(total)
        process_started = time.time()
        with ThreadPoolExecutor(max_workers=self.max_workers) as executor:
            futures = {
                executor.submit(self._process_one_file, i, path, info): (i, path)
                for i, (path, info) in enumerate(audio_infos)
            }
            try:
                for future in as_completed(futures):
                    idx, path = futures[future]
                    self._set_fraction(idx, 1.0)
                    if future.cancelled():
                        continue
                    try:
                        status, out_path, detail = future.result()
                    except Exception as e:
                        status, out_path, detail = "failed", None, f"线程异常: {e}"

                    if status == "ok":
                        summary["ok"] += 1
                    elif status == "skipped":
                        summary["skipped"] += 1
                    elif status == "cancelled":
                        summary["cancelled"] = True
                    else:
                        summary["failed"] += 1
                        summary["failures"].append(f"{self._display(path)}: {detail}")

                    if status != "cancelled":
                        self._record_result(self._display(path), status, out_path, detail)

                    if self._stopped():
                        summary["cancelled"] = True
                        for pending in futures:
                            pending.cancel()
            except Exception as e:
                self._log(f"处理线程异常：{e}")
                self._log(traceback.format_exc()[:800])
                for pending in futures:
                    pending.cancel()

        self._log(f"  处理耗时 {time.time() - process_started:.2f}s")
        if summary["failures"]:
            self._log("失败明细：")
            for item in summary["failures"]:
                self._log(f"  - {item}")
        return summary

    def _record_result(self, source, status, out_path, detail):
        with self._state_lock:
            self._results.append({
                "source": source,
                "status": status,
                "output": str(out_path) if out_path else "",
                "detail": detail,
            })

    @staticmethod
    def _empty_summary(total=0, cancelled=False):
        return {
            "ok": 0, "skipped": 0, "failed": 0, "total": total,
            "cancelled": cancelled, "failures": [], "report": "",
        }

    def _write_report(self):
        with self._state_lock:
            rows = list(self._results)
        if not rows:
            return None
        path = self.output_dir / f"flac2mkv_report_{datetime.now():%Y%m%d_%H%M%S}.csv"
        try:
            with open(path, "w", newline="", encoding="utf-8-sig") as handle:
                writer = csv.writer(handle)
                writer.writerow(["source", "status", "output", "detail"])
                for row in rows:
                    writer.writerow([row["source"], row["status"], row["output"], row["detail"]])
            return path
        except OSError as e:
            self._log(f"  报告写入失败：{e}")
            return None

    def _cleanup(self):
        if self._temp_dir and self._temp_dir.exists():
            shutil.rmtree(self._temp_dir, ignore_errors=True)
        self._temp_dir = None

    def run(self):
        started = time.time()
        summary = self._empty_summary()
        try:
            summary = self._execute()
        except Exception as e:
            self._log(f"发生未预期异常：{e}")
            self._log(traceback.format_exc()[:2000])
        finally:
            self._cleanup()
            elapsed = time.time() - started
            report = self._write_report()
            if self._stopped():
                summary["cancelled"] = True
            summary["elapsed"] = elapsed
            summary["report"] = str(report) if report else ""
            self._log(
                f"\n总计 {summary['total']}：成功 {summary['ok']}，跳过 {summary['skipped']}，"
                f"失败 {summary['failed']}" + ("（已取消）" if summary["cancelled"] else "")
                + f"，耗时 {elapsed:.1f}s"
            )
            if report:
                self._log(f"  报告：{report}")
            self.done.emit(summary)


# -------------------------
# GPU probe thread
# -------------------------
class GpuProbe(QThread):
    result = pyqtSignal(dict)

    def __init__(self, ffmpeg_bin, parent=None):
        super().__init__(parent)
        self.ffmpeg_bin = ffmpeg_bin

    def run(self):
        caps = {}
        for gpu_type in ("cpu", "nvidia", "amd", "intel"):
            caps[gpu_type] = {}
            for codec in ("h264", "h265"):
                if self.isInterruptionRequested():
                    return
                caps[gpu_type][codec] = probe_encoder(self.ffmpeg_bin, gpu_type, codec)
        if not self.isInterruptionRequested():
            self.result.emit(caps)


# -------------------------
# GUI
# -------------------------
class MainWindow(QMainWindow):
    def __init__(self):
        super().__init__()
        self.setWindowTitle("音频(FLAC/WAV/MP3/M4A等) -> MKV (GPU加速版)")
        self.resize(920, 820)

        cfg = load_config()
        self.user_ffmpeg = cfg.get("ffmpeg_path", "") or ""
        self.user_ffprobe = cfg.get("ffprobe_path", "") or ""
        self.file_types = cfg.get("file_types", list(AUDIO_EXTENSIONS.keys()))
        self.gpu_type = cfg.get("gpu_type", "cpu")
        if self.gpu_type not in GPU_ENCODERS:
            self.gpu_type = "cpu"
        self.video_codec = cfg.get("video_codec", "h264")
        if self.video_codec not in ("h264", "h265"):
            self.video_codec = "h264"
        self.preset = cfg.get("preset", "")
        self.auto_jpg_to_png_fallback = cfg.get("auto_jpg_to_png_fallback", True)
        self.max_workers = _int_or(cfg.get("max_workers", default_max_workers()), default_max_workers())
        self.skip_existing = cfg.get("skip_existing", True)
        self.fps_value = _int_or(cfg.get("fps", 1), 1)
        self.sample_rate = _int_or(cfg.get("sample_rate", 48000), 48000)
        self.bit_depth = _int_or(cfg.get("bit_depth", 24), 24)

        self.image_path = ""
        self.folder_path = ""
        self.output_dir = cfg.get("output_dir") or str(DEFAULT_OUTPUT_DIR)
        self.gpu_capabilities = {}

        self.worker = None
        self.probe_thread = None

        self.init_ui()
        self.restore_state()
        self.start_gpu_probe()

    # ---------------- UI ----------------
    def init_ui(self):
        w = QWidget()
        self.setCentralWidget(w)
        v = QVBoxLayout(w)

        gb_ff = QGroupBox("FFmpeg / FFprobe (可选，设置会保存)")
        gff = QHBoxLayout()
        btn_ff = QPushButton("选择 ffmpeg")
        btn_ff.clicked.connect(self.choose_ffmpeg)
        self.lbl_ff = QLabel(self.user_ffmpeg or "(未指定，使用 PATH)")
        btn_fp = QPushButton("选择 ffprobe")
        btn_fp.clicked.connect(self.choose_ffprobe)
        self.lbl_fp = QLabel(self.user_ffprobe or "(未指定, 使用 PATH)")
        gff.addWidget(btn_ff)
        gff.addWidget(self.lbl_ff)
        gff.addSpacing(8)
        gff.addWidget(btn_fp)
        gff.addWidget(self.lbl_fp)
        gb_ff.setLayout(gff)
        v.addWidget(gb_ff)

        self.gpu_status_label = QLabel("正在检测 GPU 加速能力（试编码）...")
        v.addWidget(self.gpu_status_label)

        gb_video = QGroupBox("视频编码设置 (GPU加速)")
        gv = QVBoxLayout()

        h1 = QHBoxLayout()
        h1.addWidget(QLabel("GPU加速类型:"))
        self.gpu_button_group = QButtonGroup()
        self.gpu_radios = {}
        for gpu_type, label in (
            ("cpu", "CPU (软件编码)"), ("nvidia", "NVIDIA GPU"),
            ("amd", "AMD GPU"), ("intel", "Intel GPU"),
        ):
            radio = QRadioButton(label)
            self.gpu_button_group.addButton(radio)
            radio.toggled.connect(lambda checked, g=gpu_type: checked and self.on_gpu_type_changed(g))
            self.gpu_radios[gpu_type] = radio
            h1.addWidget(radio)
        h1.addStretch()
        gv.addLayout(h1)

        h2 = QHBoxLayout()
        h2.addWidget(QLabel("视频编码:"))
        self.video_codec_combo = QComboBox()
        self.video_codec_combo.addItems(["h264", "h265"])
        self.video_codec_combo.currentTextChanged.connect(self.on_video_codec_changed)
        h2.addWidget(self.video_codec_combo)

        h2.addSpacing(20)
        h2.addWidget(QLabel("预设:"))
        self.preset_combo = QComboBox()
        h2.addWidget(self.preset_combo)
        h2.addStretch()
        gv.addLayout(h2)

        h3 = QHBoxLayout()
        h3.addWidget(QLabel("视频帧率:"))
        self.fps_combo = QComboBox()
        self.fps_combo.addItems(["1", "5", "10", "15", "24", "25", "30", "50", "60"])
        h3.addWidget(self.fps_combo)
        h3.addSpacing(20)
        h3.addWidget(QLabel("并行任务数:"))
        self.workers_combo = QComboBox()
        self.workers_combo.addItems([str(n) for n in (1, 2, 3, 4, 6, 8, 10, 12, 16)])
        h3.addWidget(self.workers_combo)
        h3.addStretch()
        gv.addLayout(h3)

        gb_video.setLayout(gv)
        v.addWidget(gb_video)

        gb_audio = QGroupBox("音频设置")
        ga = QVBoxLayout()
        h_audio_top = QHBoxLayout()
        h_audio_top.addWidget(QLabel("采样率:"))
        self.sample_rate_combo = QComboBox()
        self.sample_rate_combo.addItems(["44100", "48000", "96000", "192000"])
        h_audio_top.addWidget(self.sample_rate_combo)
        h_audio_top.addSpacing(20)
        h_audio_top.addWidget(QLabel("位深度:"))
        self.bit_depth_combo = QComboBox()
        self.bit_depth_combo.addItems(["16", "24"])
        self.bit_depth_combo.setToolTip("FLAC 最大 24 bit")
        h_audio_top.addWidget(self.bit_depth_combo)
        h_audio_top.addStretch()
        ga.addLayout(h_audio_top)

        h_types = QHBoxLayout()
        h_types.addWidget(QLabel("处理文件类型:"))
        self.audio_type_checks = {}
        for key in AUDIO_EXTENSIONS:
            cb = QCheckBox(key.upper())
            h_types.addWidget(cb)
            self.audio_type_checks[key] = cb
        h_types.addStretch()
        ga.addLayout(h_types)
        gb_audio.setLayout(ga)
        v.addWidget(gb_audio)

        gb_img = QGroupBox("1) 选择图片（用于所有视频）")
        gli = QHBoxLayout()
        btn_img = QPushButton("选择图片")
        btn_img.clicked.connect(self.choose_image)
        self.lbl_img = QLabel("未选择")
        gli.addWidget(btn_img)
        gli.addWidget(self.lbl_img)
        gli.addStretch()
        gb_img.setLayout(gli)
        v.addWidget(gb_img)

        self.jpg_fallback_check = QCheckBox("JPG 先转 PNG 再编码（兼容性更好）")
        v.addWidget(self.jpg_fallback_check)

        self.preview = QLabel()
        self.preview.setFixedSize(360, 220)
        self.preview.setStyleSheet("border:1px solid #ccc;")
        v.addWidget(self.preview)

        gb_folder = QGroupBox("2) 选择包含音频文件的文件夹（递归搜索）")
        glf = QHBoxLayout()
        btn_folder = QPushButton("选择文件夹")
        btn_folder.clicked.connect(self.choose_folder)
        self.lbl_folder = QLabel("未选择")
        glf.addWidget(btn_folder)
        glf.addWidget(self.lbl_folder)
        glf.addStretch()
        gb_folder.setLayout(glf)
        v.addWidget(gb_folder)

        gb_out = QGroupBox("3) 输出目录（保持子目录结构）")
        glo = QHBoxLayout()
        btn_out = QPushButton("选择输出目录")
        btn_out.clicked.connect(self.choose_output)
        self.lbl_out = QLabel(self.output_dir)
        glo.addWidget(btn_out)
        glo.addWidget(self.lbl_out)
        glo.addStretch()
        gb_out.setLayout(glo)
        v.addWidget(gb_out)

        hstart = QHBoxLayout()
        self.btn_start = QPushButton("开始批量生成 MKV (GPU加速)")
        self.btn_start.clicked.connect(self.start)
        self.btn_stop = QPushButton("取消")
        self.btn_stop.setEnabled(False)
        self.btn_stop.clicked.connect(self.stop)
        self.progress = QProgressBar()
        self.progress.setValue(0)
        hstart.addWidget(self.btn_start)
        hstart.addWidget(self.btn_stop)
        hstart.addWidget(self.progress)
        v.addLayout(hstart)

        self.skip_check = QCheckBox("跳过输出目录中已存在的 MKV")
        v.addWidget(self.skip_check)

        self.logbox = QPlainTextEdit()
        self.logbox.setReadOnly(True)
        self.logbox.setMaximumBlockCount(MAX_LOG_BLOCKS)
        v.addWidget(self.logbox)

    def restore_state(self):
        if self.bit_depth not in (16, 24):
            self.bit_depth = 24
        if self.sample_rate not in (44100, 48000, 96000, 192000):
            self.sample_rate = 48000

        self.video_codec_combo.setCurrentText(self.video_codec)
        self.fps_combo.setCurrentText(str(self.fps_value))
        if self.fps_combo.currentText() != str(self.fps_value):
            self.fps_combo.setCurrentText("1")
        self.sample_rate_combo.setCurrentText(str(self.sample_rate))
        self.bit_depth_combo.setCurrentText(str(self.bit_depth))
        self.workers_combo.setCurrentText(str(self.max_workers))
        self.skip_check.setChecked(bool(self.skip_existing))
        self.jpg_fallback_check.setChecked(bool(self.auto_jpg_to_png_fallback))
        for key, cb in self.audio_type_checks.items():
            cb.setChecked(key in self.file_types)
        self.lbl_out.setText(self.output_dir)

        radio = self.gpu_radios.get(self.gpu_type, self.gpu_radios["cpu"])
        radio.setChecked(True)
        self.on_gpu_type_changed(self.gpu_type)
        presets = [self.preset_combo.itemText(i) for i in range(self.preset_combo.count())]
        if self.preset and self.preset in presets:
            self.preset_combo.setCurrentText(self.preset)

    # ---------------- GPU probing ----------------
    def start_gpu_probe(self):
        if self.probe_thread is not None and self.probe_thread.isRunning():
            return
        ffmpeg_bin = resolve_bin(self.user_ffmpeg, "ffmpeg")
        if not ffmpeg_bin:
            self.gpu_status_label.setText("未找到 ffmpeg，无法检测 GPU 加速能力")
            return
        self.gpu_status_label.setText("正在检测 GPU 加速能力（试编码）...")
        self.probe_thread = GpuProbe(ffmpeg_bin, self)
        self.probe_thread.result.connect(self.apply_capabilities)
        self.probe_thread.start()

    def apply_capabilities(self, caps):
        self.gpu_capabilities = caps
        available = [
            gpu_type.upper()
            for gpu_type in ("nvidia", "amd", "intel")
            if any(caps.get(gpu_type, {}).values())
        ]
        if available:
            self.gpu_status_label.setText("可用硬件编码: " + "、".join(available))
        else:
            self.gpu_status_label.setText("未检测到可用的硬件编码器（将使用 CPU 编码）")

        for gpu_type, radio in self.gpu_radios.items():
            supported = True if gpu_type == "cpu" else any(caps.get(gpu_type, {}).values())
            radio.setEnabled(supported)
            radio.setToolTip("" if supported else "未检测到可用的硬件编码器")

        if not self._gpu_works(self.gpu_type):
            fallback = "cpu"
            for gpu_type in ("nvidia", "amd", "intel"):
                if any(caps.get(gpu_type, {}).values()):
                    fallback = gpu_type
                    break
            if fallback != self.gpu_type:
                self.log(
                    f"当前选择的 {GPU_LABELS.get(self.gpu_type, self.gpu_type)} 不可用，"
                    f"切换到 {GPU_LABELS[fallback]}"
                )
            self.gpu_radios[fallback].setChecked(True)
            self.on_gpu_type_changed(fallback)
            if fallback != "cpu" and not caps.get(fallback, {}).get(self.video_codec):
                for alt in ("h264", "h265"):
                    if caps.get(fallback, {}).get(alt):
                        self.video_codec_combo.setCurrentText(alt)
                        break

    def _gpu_works(self, gpu_type):
        if gpu_type == "cpu":
            return True
        return bool(self.gpu_capabilities.get(gpu_type, {}).get(self.video_codec))

    def on_gpu_type_changed(self, gpu_type):
        self.gpu_type = gpu_type
        cfg = GPU_ENCODERS.get(gpu_type, GPU_ENCODERS["cpu"])
        current = self.preset_combo.currentText()
        self.preset_combo.blockSignals(True)
        self.preset_combo.clear()
        self.preset_combo.addItems(cfg["presets"])
        preferred = current if current in cfg["presets"] else DEFAULT_PRESETS.get(gpu_type, cfg["presets"][0])
        self.preset_combo.setCurrentText(preferred)
        self.preset_combo.blockSignals(False)
        self.preset = preferred

    def on_video_codec_changed(self, codec):
        self.video_codec = codec
        if self.gpu_capabilities and not self._gpu_works(self.gpu_type):
            self.log(f"{GPU_LABELS.get(self.gpu_type, self.gpu_type)} 不支持 {codec.upper()}，已切换到 CPU 编码")
            self.gpu_radios["cpu"].setChecked(True)

    # ---------------- helpers ----------------
    def log(self, s: str):
        self.logbox.appendPlainText(s)

    def get_selected_file_types(self):
        return [key for key, cb in self.audio_type_checks.items() if cb.isChecked()]

    def choose_ffmpeg(self):
        f, _ = QFileDialog.getOpenFileName(self, "选择 ffmpeg 可执行文件", "", "Executables (*.exe);;All files (*)")
        if f:
            self.user_ffmpeg = str(Path(f).resolve())
            cfg = load_config()
            cfg["ffmpeg_path"] = self.user_ffmpeg
            save_config(cfg)
            self.lbl_ff.setText(self.user_ffmpeg)
            self.log(f"已指定 ffmpeg: {self.user_ffmpeg}")
            self.start_gpu_probe()

    def choose_ffprobe(self):
        f, _ = QFileDialog.getOpenFileName(self, "选择 ffprobe 可执行文件", "", "Executables (*.exe);;All files (*)")
        if f:
            self.user_ffprobe = str(Path(f).resolve())
            cfg = load_config()
            cfg["ffprobe_path"] = self.user_ffprobe
            save_config(cfg)
            self.lbl_fp.setText(self.user_ffprobe)
            self.log(f"已指定 ffprobe: {self.user_ffprobe}")

    def choose_image(self):
        f, _ = QFileDialog.getOpenFileName(self, "选择图片", "", "图片 (*.png *.jpg *.jpeg *.bmp *.webp)")
        if not f:
            return
        self.image_path = str(Path(f).resolve())
        self.lbl_img.setText(Path(self.image_path).name)
        if not self.folder_path:
            self.folder_path = str(Path(self.image_path).parent)
            self.lbl_folder.setText(self.folder_path)
        pix = QPixmap(self.image_path)
        if not pix.isNull():
            pix = pix.scaled(self.preview.size(), Qt.KeepAspectRatio, Qt.SmoothTransformation)
            self.preview.setPixmap(pix)

    def choose_folder(self):
        d = QFileDialog.getExistingDirectory(self, "选择包含音频文件的文件夹")
        if d:
            self.folder_path = str(Path(d).resolve())
            self.lbl_folder.setText(self.folder_path)

    def choose_output(self):
        d = QFileDialog.getExistingDirectory(self, "选择输出目录")
        if d:
            self.output_dir = str(Path(d).resolve())
            self.lbl_out.setText(self.output_dir)

    # ---------------- run ----------------
    def start(self):
        if self.worker is not None and self.worker.isRunning():
            return
        if not self.image_path:
            QMessageBox.warning(self, "提示", "请先选择一张图片")
            return
        if not self.folder_path:
            QMessageBox.warning(self, "提示", "请先选择包含音频文件的文件夹")
            return
        file_types = self.get_selected_file_types()
        if not file_types:
            QMessageBox.warning(self, "提示", "请至少选择一种音频文件类型")
            return

        if not self.output_dir:
            self.output_dir = str(DEFAULT_OUTPUT_DIR)
        Path(self.output_dir).mkdir(parents=True, exist_ok=True)
        self.lbl_out.setText(self.output_dir)

        ffmpeg_bin = resolve_bin(self.user_ffmpeg, "ffmpeg")
        ffprobe_bin = resolve_bin(self.user_ffprobe, "ffprobe")
        if not ffmpeg_bin or not ffprobe_bin:
            QMessageBox.warning(self, "提示", "未找到 ffmpeg/ffprobe。请指定可执行文件或确保已安装并在 PATH 中。")
            return

        self.preset = self.preset_combo.currentText()
        cfg = load_config()
        cfg.update({
            "file_types": file_types,
            "gpu_type": self.gpu_type,
            "video_codec": self.video_codec,
            "preset": self.preset,
            "auto_jpg_to_png_fallback": self.jpg_fallback_check.isChecked(),
            "max_workers": _int_or(self.workers_combo.currentText(), default_max_workers()),
            "fps": _int_or(self.fps_combo.currentText(), 1),
            "sample_rate": _int_or(self.sample_rate_combo.currentText(), 48000),
            "bit_depth": _int_or(self.bit_depth_combo.currentText(), 24),
            "output_dir": self.output_dir,
            "skip_existing": self.skip_check.isChecked(),
        })
        save_config(cfg)

        self.log("-" * 60)
        self.log(f"开始处理 {len(file_types)} 类文件，输出到 {self.output_dir}")
        self.log(
            f"GPU: {GPU_LABELS.get(self.gpu_type, self.gpu_type)}，编码: {self.video_codec.upper()}，"
            f"预设: {self.preset}，并行: {self.workers_combo.currentText()}，"
            f"采样率: {self.sample_rate_combo.currentText()}Hz，位深: {self.bit_depth_combo.currentText()}bit，"
            f"帧率: {self.fps_combo.currentText()}fps"
        )

        self.progress.setValue(0)
        self.btn_start.setEnabled(False)
        self.btn_stop.setEnabled(True)

        self.worker = Worker(
            self.image_path,
            self.folder_path,
            self.output_dir,
            file_types,
            ffmpeg_path=ffmpeg_bin,
            ffprobe_path=ffprobe_bin,
            fps=_int_or(self.fps_combo.currentText(), 1),
            sample_rate=_int_or(self.sample_rate_combo.currentText(), 48000),
            bit_depth=_int_or(self.bit_depth_combo.currentText(), 24),
            gpu_type=self.gpu_type,
            video_codec=self.video_codec,
            preset=self.preset,
            auto_jpg_to_png_fallback=self.jpg_fallback_check.isChecked(),
            max_workers=_int_or(self.workers_combo.currentText(), default_max_workers()),
            skip_existing=self.skip_check.isChecked(),
        )
        self.worker.log.connect(self.log)
        self.worker.progress.connect(self.progress.setValue)
        self.worker.done.connect(self.on_finished)
        self.worker.start()

    def stop(self):
        if self.worker is not None and self.worker.isRunning():
            self.btn_stop.setEnabled(False)
            self.log("正在取消，等待当前任务退出...")
            self.worker.stop()

    def on_finished(self, summary):
        self.btn_start.setEnabled(True)
        self.btn_stop.setEnabled(False)
        if not summary.get("cancelled"):
            self.progress.setValue(100)
        self.worker = None

        message = (
            f"总计 {summary['total']}：成功 {summary['ok']}，"
            f"跳过 {summary['skipped']}，失败 {summary['failed']}"
        )
        if summary.get("cancelled"):
            message += "\n\n已取消，部分文件未处理。"
        if summary.get("report"):
            message += f"\n\n报告：{summary['report']}"
        QMessageBox.information(self, "完成", message)

    def closeEvent(self, event):
        if self.worker is not None and self.worker.isRunning():
            answer = QMessageBox.question(
                self, "确认退出", "任务仍在运行，确定要取消并退出吗？",
                QMessageBox.Yes | QMessageBox.No, QMessageBox.No,
            )
            if answer != QMessageBox.Yes:
                event.ignore()
                return
            self.worker.stop()
            self.worker.wait(5000)
        if self.probe_thread is not None and self.probe_thread.isRunning():
            self.probe_thread.requestInterruption()
            self.probe_thread.wait(3000)
        event.accept()


def main():
    app = QApplication(sys.argv)
    window = MainWindow()
    window.show()
    sys.exit(app.exec_())


if __name__ == "__main__":
    main()
