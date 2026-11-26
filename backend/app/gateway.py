"""模型网关：统一 OpenAI 兼容 / Anthropic / Gemini / Mock 四种协议。

真实约束：
- OpenAI 兼容通道支持真流式（DeepSeek、通义、豆包、Kimi、OpenAI、OpenRouter、Ollama 都走它）
- Anthropic 与 Gemini 走非流式，SSE 只推送 agent 开始/结束状态，不伪造逐字输出
- 所有调用记录 token 与成本；无 usage 返回时按字符估算并标 is_estimate
"""
from __future__ import annotations

import asyncio
import json
import re
import time
from dataclasses import dataclass, field
from typing import Any

import httpx

from .config import MAX_CALL_SECONDS, MAX_TOKENS_DEFAULT


class GatewayError(Exception):
    def __init__(self, message: str, status: int = 0, retryable: bool = False):
        super().__init__(message)
        self.message = message
        self.status = status
        self.retryable = retryable


@dataclass
class ChatResult:
    text: str
    model: str
    provider: str
    prompt_tokens: int = 0
    completion_tokens: int = 0
    cost_usd: float = 0.0
    latency_ms: int = 0
    is_estimate: bool = True
    raw: dict[str, Any] = field(default_factory=dict)


def estimate_tokens(text: str) -> int:
    # 粗估：中文约 1.6 字/token，英文约 4 字符/token
    return max(1, int(len(text) / 2.2))


def compute_cost(model_prices: dict[str, Any], model: str, pt: int, ct: int) -> float:
    p = model_prices.get(model) or {}
    price_in = float(p.get("in", 0.0))
    price_out = float(p.get("out", 0.0))
    return round((pt / 1_000_000) * price_in + (ct / 1_000_000) * price_out, 6)


def humanize_error(raw: str, status: int = 0) -> str:
    """把服务商的英文错误换成"照着做就能解决"的中文，原始信息保留在括号里。

    之前直接把 "Arrearage / overdue-payment" 之类的原文丢给用户，
    除了让人以为产品坏了，没有任何用处。
    """
    low = (raw or "").lower()
    brief = (raw or "")[:140].replace("\n", " ")
    if "overdue-payment" in low or "arrearage" in low or "in good standing" in low:
        return f"账户欠费或未开通，去服务商控制台充值/开通后重试（原文：{brief}）"
    if "invalidendpointormodel" in low or "model not open" in low or (
            "model" in low and "does not exist" in low):
        return f"模型名不存在或你的账号没开通它，点「拉取模型」用服务商返回的名字（原文：{brief}）"
    if status == 401 or "身份验证失败" in raw or "invalid api key" in low or "incorrect api key" in low:
        return f"Key 无效或已过期，检查是否复制完整、有无多余空格（原文：{brief}）"
    if status == 403:
        return f"这个 Key 没有该模型的权限，去控制台开通或换模型（原文：{brief}）"
    if status == 429 or "rate limit" in low or "too many requests" in low:
        return f"触发服务商限流，等几分钟或换模型（原文：{brief}）"
    if "connection" in low and ("failed" in low or "refused" in low):
        return f"网络连不上这个地址，检查 base_url 或给后端进程配 HTTP_PROXY（原文：{brief}）"
    if status >= 500:
        return f"服务商侧故障，不是你的配置问题，稍后重试（原文：{brief}）"
    return (raw or "")[:200]


class BaseProvider:
    kind = "base"

    def __init__(self, cfg: dict[str, Any]):
        self.cfg = cfg or {}
        self.name = self.cfg.get("name", "unknown")
        self.base_url = (self.cfg.get("base_url") or "").rstrip("/")
        self.api_key = self.cfg.get("api_key") or ""
        self.prices = self.cfg.get("models") or {}

    async def chat(
        self, messages: list[dict[str, str]], model: str, temperature: float = 0.3,
        max_tokens: int = MAX_TOKENS_DEFAULT, json_mode: bool = False,
    ) -> ChatResult:
        raise NotImplementedError


