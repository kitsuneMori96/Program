"""子进程执行与类型转换小工具"""
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path

from .constants import CREATE_NO_WINDOW


def which_bin(name: str):
    return shutil.which(name)


def resolve_bin(user_path: str, name: str):
    """配置里的路径仍然存在才用，否则回退到 PATH；都没有则返回 None"""
    if user_path and Path(user_path).is_file():
        return user_path
    return which_bin(name)


@dataclass
class ProcResult:
    returncode: int
    stdout: bytes = b""
    stderr: bytes = b""


def run_cmd(cmd, timeout=None):
    """Run a subprocess with captured output; never pops a console window on Windows."""
    try:
        p = subprocess.run(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            stdin=subprocess.DEVNULL,
            timeout=timeout,
            text=False,
            creationflags=CREATE_NO_WINDOW,
        )
        return ProcResult(p.returncode, p.stdout or b"", p.stderr or b"")
    except subprocess.TimeoutExpired as e:
        stdout = e.stdout or b""
        stderr = e.stderr or b""
        if isinstance(stdout, str):
            stdout = stdout.encode("utf-8", "ignore")
        if isinstance(stderr, str):
            stderr = stderr.encode("utf-8", "ignore")
        return ProcResult(-2, stdout, stderr + b"\n(command timed out)")
    except OSError as e:
        return ProcResult(-3, b"", str(e).encode("utf-8", "ignore"))


def error_text(res: ProcResult, limit=800):
    text = (res.stderr or b"").decode("utf-8", "ignore").strip()
    return text[:limit] if text else "(无 stderr 输出)"


def _int_or(value, default=0):
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _float_or(value, default=0.0):
    try:
        return float(value)
    except (TypeError, ValueError):
        return default
