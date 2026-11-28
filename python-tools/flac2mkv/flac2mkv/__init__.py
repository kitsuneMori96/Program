"""flac2mkv — 单张图片 + 音频文件夹 -> MKV

GUI 工具：每个音频文件由一条 ffmpeg 命令直接产出 .mkv：
  视频轨从整长基准视频中流复制（基准不可用时退回图片实时编码），
  音频重采样/编码为 FLAC（已是目标格式则直接复制），matroska 封装。
  短基准视频先一次性编码（GPU 加速、CPU 回退），再整长循环复制，
  因此不产生任何逐文件中间文件。
  音频轨 disposition 设为 default，播放器会自动播放。

依赖：
- Python 3.8+
- PyQt5
- ffmpeg & ffprobe 在 PATH 中（或 GUI 内指定）
- 可选：NVIDIA (NVENC) / AMD (AMF) / Intel (QSV) 硬件编码器
"""
from .gpu_probe import GpuProbe
from .mediainfo import ffprobe_audio_info
from .worker import Worker

__version__ = "2.0.0"

__all__ = ["Worker", "GpuProbe", "ffprobe_audio_info", "__version__"]