class OpenAICompat(BaseProvider):
    kind = "openai"

    def _headers(self) -> dict[str, str]:
        h = {"Content-Type": "application/json"}
        if self.api_key:
            h["Authorization"] = f"Bearer {self.api_key}"
        return h

    async def chat(self, messages, model, temperature=0.3, max_tokens=MAX_TOKENS_DEFAULT, json_mode=False) -> ChatResult:
        url = f"{self.base_url}/chat/completions"
        payload: dict[str, Any] = {
            "model": model,
            "messages": messages,
            "temperature": temperature,
            "max_tokens": max_tokens,
            "stream": False,
        }
        if json_mode:
            payload["response_format"] = {"type": "json_object"}
        # 思考型模型（DeepSeek flash/v4-pro、智谱 GLM-4.5/5 系列）默认开思考，
        # 小额度请求会被 reasoning_content 全部吃掉，正文空、finish_reason=length，
        # 表现像"输出被截断"，其实是没写。写代码不需要这类长思考，统一压到最低。
        low = (self.base_url or "").lower()
        model_low = str(model).lower()
        if "deepseek" in low:
            payload["thinking"] = {"type": "disabled"}
        elif "bigmodel" in low and not model_low.startswith("glm-5"):
            # 智谱 GLM-4.x 可以完全关闭思考；GLM-5.x 始终思考，任何关闭写法都会 400
            # （code 1210「该模型始终思考」），只能靠给足 max_tokens 让它思考完再出正文。
            payload["thinking"] = {"type": "disabled"}
        elif "volces" in low or "/ark" in low:
            # 豆包方舟 seed-2-1 系列默认开思考，且思考 token 不受 max_tokens 约束：
            # 实测一次 250 字立场请求 max_tokens=400，实际 completion_tokens=7194，
            # 单次成本放大 18 倍，预算天花板完全失真。必须显式关思考。
            payload["thinking"] = {"type": "disabled"}
        started = time.time()
        try:
            async with httpx.AsyncClient(timeout=MAX_CALL_SECONDS) as client:
                r = await client.post(url, headers=self._headers(), json=payload)
                # 个别模型不接受 thinking 字段（新模型或第三方兼容端点）。
                # 这类 400 不是请求写错，去掉该字段原样重试一次即可，不该判失败。
                if r.status_code == 400 and "thinking" in payload and "thinking" in r.text.lower():
                    payload.pop("thinking", None)
                    r = await client.post(url, headers=self._headers(), json=payload)
        except httpx.TimeoutException:
            # httpx 的超时异常 str() 是空的，上层只能看到 "ReadTimeout"。
            # 这里换成可读文案，用户才知道是等太久、等的是谁。
            spent = int(time.time() - started)
            raise GatewayError(
                f"{self.name}/{model} 超过 {int(MAX_CALL_SECONDS)}s 未返回（已等待 {spent}s）。"
                f"通常是单次要求产出的内容太多，或该服务商此刻很慢；可拆小任务或稍后重试",
                status=0, retryable=True,
            )
        except httpx.TransportError as e:
            raise GatewayError(humanize_error(f"{type(e).__name__}: {e}", 0), status=0, retryable=True)
        latency = int((time.time() - started) * 1000)
        if r.status_code >= 400:
            retryable = r.status_code in (408, 429) or r.status_code >= 500
            raise GatewayError(f"HTTP {r.status_code}｜{humanize_error(r.text, r.status_code)}",
                               r.status_code, retryable)
        data = r.json()
        choice = (data.get("choices") or [{}])[0]
        text = (choice.get("message") or {}).get("content") or ""
        usage = data.get("usage") or {}
        pt = int(usage.get("prompt_tokens") or estimate_tokens(json.dumps(messages, ensure_ascii=False)))
        ct = int(usage.get("completion_tokens") or estimate_tokens(text))
        # 正文空但额度用光是"推理吃光预算"，必须说清，否则上层只能报"截断"。
        if not text.strip() and str(choice.get("finish_reason") or "") == "length":
            reasoning = len(((choice.get("message") or {}).get("reasoning_content") or ""))
            raise GatewayError(
                f"{model} 把 {ct} token 全部用在内部推理上，正文为空（reasoning 约 {reasoning} 字符），"
                f"finish_reason=length。请调大 max_tokens 或关闭该模型的思考开关",
                retryable=False,
            )
        return ChatResult(
            text=text, model=model, provider=self.name, prompt_tokens=pt, completion_tokens=ct,
            cost_usd=compute_cost(self.prices, model, pt, ct), latency_ms=latency,
            is_estimate=not bool(usage), raw=data,
        )

    async def stream(self, messages, model, temperature=0.3, max_tokens=MAX_TOKENS_DEFAULT):
        """真流式：逐块 yield ("delta", text)，最后 yield ("done", ChatResult)。"""
        url = f"{self.base_url}/chat/completions"
        payload = {"model": model, "messages": messages, "temperature": temperature,
                   "max_tokens": max_tokens, "stream": True}
        started = time.time()
        buf: list[str] = []
        usage: dict[str, Any] = {}
        async with httpx.AsyncClient(timeout=MAX_CALL_SECONDS) as client:
            async with client.stream("POST", url, headers=self._headers(), json=payload) as r:
                if r.status_code >= 400:
                    body = (await r.aread()).decode("utf-8", "ignore")
                    raise GatewayError(f"HTTP {r.status_code}｜{humanize_error(body, r.status_code)}",
                                       r.status_code, r.status_code in (408, 429) or r.status_code >= 500)
                async for line in r.aiter_lines():
                    if not line or not line.startswith("data:"):
                        continue
                    chunk = line[5:].strip()
                    if chunk == "[DONE]":
                        break
                    try:
                        obj = json.loads(chunk)
                    except json.JSONDecodeError:
                        continue
                    if obj.get("usage"):
                        usage = obj["usage"]
                    for ch in obj.get("choices") or []:
                        piece = (ch.get("delta") or {}).get("content") or ""
                        if piece:
                            buf.append(piece)
                            yield ("delta", piece)
        text = "".join(buf)
        pt = int(usage.get("prompt_tokens") or estimate_tokens(json.dumps(messages, ensure_ascii=False)))
        ct = int(usage.get("completion_tokens") or estimate_tokens(text))
        yield ("done", ChatResult(
            text=text, model=model, provider=self.name, prompt_tokens=pt, completion_tokens=ct,
            cost_usd=compute_cost(self.prices, model, pt, ct),
            latency_ms=int((time.time() - started) * 1000), is_estimate=not bool(usage), raw={},
        ))


