"""代码产出门禁：分块续写的停滞检测 + 写盘后的语法校验。

0.4.x 靠"单文件 120 行以内"回避截断，代价是平台只能产出玩具。
放开长度后必须用两个机制兜住质量：
1. 续写停滞检测：模型重复输出同一段就立刻停，不无限烧钱
2. 语法门禁：写进磁盘的东西先过编译器/解析器，语法错先自修，别浪费审查调用
"""
from __future__ import annotations

import json
import re
import shutil
from pathlib import Path

from . import tools

MAX_CHUNKS = 12
VOID_TAGS = {"area", "base", "br", "col", "embed", "hr", "img", "input", "link",
             "meta", "param", "source", "track", "wbr", "!doctype"}
_TAG = re.compile(r"<\s*(/?)\s*([a-zA-Z!][a-zA-Z0-9-]*)[^>]*?(/?)\s*>")


def tail_anchor(content: str, lines: int = 20) -> str:
    """取末尾若干行作为续写锚点，让模型从断点无缝接上而不是重写。"""
    ls = content.splitlines()
    return "\n".join(ls[-lines:])


def is_stalled(previous: str, incoming: str) -> bool:
    """判断续写是否原地打转：新块与上一块高度重复，或新块整体已出现在已有内容里。"""
    a, b = previous.strip(), incoming.strip()
    if not b:
        return True
    if a and a == b:
        return True
    if len(b) >= 80 and b in previous:
        return True
    # 归一化空白后仍相同，说明只是换了缩进在重复
    na, nb = re.sub(r"\s+", "", a), re.sub(r"\s+", "", b)
    return bool(na) and na == nb


def _check_html(text: str) -> str:
    stack: list[str] = []
    for m in _TAG.finditer(text):
        closing, name, selfclose = m.group(1), m.group(2).lower(), m.group(3)
        if name in VOID_TAGS or selfclose:
            continue
        if name.startswith("!"):
            continue
        if closing:
            if not stack:
                return f"多余的闭合标签 </{name}>"
            if stack[-1] != name:
                return f"标签嵌套错误：期望 </{stack[-1]}>，实际 </{name}>"
            stack.pop()
        else:
            stack.append(name)
    if stack:
        return f"未闭合标签：{', '.join(stack[-4:])}"
    return ""


def _check_braces(text: str) -> str:
    depth = 0
    for ch in text:
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth < 0:
                return "出现多余的右花括号"
    return "" if depth == 0 else f"花括号未闭合，还差 {depth} 个右括号"


def salvage_truncated(text: str) -> tuple[str, str, bool]:
    """从被 token 上限切断的 JSON 里抢救出已写内容。

    真实跑踩到的坑：模型写长文件时 8000 token 用光，JSON 停在 content 字符串中间，
    json.loads 直接失败 → 整块作废 → 任务判失败。但前面几千字代码其实是好的。
    这里手工扫描 JSON 字符串字面量，解出转义，截到最后一个完整行，
    当作 done=false 的分块继续续写，而不是把已经花过钱的内容扔掉。

    返回 (path, content, 字符串是否完整闭合)。
    """
    if not text:
        return "", "", False
    pm = re.search(r'"path"\s*:\s*"((?:[^"\\]|\\.)*)"', text)
    path = ""
    if pm:
        try:
            path = json.loads('"' + pm.group(1) + '"')
        except json.JSONDecodeError:
            path = pm.group(1)
    cm = re.search(r'"content"\s*:\s*"', text)
    if not cm:
        return path, "", False
    i = cm.end()
    out: list[str] = []
    closed = False
    esc = {"n": "\n", "t": "\t", "r": "\r", "b": "\b", "f": "\f", '"': '"', "\\": "\\", "/": "/"}
    while i < len(text):
        ch = text[i]
        if ch == '"':
            closed = True
            break
        if ch == "\\":
            if i + 1 >= len(text):
                break  # 尾部孤立反斜杠，丢弃
            nxt = text[i + 1]
            if nxt == "u":
                if i + 6 > len(text):
                    break  # 不完整的 \uXXXX，丢弃
                try:
                    out.append(chr(int(text[i + 2:i + 6], 16)))
                except ValueError:
                    break
                i += 6
                continue
            if nxt in esc:
                out.append(esc[nxt])
                i += 2
                continue
            out.append(nxt)
            i += 2
            continue
        out.append(ch)
        i += 1
    content = "".join(out)
    if not closed:
        # 未闭合说明最后一行可能只写了一半，截到最后一个换行，保证行边界完整
        cut = content.rfind("\n")
        content = content[:cut + 1] if cut >= 0 else ""
    return path, content, closed


def syntax_check(root: Path, rel: str) -> tuple[bool, str]:
    """返回 (是否通过, 错误说明)。未知扩展名一律放行，不做无根据的拦截。"""
    try:
        text = tools.read_file(root, rel)
    except tools.ToolError as e:
        return False, str(e)
    ext = Path(rel).suffix.lower()
    if ext == ".json":
        try:
            json.loads(text)
        except json.JSONDecodeError as e:
            return False, f"JSON 解析失败：第 {e.lineno} 行第 {e.colno} 列 {e.msg}"
        return True, ""
    if ext == ".py":
        try:
            compile(text, rel, "exec")
        except SyntaxError as e:
            return False, f"Python 语法错误：第 {e.lineno} 行 {e.msg}"
        return True, ""
    if ext in (".js", ".mjs", ".cjs"):
        if not shutil.which("node"):
            return True, "本机没有 node，跳过 JS 语法校验"
        r = tools.run_command(root, f'node --check "{rel}"', timeout=30)
        if r["exit_code"] != 0:
            msg = (r["stderr"] or r["stdout"] or "").strip().replace(str(root), ".")
            return False, f"JS 语法错误：{msg[:400]}"
        return True, ""
    if ext in (".html", ".htm"):
        err = _check_html(text)
        return (not err), err
    if ext in (".css", ".scss"):
        err = _check_braces(text)
        return (not err), err
    return True, ""


def check_all(root: Path, paths: list[str]) -> list[dict[str, str]]:
    out = []
    for p in paths:
        ok, msg = syntax_check(root, p)
        if not ok:
            out.append({"path": p, "error": msg})
    return out