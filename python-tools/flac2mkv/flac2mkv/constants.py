"""全局常量：编码器表、超时、扩展名映射等"""
import os
import subprocess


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
