"""编码器命令构造与真实可用性探测"""
from .constants import DEFAULT_PRESETS, GPU_ENCODERS, PROBE_TIMEOUT, SCALE_FILTER
from .proc import run_cmd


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
