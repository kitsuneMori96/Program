"""ffprobe 封装：一次调用拿到音频流的关键信息"""
import json
from pathlib import Path

from .constants import PROBE_TIMEOUT
from .proc import _float_or, _int_or, error_text, run_cmd, which_bin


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
