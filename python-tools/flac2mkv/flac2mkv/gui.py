"""PyQt5 主窗口"""
import sys
from pathlib import Path

from PyQt5.QtCore import Qt
from PyQt5.QtGui import QPixmap
from PyQt5.QtWidgets import (
    QApplication, QButtonGroup, QCheckBox, QComboBox, QFileDialog, QGroupBox,
    QHBoxLayout, QLabel, QMainWindow, QMessageBox, QPlainTextEdit,
    QProgressBar, QPushButton, QRadioButton, QVBoxLayout, QWidget,
)

from .config import DEFAULT_OUTPUT_DIR, load_config, save_config
from .constants import (
    AUDIO_EXTENSIONS, DEFAULT_PRESETS, GPU_ENCODERS, GPU_LABELS, MAX_LOG_BLOCKS,
    default_max_workers,
)
from .gpu_probe import GpuProbe
from .proc import _int_or, resolve_bin
from .worker import Worker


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
