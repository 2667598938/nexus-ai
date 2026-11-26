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


def stitch_overlap(existing: str, incoming: str,
                   max_lines: int = 600, min_lines: int = 2) -> tuple[str, int]:
    """拼接续写块前先裁掉与已有内容重复的开头，返回 (合并结果, 裁掉的行数)。

    真实跑打出来的根因：模型被要求"从这 20 行锚点继续"时，并不老实从断点接，
    而是往回退一段重写。引擎直接 existing + incoming 拼接，于是 check.js 里
    collectAll / readCounter 各被定义两次，中间该写的 createReport 反而没写。
    这里按"已有内容的后缀 == 新块的前缀"找最长重叠，按行比对并忽略缩进差异，
    命中就把新块重复的那几行裁掉再拼。至少 2 行才算重叠，避免 } 这类单行误判。
    """
    if not existing:
        return incoming, 0
    if not incoming.strip():
        return existing, 0
    a = existing.splitlines()
    b = incoming.splitlines()
    sa = [x.strip() for x in a]
    sb = [x.strip() for x in b]
    limit = min(len(a), len(b), max_lines)
    best = 0
    for k in range(limit, min_lines - 1, -1):
        if sa[-k:] == sb[:k]:
            best = k
            break
    if not best:
        return existing + incoming, 0
    if not existing.endswith("\n"):
        existing += "\n"
    rest = "\n".join(b[best:])
    if rest and incoming.endswith("\n"):
        rest += "\n"
    return existing + rest, best


# JS 里可以直接当函数调用的内建全局，不算未定义引用
_JS_GLOBALS = {
    "require", "module", "exports", "process", "Buffer", "globalThis", "__dirname",
    "__filename", "console", "Math", "JSON", "Object", "Array", "String", "Number",
    "Boolean", "Date", "RegExp", "Promise", "Map", "Set", "WeakMap", "WeakSet",
    "Symbol", "BigInt", "Proxy", "Reflect", "Error", "TypeError", "RangeError",
    "SyntaxError", "ReferenceError", "EvalError", "URIError", "AggregateError",
    "ArrayBuffer", "SharedArrayBuffer", "DataView", "Int8Array", "Uint8Array",
    "Uint8ClampedArray", "Int16Array", "Uint16Array", "Int32Array", "Uint32Array",
    "Float32Array", "Float64Array", "BigInt64Array", "BigUint64Array", "Atomics",
    "Intl", "parseInt", "parseFloat", "isNaN", "isFinite", "NaN", "Infinity",
    "encodeURI", "decodeURI", "encodeURIComponent", "decodeURIComponent",
    "escape", "unescape", "eval", "Function", "setTimeout", "clearTimeout",
    "setInterval", "clearInterval", "setImmediate", "clearImmediate",
    "queueMicrotask", "structuredClone", "atob", "btoa", "fetch", "URL",
    "URLSearchParams", "TextEncoder", "TextDecoder", "AbortController",
    "window", "document", "navigator", "location", "history", "localStorage",
    "sessionStorage", "alert", "confirm", "prompt", "requestAnimationFrame",
    "cancelAnimationFrame", "getComputedStyle", "matchMedia", "performance",
    "Event", "CustomEvent", "EventTarget", "Node", "Element", "HTMLElement",
    "DocumentFragment", "MutationObserver", "IntersectionObserver",
    "ResizeObserver", "FormData", "FileReader", "File", "Blob", "XMLHttpRequest",
    "WebSocket", "Worker", "Image", "Audio", "Option", "crypto",
}
_JS_KEYWORDS = {
    "if", "for", "while", "switch", "catch", "function", "return", "typeof",
    "new", "do", "else", "try", "finally", "throw", "delete", "void", "in",
    "instanceof", "of", "await", "yield", "case", "with", "super", "this",
    "break", "continue", "default", "var", "let", "const", "class", "extends",
}
_JS_STRIP = re.compile(
    r"//[^\n]*|/\*[\s\S]*?\*/|'(?:[^'\\\n]|\\.)*'|\"(?:[^\"\\\n]|\\.)*\"|`(?:[^`\\]|\\.)*`",
    re.M)
_JS_CALL = re.compile(r"(?<![.\w$])([A-Za-z_$][\w$]*)\s*\(")
_JS_DECL = re.compile(
    r"\bfunction\s*\*?\s*([A-Za-z_$][\w$]*)"
    r"|\bclass\s+([A-Za-z_$][\w$]*)"
    r"|\b(?:var|let|const)\s+([A-Za-z_$][\w$]*)"
    r"|[,;]\s*([A-Za-z_$][\w$]*)\s*="
    r"|\bimport\s+([A-Za-z_$][\w$]*)")
_JS_PARAMS = re.compile(r"\(([^()]*)\)\s*(?:=>|\{)|\bfunction\s*\*?\s*[A-Za-z_$\w]*\s*\(([^()]*)\)")
_JS_IDENT = re.compile(r"[A-Za-z_$][\w$]*")


def undefined_calls(text: str) -> list[str]:
    """找出被调用但从未声明的函数名（只查 JS）。

    语法门禁挡不住这类缺陷：check.js 过了 node --check，运行到
    var report = createReport() 才 ReferenceError，因为定义在续写接缝里丢了。
    这里先剥掉注释与字符串（否则注释里出现的 innerHTML 之类会误报），
    再取"调用名集合 - 声明名集合 - 内建全局"。成员调用 obj.f() 不查，
    因为跨文件对象无法静态判定。宁可漏报也不误报。
    """
    code = _JS_STRIP.sub(" ", text)
    declared: set[str] = set()
    for m in _JS_DECL.finditer(code):
        declared.add(next(g for g in m.groups() if g))
    for m in _JS_PARAMS.finditer(code):
        blob = m.group(1) or m.group(2) or ""
        declared.update(_JS_IDENT.findall(blob))
    # 解构与对象方法简写：{ a, b } = / { a() {} }
    declared.update(re.findall(r"[{,]\s*([A-Za-z_$][\w$]*)\s*[,}=]", code))
    declared.update(re.findall(r"([A-Za-z_$][\w$]*)\s*[:=]\s*(?:async\s*)?(?:function\b|\()", code))
    declared.update(re.findall(r"\b([A-Za-z_$][\w$]*)\s*\([^()]*\)\s*\{", code))
    missing: list[str] = []
    seen: set[str] = set()
    for m in _JS_CALL.finditer(code):
        name = m.group(1)
        if name in _JS_KEYWORDS or name in _JS_GLOBALS or name in declared or name in seen:
            continue
        seen.add(name)
        missing.append(name)
    return missing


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