#!/usr/bin/env python3
"""
把两个「无工作区」会话迁移到 Qoder Desktop 的 qoder通用工作区。

非官方做法：直接修改本机会话库。运行前必须完全退出 Qoder。
会自动备份数据库和会话文件，失败可用 --rollback 回滚。

用法:
    python qoder_move_sessions_to_workspace.py            # 执行迁移
    python qoder_move_sessions_to_workspace.py --check    # 只看当前状态
    python qoder_move_sessions_to_workspace.py --rollback <备份目录>  # 回滚
"""
import hashlib
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

HOME = Path.home()
QODER = HOME / ".qoder"
APP_DATA = Path(os.environ["APPDATA"]) / "com.qoder.app.stable"
DB = APP_DATA / "main.sqlite"
PROJECTS = QODER / "projects"

NEW_ROOT = r"D:\Download\Code\qoder通用工作区"
NEW_WS_ID = "dfbc6697-c779-4dfc-997e-88259aaebd83"

SESSIONS = {
    "0f826b66-9443-4b99-a4f8-b5383c35a75f": r"C:\Users\Administrator\Documents\Qoder\2026-11-03\0f826b66",
    "0500c8a9-154c-4a87-bec7-83ab9ca958a2": r"C:\Users\Administrator\Documents\Qoder\2026-11-03\0500c8a9",
}


def encode_dir(path: str) -> str:
    return "".join(ch if (ch.isascii() and (ch.isalnum() or ch in "_-")) else "-" for ch in path)


def ws_hash(path: str) -> str:
    return "ws_" + hashlib.sha256(("local\x00" + path).encode("utf-8")).hexdigest()


def target_json(path: str) -> str:
    return json.dumps(
        {
            "mode": "local",
            "host": {"id": "local", "kind": "local", "label": "Local"},
            "workspace": {"id": ws_hash(path), "path": path},
        },
        ensure_ascii=False,
        separators=(",", ":"),
    )


def copy_db(dst_dir: Path):
    dst_dir.mkdir(parents=True, exist_ok=True)
    for suffix in ("", "-wal", "-shm"):
        p = Path(str(DB) + suffix)
        if p.exists():
            shutil.copy2(p, dst_dir / p.name)


def qoder_running() -> bool:
    out = subprocess.run(["tasklist", "/FI", "IMAGENAME eq Qoder.exe"], capture_output=True, text=True, errors="ignore")
    return "Qoder.exe" in (out.stdout or "")


def show_state():
    if not DB.exists():
        print("找不到数据库:", DB)
        return
    conn = sqlite3.connect(f"file:{DB}?mode=ro", uri=True)
    for sid in SESSIONS:
        row = conn.execute("select title,cwd,workspace_id from chat_sessions where session_id=?", (sid,)).fetchone()
        print(f"{sid}\n  title={row[0] if row else None}\n  cwd={row[1] if row else None}\n  workspace_id={row[2] if row else None}")
    conn.close()


def migrate():
    if qoder_running():
        print("检测到 Qoder 正在运行，请先完全退出 Qoder（托盘图标也要退出）后再运行。")
        return 1

    stamp = time.strftime("%Y%m%d-%H%M%S")
    backup = QODER / f"session-migration-backup-{stamp}"
    backup.mkdir(parents=True, exist_ok=True)
    print("备份目录:", backup)

    copy_db(backup / "appdata")
    backup_sessions = backup / "sessions"
    backup_sessions.mkdir(parents=True, exist_ok=True)
    for sid in SESSIONS:
        old_dir = PROJECTS / encode_dir(SESSIONS[sid])
        for src in (old_dir / f"{sid}.jsonl", old_dir / sid):
            if src.is_dir():
                shutil.copytree(src, backup_sessions / src.name, dirs_exist_ok=True)
            elif src.exists():
                shutil.copy2(src, backup_sessions / src.name)

    new_dir = PROJECTS / encode_dir(NEW_ROOT)
    new_dir.mkdir(parents=True, exist_ok=True)
    print("目标会话目录:", new_dir)

    conn = sqlite3.connect(DB)
    try:
        for sid, old_cwd in SESSIONS.items():
            src_dir = PROJECTS / encode_dir(old_cwd)
            jsonl = src_dir / f"{sid}.jsonl"
            sess_dir = src_dir / sid

            if jsonl.exists():
                old_esc = json.dumps(old_cwd, ensure_ascii=False)[1:-1]
                new_esc = json.dumps(NEW_ROOT, ensure_ascii=False)[1:-1]
                text = jsonl.read_text(encoding="utf-8", errors="surrogateescape")
                text = text.replace(old_esc, new_esc)
                jsonl.write_text(text, encoding="utf-8", errors="surrogateescape")
                shutil.move(str(jsonl), str(new_dir / jsonl.name))
                print(f"移动会话记录 {sid}.jsonl")
            if sess_dir.exists():
                dst = new_dir / sid
                if dst.exists():
                    shutil.rmtree(dst)
                shutil.move(str(sess_dir), str(dst))
                print(f"移动会话目录 {sid}/")

            cur = conn.execute(
                "update chat_sessions set cwd=?, workspace_id=?, execution_target_json=? where session_id=?",
                (NEW_ROOT, NEW_WS_ID, target_json(NEW_ROOT), sid),
            )
            print(f"更新数据库 {sid}: {cur.rowcount} 行")
            if cur.rowcount != 1:
                raise RuntimeError(f"数据库更新行数异常: {sid}")

            for d in (src_dir,):
                if d.exists() and not any(p.name != "memory" for p in d.iterdir()):
                    shutil.rmtree(d, ignore_errors=True)

        conn.commit()
        conn.execute("pragma wal_checkpoint(TRUNCATE)")
    finally:
        conn.close()

    for sid in SESSIONS:
        jsonl = new_dir / f"{sid}.jsonl"
        print(f"检查 {jsonl.name}: {'OK' if jsonl.exists() else '缺失'}")
    print("\n迁移完成。重新打开 Qoder 后，这两个会话应出现在「qoder通用工作区」下。")
    print(f"如需回滚: python {Path(sys.argv[0]).name} --rollback \"{backup}\"")
    return 0


def rollback(backup_dir: str):
    if qoder_running():
        print("请先完全退出 Qoder。")
        return 1
    b = Path(backup_dir)
    if not (b / "appdata" / "main.sqlite").exists():
        print("备份不完整:", b)
        return 1
    for suffix in ("", "-wal", "-shm"):
        src = b / "appdata" / ("main.sqlite" + suffix)
        dst = Path(str(DB) + suffix)
        if src.exists():
            shutil.copy2(src, dst)
        elif dst.exists() and suffix:
            dst.unlink()
    for sid, old_cwd in SESSIONS.items():
        dst_dir = PROJECTS / encode_dir(old_cwd)
        dst_dir.mkdir(parents=True, exist_ok=True)
        for name in (f"{sid}.jsonl", sid):
            src = b / "sessions" / name
            if src.exists():
                shutil.move(str(src), str(dst_dir / name))
    print("已回滚。")
    return 0


if __name__ == "__main__":
    if "--check" in sys.argv:
        show_state()
        sys.exit(0)
    if "--rollback" in sys.argv:
        sys.exit(rollback(sys.argv[sys.argv.index("--rollback") + 1]))
    sys.exit(migrate())