class Anthropic(BaseProvider):
    kind = "anthropic"

    async def chat(self, messages, model, temperature=0.3, max_tokens=MAX_TOKENS_DEFAULT, json_mode=False) -> ChatResult:
        url = f"{self.base_url}/v1/messages"
        system = "\n".join(m["content"] for m in messages if m["role"] == "system")
        rest = [m for m in messages if m["role"] != "system"]
        if json_mode and system:
            system += "\n\n只输出合法 JSON，不要任何解释文字。"
        payload = {"model": model, "max_tokens": max_tokens, "temperature": temperature, "messages": rest}
        if system:
            payload["system"] = system
        started = time.time()
        headers = {"x-api-key": self.api_key, "anthropic-version": "2023-06-01", "Content-Type": "application/json"}
        async with httpx.AsyncClient(timeout=MAX_CALL_SECONDS) as client:
            r = await client.post(url, headers=headers, json=payload)
        latency = int((time.time() - started) * 1000)
        if r.status_code >= 400:
            raise GatewayError(f"HTTP {r.status_code}｜{humanize_error(r.text, r.status_code)}",
                               r.status_code, r.status_code in (408, 429) or r.status_code >= 500)
        data = r.json()
        text = "".join(b.get("text", "") for b in data.get("content") or [] if b.get("type") == "text")
        usage = data.get("usage") or {}
        pt = int(usage.get("input_tokens") or estimate_tokens(json.dumps(messages, ensure_ascii=False)))
        ct = int(usage.get("output_tokens") or estimate_tokens(text))
        return ChatResult(text, model, self.name, pt, ct, compute_cost(self.prices, model, pt, ct), latency, not bool(usage), data)


