"""批量转换工作线程：扫描 -> 基准视频 -> 单条 ffmpeg 命令逐文件出 MKV"""
import csv
import math
import os
import shutil
import subprocess
import tempfile
import threading
import time
import traceback
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime
from pathlib import Path

from PyQt5.QtCore import QThread, pyqtSignal

from .constants import (
    AUDIO_EXTENSIONS, AUDIO_TIMEOUT, CREATE_NO_WINDOW, DEFAULT_PRESETS,
    ENCODE_TIMEOUT, GPU_ENCODERS, GPU_LABELS, MUX_TIMEOUT, PROBE_WORKERS,
    REFERENCE_SECONDS, SCALE_FILTER, default_max_workers,
)
from .encoders import build_image_video_cmd, encoder_name, video_encode_args
from .mediainfo import ffprobe_audio_info
from .proc import ProcResult, _float_or, _int_or, error_text, run_cmd, which_bin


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
