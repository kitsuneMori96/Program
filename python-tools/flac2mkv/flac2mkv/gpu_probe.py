"""后台探测各厂商硬件编码器是否真实可用"""
from PyQt5.QtCore import QThread, pyqtSignal

from .encoders import probe_encoder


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