class Gemini(BaseProvider):
    kind = "gemini"

    async def chat(self, messages, model, temperature=0.3, max_tokens=MAX_TOKENS_DEFAULT, json_mode=False) -> ChatResult:
        url = f"{self.base_url}/v1beta/models/{model}:generateContent"
        system = "\n".join(m["content"] for m in messages if m["role"] == "system")
        contents = [
            {"role": "user" if m["role"] == "user" else "model", "parts": [{"text": m["content"]}]}
            for m in messages if m["role"] != "system"
        ]
        payload: dict[str, Any] = {
            "contents": contents,
            "generationConfig": {"temperature": temperature, "maxOutputTokens": max_tokens},
        }
        if system:
            payload["systemInstruction"] = {"parts": [{"text": system}]}
        started = time.time()
        async with httpx.AsyncClient(timeout=MAX_CALL_SECONDS) as client:
            r = await client.post(url, params={"key": self.api_key}, json=payload)
        latency = int((time.time() - started) * 1000)
        if r.status_code >= 400:
            raise GatewayError(f"HTTP {r.status_code}｜{humanize_error(r.text, r.status_code)}",
                               r.status_code, r.status_code in (408, 429) or r.status_code >= 500)
        data = r.json()
        cands = data.get("candidates") or []
        text = ""
        if cands:
            text = "".join(p.get("text", "") for p in (cands[0].get("content") or {}).get("parts") or [])
        usage = data.get("usageMetadata") or {}
        pt = int(usage.get("promptTokenCount") or estimate_tokens(json.dumps(messages, ensure_ascii=False)))
        ct = int(usage.get("candidatesTokenCount") or estimate_tokens(text))
        return ChatResult(text, model, self.name, pt, ct, compute_cost(self.prices, model, pt, ct), latency, not bool(usage), data)


class Mock(BaseProvider):
    """确定性替身，仅用于离线验收与回归测试。所有输出都标记 is_mock=True。"""

    kind = "mock"

    async def chat(self, messages, model, temperature=0.3, max_tokens=MAX_TOKENS_DEFAULT, json_mode=False) -> ChatResult:
        await asyncio.sleep(0.02)
        system = "\n".join(m["content"] for m in messages if m["role"] == "system")
        user = "\n".join(m["content"] for m in messages if m["role"] == "user")
        text = mock_reply(model, system, user)
        pt = estimate_tokens(json.dumps(messages, ensure_ascii=False))
        ct = estimate_tokens(text)
        return ChatResult(text, model, "mock", pt, ct, compute_cost(self.prices, model, pt, ct), 20, True,
                          {"is_mock": True})


def _mock_document_reply(cap: str, user: str) -> str:
    """研究/分析型成员的确定性产出：文档而非代码。

    只用于离线验证「非软件团队能否走通全链路」，内容明确标记为模拟，
    不冒充真实研究结论。真实研究必须接真实模型。
    """
    if "文件清单" in user or "只输出文件清单" in user:
        # 按任务意图决定产出路径，避免两个任务都写同一个文件
        doc = ("report.md" if ("撰写" in user or "成果文档" in user)
               else ("analysis.md" if cap == "analyze" else "evidence.md"))
        return json.dumps({"summary": "模拟：给出一份文档产出",
                           "files": [{"path": doc, "purpose": "成果文档",
                                      "estimated_lines": 24}]}, ensure_ascii=False)
    if "继续写文件" in user:
        return json.dumps({"path": "report.md", "content": "\n## 补充说明\n\n（模拟内容）\n", "done": True},
                          ensure_ascii=False)
    label = "文献证据清单" if cap == "research" else "数据分析结论"
    path = ("report.md" if ("report.md" in user or "撰写" in user)
            else ("evidence.md" if cap == "research" else "analysis.md"))
    body = (f"# {label}（确定性模拟内容，非真实研究结论）\n\n"
            "## 范围\n\n本文件由本地模拟器生成，仅用于验证非软件团队的编排链路。\n\n"
            "## 条目\n\n"
            "1. 结论 A：来源占位 SRC-001，需真实模型替换为可溯源出处。\n"
            "2. 结论 B：来源占位 SRC-002，同上。\n\n"
            "## 限制\n\n模拟器不检索外部资料，因此本文件不构成任何真实证据。\n")
    return json.dumps({"path": path, "content": body, "done": True}, ensure_ascii=False)


