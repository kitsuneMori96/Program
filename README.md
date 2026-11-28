# Program

个人脚本与实验代码集合。可运行工具集中在 `python-tools/`，C++ 练习源码在 `cpp/`，历史备份与一次性数据在 `archive/`。

## 目录结构

```
python-tools/
  flac2mkv-gui/    FLAC/WAV + 封面图 → MKV 的 PyQt5 GUI（单文件实现）
  flac2mkv/        同一工具的模块化重构版（main.py + flac2mkv 包）
  spiders/         图片/音乐站点爬虫（khiscrape、yande/re 图站）
  music-rename/    按日文曲目表批量重命名音乐文件（单碟 / 多碟）
  mathvision/      Streamlit 数学公式 OCR 与 3D 可视化 Web 应用
  misc/            通用批量重命名、Qoder 会话迁移等小工具
  basics/          Python 练习与算法片段
cpp/                C++ 练习源码
scripts/            git-watch.ps1（监控 python-tools 变更并自动提交）
archive/            旧版本备份（原版脚本）与一次性数据，仅供参考
```

## 常用工具

### flac2mkv-gui

把无损音频和一张封面图合成为带长静帧画面的 MKV。依赖 `ffmpeg`/`ffprobe` 在 `PATH` 中，优先使用 NVENC/AMF/QSV，失败自动回退 CPU 编码。

```
python flac_and_wav_to_mkv_with_gpu.py
```

PyInstaller 打包需在本目录执行：`pyinstaller flac_and_wav_to_mkv_with_gpu.spec`。

`flac2mkv/` 是同一功能的模块化版本，用 `run.bat` 启动（要求 Python 3.11 + PyQt5）。

### spiders

```
pip install -r requirements.txt
python khiscrape.py        # Khinsider 音乐下载
python yande_spider.py     # 通用图站爬虫（断点续传）
python spider_1.jpg.py     # 同上，类封装版
python spider1.jpg.py      # 早期独立版
```

进度文件 `.spider_config` / `.yande_resume.json` 与脚本同目录，请在 `spiders/` 下运行。

### music-rename

```
python 单碟音乐英文名到日文映射.py [目录]
python 多碟音乐英文名到日文映射.py
```

默认处理脚本所在目录，按序号映射日文曲名。

### mathvision

Streamlit 应用，安装 `mathvision/requirements.txt` 后运行 `streamlit run mathvision/app.py`。

## 说明

- 根目录 `.vscode/` 为全仓库唯一的 IDE 配置（C++ 调试路径指向本机 MinGW，换机需自行修改）。
- 构建产物、`__pycache__`、虚拟环境、C++ 可执行文件均已被 `.gitignore` 排除。
- `archive/` 中的文件不再维护，保留仅为追溯历史。