"""工具执行层：受控文件读写 + 受限命令执行 + Git 只读。

安全边界（这是真实的、可验证的边界，不是文案）：
1. 所有路径 resolve 后必须落在项目工作目录内，`..`、绝对路径、跨盘符一律拒绝
2. 命令在项目目录内执行，危险命令与联网命令前缀被拒，超时强制终止
3. 子进程只继承最小环境变量，不传递任何 API Key
4. 每次调用都写审计，包含真实命令、退出码、stdout/stderr、耗时

明确声明：这不是容器级隔离。Windows 无 Docker 时进程仍与宿主同用户，
真正的强隔离需要容器/虚拟机，见 docs/SECURITY.md。
"""
from __future__ import annotations

import hashlib
import os
import re
import shutil
import subprocess
import time
from pathlib import Path
from typing import Any

from . import winjob

MAX_FILE_BYTES = 512 * 1024
MAX_OUTPUT_CHARS = 4000
DEFAULT_TIMEOUT = 60

DENY_PATTERNS = [
    r"\brm\s+-rf\b", r"\bdel\s+/[sfq]\b", r"\bformat\s+[a-z]:", r"\bshutdown\b", r"\brestart-computer\b",
    r"\breg\s+(add|delete)\b", r"\bnet\s+(user|localgroup)\b", r"\bschtasks\b", r"\bwmic\b",
    r"\bbcdedit\b", r"\bcipher\s+/w\b", r"\btakeown\b", r"\bicacls\b", r"-encodedcommand\b",
    r"\bcurl\b", r"\bwget\b", r"\binvoke-webrequest\b", r"\biwr\b", r"\bsc\s+(create|delete|stop)\b",
    r"\bnc\s+-", r"\bssh\b", r"\bscp\b", r"\bgit\s+push\b", r"\bdocker\b",
]
ABSOLUTE_HINT = re.compile(r"(^|[\s\"'=])([a-zA-Z]:[\\/]|\\\\|/etc/|/var/|~/)")

# v0.5：黑名单之外再加白名单。黑名单只能挡"已知的坏"，白名单挡"未知的一切"。
# 模型生成的验证命令只需要这几种解释器与只读文件命令，没有必要放开整个 shell。
ALLOWED_HEADS = {
    "node", "python", "python3", "py", "deno", "bun",
    "findstr", "type", "dir", "echo", "more", "sort", "find",
    "grep", "cat", "ls", "head", "tail", "wc",  # 非 Windows 平台的等价命令
}
GIT_READONLY = {"status", "log", "diff", "show", "rev-parse", "ls-files", "branch"}
_SEGMENT_SPLIT = re.compile(r"&&|\|\||[|;&\n]")


def _split_segments(cmd: str) -> list[str]:
    """按 shell 连接符切段，但引号内的内容不切。

    `node -e "if(a&&b)"` 里的 && 属于 JS 代码，不是命令分隔符；
    朴素 split 会把它切成两段并把 "b)" 当成命令头，导致合法命令被误杀。
    """
    # 逐字符扫描，遇到引号跳过整段
    parts, cur, q = [], [], ""
    i = 0
    while i < len(cmd):
        ch = cmd[i]
        if q:
            cur.append(ch)
            if ch == q:
                q = ""
            i += 1
            continue
        if ch in "\"'":
            q = ch
            cur.append(ch)
            i += 1
            continue
        m = _SEGMENT_SPLIT.match(cmd, i)
        if m:
            parts.append("".join(cur))
            cur = []
            i += len(m.group(0))
            continue
        cur.append(ch)
        i += 1
    parts.append("".join(cur))
    return [p.strip() for p in parts if p.strip()]


def _head(segment: str) -> str:
    tok = segment.split()[0] if segment.split() else ""
    tok = tok.strip("\"'()")
    tok = tok.replace("\\", "/").rsplit("/", 1)[-1].lower()
    return tok[:-4] if tok.endswith(".exe") else tok


class ToolError(Exception):
    pass


def project_root(base: Path, project_id: str) -> Path:
    root = (base / project_id).resolve()
    root.mkdir(parents=True, exist_ok=True)
    return root


def is_within(root: Path, target: Path) -> bool:
    try:
        return os.path.commonpath([str(root.resolve()), str(target.resolve())]) == str(root.resolve())
    except ValueError:
        return False


def safe_path(root: Path, rel: str) -> Path:
    if not rel or rel.strip() in (".", "./"):
        return root
    rel = rel.replace("\\", "/").strip()
    if rel.startswith("/") or re.match(r"^[a-zA-Z]:", rel):
        raise ToolError(f"拒绝绝对路径：{rel}")
    target = (root / rel).resolve()
    if not is_within(root, target):
        raise ToolError(f"拒绝越界路径：{rel}")
    if ".git" in target.parts:
        raise ToolError("拒绝写入 .git 目录")
    return target


def sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8", "ignore")).hexdigest()


def write_file(root: Path, rel: str, content: str) -> dict[str, Any]:
    target = safe_path(root, rel)
    if len(content.encode("utf-8", "ignore")) > MAX_FILE_BYTES:
        raise ToolError(f"文件超过单文件上限 {MAX_FILE_BYTES} 字节")
    target.parent.mkdir(parents=True, exist_ok=True)
    existed = target.exists()
    target.write_text(content, encoding="utf-8")
    return {"path": rel, "bytes": target.stat().st_size, "sha256": sha256(content), "created": not existed}


