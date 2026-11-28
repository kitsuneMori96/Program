"""配置文件读写与默认输出目录"""
import json
import os
from pathlib import Path


CONFIG_PATH = Path.home() / ".flac_to_mkv_config.json"
DEFAULT_OUTPUT_DIR = Path(r"D:\Video\目标文件夹") if os.name == "nt" else Path.home() / "Videos" / "mkv_output"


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
