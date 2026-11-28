#!/usr/bin/env python3
"""启动 GUI：双击 run.bat，或 python main.py"""
import sys
import traceback


def _show_error(title, message):
    try:
        import ctypes
        ctypes.windll.user32.MessageBoxW(0, message, title, 0x10)
    except Exception:
        print(message)


def main():
    try:
        from flac2mkv.gui import main as gui_main
    except ModuleNotFoundError as exc:
        if exc.name and exc.name.startswith("PyQt5"):
            _show_error(
                "flac2mkv 启动失败",
                "当前 Python 未安装 PyQt5。\n\n"
                f"解释器：{sys.executable}\n\n"
                "请改用 run.bat 启动，或执行：\n"
                f'"{sys.executable}" -m pip install PyQt5',
            )
        else:
            _show_error("flac2mkv 启动失败", traceback.format_exc())
        sys.exit(1)
    gui_main()


if __name__ == "__main__":
    main()