def read_file(root: Path, rel: str) -> str:
    target = safe_path(root, rel)
    if not target.exists() or not target.is_file():
        raise ToolError(f"文件不存在：{rel}")
    if target.stat().st_size > MAX_FILE_BYTES:
        raise ToolError("文件过大，拒绝整体读取")
    return target.read_text(encoding="utf-8", errors="replace")


def list_files(root: Path, limit: int = 200) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for p in sorted(root.rglob("*")):
        if len(out) >= limit:
            break
        if ".git" in p.parts or "__pycache__" in p.parts:
            continue
        if p.is_file():
            out.append({"path": p.relative_to(root).as_posix(), "size": p.stat().st_size})
    return out


def delete_file(root: Path, rel: str) -> dict[str, Any]:
    target = safe_path(root, rel)
    if not target.exists():
        raise ToolError(f"文件不存在：{rel}")
    if target.is_dir():
        shutil.rmtree(target)
    else:
        target.unlink()
    return {"path": rel, "deleted": True}


def check_command(cmd: str, *, trusted: bool = False) -> None:
    low = cmd.lower()
    for pat in DENY_PATTERNS:
        if re.search(pat, low):
            raise ToolError(f"命令被安全策略拒绝（命中 {pat}）：{cmd[:120]}")
    if ABSOLUTE_HINT.search(cmd):
        raise ToolError("命令中不允许出现工作区外的绝对路径")
    if trusted:
        return
    for seg in _split_segments(cmd):
        head = _head(seg)
        if not head:
            continue
        if head == "git":
            sub = seg.split()[1].lower() if len(seg.split()) > 1 else ""
            if sub.startswith("-"):  # git -c k=v commit ...
                toks = [t for t in seg.split() if not t.startswith("-") and "=" not in t]
                sub = toks[1].lower() if len(toks) > 1 else ""
            if sub not in GIT_READONLY:
                raise ToolError(f"模型只能执行只读 git 子命令，拒绝 git {sub or '(空)'}")
            continue
        if head not in ALLOWED_HEADS:
            raise ToolError(
                f"命令头「{head}」不在白名单内。只允许 {'/'.join(sorted(ALLOWED_HEADS)[:8])} 等解释器与只读命令，"
                f"拒绝：{seg[:100]}")


def _minimal_env() -> dict[str, str]:
    keep = ["PATH", "PATHEXT", "SYSTEMROOT", "SYSTEMDRIVE", "WINDIR", "TEMP", "TMP", "COMSPEC", "NUMBER_OF_PROCESSORS", "PROCESSOR_ARCHITECTURE", "LANG", "LC_ALL"]
    env = {k: os.environ[k] for k in keep if k in os.environ}
    env["PYTHONIOENCODING"] = "utf-8"
    env["NEXUS_SANDBOX"] = "1"
    return env


def run_command(root: Path, cmd: str, timeout: int = DEFAULT_TIMEOUT, *,
                trusted: bool = False) -> dict[str, Any]:
    """执行命令。trusted=True 仅供引擎内部的 git 操作，模型输出一律走白名单。"""
    check_command(cmd, trusted=trusted)
    started = time.time()
    contained = False
    with winjob.JobContainer() as job:
        try:
            proc = subprocess.Popen(
                cmd, shell=True, cwd=str(root), stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                text=True, encoding="utf-8", errors="replace", env=_minimal_env(),
            )
        except OSError as e:
            return {"cmd": cmd, "exit_code": 127, "ok": False, "stdout": "",
                    "stderr": f"无法启动命令：{e}", "duration_ms": 0, "contained": False}
        contained = job.adopt(proc)
        try:
            stdout, stderr = proc.communicate(timeout=timeout)
            code = proc.returncode
        except subprocess.TimeoutExpired:
            # 先杀整棵进程树再回收管道，否则孙进程持有句柄会让 communicate 继续阻塞
            job.terminate(124)
            try:
                proc.kill()
            except OSError:
                pass
            try:
                stdout, stderr = proc.communicate(timeout=5)
            except Exception:  # noqa: BLE001
                stdout, stderr = "", ""
            code = 124
            stderr = (stderr or "") + f"\n命令超时（>{timeout}s）已强制终止整棵进程树"
    duration = int((time.time() - started) * 1000)
    return {
        "cmd": cmd, "exit_code": code, "ok": code == 0,
        "stdout": (stdout or "")[-MAX_OUTPUT_CHARS:], "stderr": (stderr or "")[-MAX_OUTPUT_CHARS:],
        "duration_ms": duration, "contained": contained,
    }


def git_status(root: Path) -> dict[str, Any]:
    if not (root / ".git").exists():
        return {"initialized": False, "branch": "", "changes": []}
    r = run_command(root, "git status --porcelain=v1 -b", timeout=20, trusted=True)
    lines = [ln for ln in (r.get("stdout") or "").splitlines() if ln.strip()]
    branch = lines[0][3:].strip() if lines and lines[0].startswith("##") else ""
    changes = lines[1:]
    return {"initialized": True, "branch": branch, "changes": changes, "exit_code": r.get("exit_code")}


def git_init_and_commit(root: Path, message: str) -> dict[str, Any]:
    if not (root / ".git").exists():
        r = run_command(root, "git init -q", timeout=20, trusted=True)
        if r.get("exit_code") != 0:
            return r
    run_command(root, "git add -A", timeout=20, trusted=True)
    safe_msg = message.replace('"', "'").replace("\n", " ")[:120]
    return run_command(
        root, f'git -c user.name=NEXUS -c user.email=nexus@local commit -q -m "{safe_msg}"',
        timeout=20, trusted=True)