def mock_reply(model: str, system: str, user: str) -> str:
    m = model.replace("mock-", "").lower()
    # v0.6：模型槽位改成按能力命名（mock-chair / mock-research ...），
    # 这里必须同时认能力名，否则全部落到兜底散文，非软件项目一律跑不起来。
    _cap_alias = {
        "chair": "lead", "plan": "pm", "write_files": "dev",
        "run_tests": "test", "review": "reviewer",
        "research": "research", "analyze": "analyze",
    }
    m = _cap_alias.get(m, m)
    # 非软件项目：研究与分析型产出走文档路径，不产代码、不跑测试脚本
    if m in ("research", "analyze"):
        return _mock_document_reply(m, user)
    attempt = 1
    for token in ("第2次", "第 2 次", "attempt=2", "尝试 2"):
        if token in user:
            attempt = 2
    if "lead" in m or "planner" in m:
        # 主持必须按**当前真实团队名单**分派，不能写死 dev/reviewer，
        # 否则学术/数据/商业团队的任务会分给不存在的成员。
        roster = re.findall(r"([a-z0-9_]+)=([^（\n]+)（能力：([^）]*)）", user)
        if roster:
            def _find(cap: str) -> str:
                return next((k for k, _lbl, cs in roster if cap in cs), "")
            producer = _find("write_files") or _find("research") or _find("analyze")
            reviewer = _find("review")
            if producer and "write_files" not in dict((k, cs) for k, _l, cs in roster).get(producer, ""):
                return json.dumps({"tasks": [
                    {"title": "检索并整理证据材料", "goal": "产出带出处的材料清单",
                     "acceptance": ["每条结论有出处", "产出文件存在"],
                     "assignee": producer, "deps": [], "outputs": ["evidence.md"]},
                    {"title": "撰写核心成果文档", "goal": "基于证据产出可核验的成果文档",
                     "acceptance": ["结论挂到具体证据", "文档结构完整"],
                     "assignee": producer, "deps": ["1"], "outputs": ["report.md"]},
                    {"title": "独立审查", "goal": "逐条回查证据并给出结论",
                     "acceptance": ["给出 PASS/FAIL 与证据"],
                     "assignee": reviewer, "deps": ["1", "2"], "review_of": True},
                ]}, ensure_ascii=False)
        return json.dumps({
            "tasks": [
                {"title": "搭建项目骨架与入口页面", "goal": "生成可运行的入口页面",
                 "acceptance": ["index.html 存在且包含标题"], "assignee": "dev", "deps": []},
                {"title": "实现核心功能与数据持久化", "goal": "实现新增、删除与 localStorage 持久化",
                 "acceptance": ["app.js 含 localStorage", "功能覆盖增删查"], "assignee": "dev", "deps": ["1"]},
                {"title": "独立质量审查", "goal": "按验收标准逐条核对并给出结论",
                 "acceptance": ["给出 PASS/FAIL 与证据"], "assignee": "reviewer", "deps": ["1", "2"], "review_of": True},
            ]
        }, ensure_ascii=False)
    if "pm" in m:
        return ("## 产品判断\n\n"
                "目标用户：需要在电脑上快速记待办、且不希望数据上传的人。\n\n"
                "必须做：新增、标记完成、删除、本地持久化。\n"
                "明确不做：账号体系、云同步、多人协作、提醒推送。\n\n"
                "我反对在首版引入构建工具和 UI 框架——这会把 1 小时的活拖成 1 天，"
                "而我们真正要验证的是「刷新后数据还在」。\n"
                "可验证标准：断网、刷新页面后，已有任务与完成状态不丢失。")
    if "arch" in m or "architect" in m or "架构" in m:
        return ("## 架构方案\n\n单页应用，无构建依赖。\n\n"
                "- index.html：结构 + 内联样式\n- app.js：状态管理与 localStorage 持久化\n"
                "- 数据模型：{id, text, done, createdAt}\n\n风险：无后端，数据仅存本机浏览器。")
    if "test" in m:
        return json.dumps({
            "command": "node -e \"const fs=require('fs');if(!fs.existsSync('index.html'))process.exit(1);"
                       "if(fs.existsSync('app.js')&&!fs.readFileSync('app.js','utf8').includes('localStorage'))process.exit(2);"
                       "process.exit(0)\"",
            "expect_exit": 0,
        }, ensure_ascii=False)
    if "review" in m:
        if "退出码：0" in user:
            return json.dumps({"verdict": "PASS", "issues": [], "note": "验收标准逐条核对通过，测试退出码 0"},
                              ensure_ascii=False)
        if "退出码：" in user:
            return json.dumps({"verdict": "FAIL", "issues": [{
                "severity": "P1", "problem": "持久化缺失：app.js 未写入 localStorage，刷新后数据丢失",
                "evidence": "测试命令退出码非 0，app.js 中不存在 localStorage 调用",
                "fix": "在保存与读取路径加入 localStorage.setItem / getItem，并补充删除后的持久化"}],
                "note": "测试证据优先于开发自述"}, ensure_ascii=False)
        return json.dumps({"verdict": "PASS", "issues": [], "note": "无 P0/P1 问题"}, ensure_ascii=False)
    # dev：按任务验收标准决定产出范围；第一版故意缺持久化，供返工链路验证
    # dev：只看本条任务的验收标准段，避免被会议记录里别的任务串味
    need_storage = False
    acc_match = re.search(r"验收标准：\n(.*?)(\n\n|\Z)", user, re.S)
    if acc_match and "app.js 含 localStorage" in acc_match.group(1):
        need_storage = True
    index_html = ("<!doctype html><html lang=\"zh\"><head><meta charset=\"utf-8\">"
                  "<title>待办事项</title></head><body><h1>待办事项</h1><ul id=\"list\"></ul></body></html>")
    if not need_storage:
        return json.dumps({"summary": "已生成入口页面",
                           "files": [{"path": "index.html", "content": index_html}]}, ensure_ascii=False)
    if attempt == 1:
        app_js = ("// TODO 应用（第一版，未做持久化）\nconst list = document.getElementById('list');\n"
                  "function add(text){const li=document.createElement('li');li.textContent=text;list.appendChild(li);}\n"
                  "add('示例任务');\n")
        return json.dumps({"summary": "已生成功能脚本，尚未持久化",
                           "files": [{"path": "index.html", "content": index_html},
                                     {"path": "app.js", "content": app_js}]}, ensure_ascii=False)
    app_js = ("// TODO 应用（含持久化）\nconst KEY='todos';\nconst list=document.getElementById('list');\n"
              "let todos=JSON.parse(localStorage.getItem(KEY)||'[]');\n"
              "function render(){list.innerHTML='';todos.forEach(t=>{const li=document.createElement('li');"
              "li.textContent=t.text;li.onclick=()=>remove(t.id);list.appendChild(li);});}\n"
              "function save(){localStorage.setItem(KEY,JSON.stringify(todos));}\n"
              "function add(text){todos.push({id:Date.now(),text:text,done:false});save();render();}\n"
              "function remove(id){todos=todos.filter(t=>t.id!==id);save();render();}\n"
              "add('示例任务');\n")
    return json.dumps({"summary": "补上 localStorage 持久化与删除",
                       "files": [{"path": "index.html", "content": index_html},
                                 {"path": "app.js", "content": app_js}]}, ensure_ascii=False)


_PROVIDER_CLASSES = {
    "openai": OpenAICompat,
    "anthropic": Anthropic,
    "gemini": Gemini,
    "mock": Mock,
}


def build_provider(cfg: dict[str, Any]) -> BaseProvider:
    cls = _PROVIDER_CLASSES.get((cfg.get("kind") or "").lower())
    if not cls:
        raise GatewayError(f"未知的服务商类型：{cfg.get('kind')}")
    return cls(cfg)


async def chat_with_retry(provider: BaseProvider, messages, model, *, temperature=0.3,
                           max_tokens=MAX_TOKENS_DEFAULT, json_mode=False, retries: int = 3) -> ChatResult:
    last: Exception | None = None
    for i in range(retries):
        try:
            return await provider.chat(messages, model, temperature, max_tokens, json_mode)
        except GatewayError as e:
            last = e
            if not e.retryable or i == retries - 1:
                raise
            await asyncio.sleep(1.2 * (2 ** i))
    raise last or GatewayError("调用失败")
