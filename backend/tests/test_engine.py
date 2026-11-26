"""编排引擎与新增算法模块的单测。

0.4.x 的 8 个测试全在 tools 安全与崩溃恢复，引擎 675 行零覆盖——
返工状态机、预算闸门、审查独立性这些"产品声称的核心保证"一条没测。
这里补上可直接验证的部分：预算原子性、并行波次与文件锁、证据核验、
分块停滞、语法门禁、DAG 环检测与分层、BM25 排序。
"""
import asyncio
import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app import codegen, dag, tools, verify  # noqa: E402
from app.agents import BudgetExceeded, reserve_budget, settle_budget  # noqa: E402
from app.db import Project, SessionLocal, Task, init_db  # noqa: E402
from app.engine import _pick_wave  # noqa: E402
from app.retrieval import BM25, extractive_summary, tokenize  # noqa: E402


@pytest.fixture()
def root(tmp_path: Path) -> Path:
    r = tmp_path / "proj"
    r.mkdir()
    return r


# ---------- 检索与压缩 ----------
def test_bm25_prefers_short_relevant_doc():
    docs = [
        "冻结决策：必须实现 localStorage 持久化，刷新后数据不丢失。",
        "讨论记录：" + "我们聊了很多无关的内容，界面配色和按钮圆角都讨论了一遍。" * 12 + "持久化",
    ]
    hits = BM25(docs).search("localStorage 持久化", limit=2)
    assert hits and hits[0].index == 0, "短而关键的决策不能被长讨论淹没"


def test_bm25_chinese_bigram_tokenization():
    toks = tokenize("持久化 storage.js")
    assert "持久" in toks and "久化" in toks and "storage" in toks


def test_extractive_summary_keeps_decision():
    text = ("界面讨论了配色。" * 40) + "冻结决策：禁止引入构建工具，必须零依赖。" + ("其余闲聊。" * 40)
    out = extractive_summary(text, max_chars=200)
    assert len(out) <= 200
    assert "禁止引入构建工具" in out, "压缩不能把决策压没"


# ---------- DAG ----------
def test_dag_detects_cycle():
    edges = {"a": ["c"], "b": ["a"], "c": ["b"]}
    assert dag.detect_cycle(["a", "b", "c"], edges), "三元环必须被检出"


def test_dag_layers_and_topo():
    edges = {"a": [], "b": ["a"], "c": ["a"], "d": ["b", "c"]}
    w = dag.layers(["a", "b", "c", "d"], edges)
    assert w == {"a": 0, "b": 1, "c": 1, "d": 2}
    order = dag.topo_order(["a", "b", "c", "d"], edges)
    assert order.index("a") < order.index("b") < order.index("d")


def test_barycenter_keeps_all_nodes():
    edges = {"a": [], "b": ["a"], "c": ["a"], "d": ["b", "c"]}
    w = dag.layers(["a", "b", "c", "d"], edges)
    ordered = dag.barycenter_order(w, edges)
    assert sum(len(v) for v in ordered.values()) == 4


# ---------- 分块续写与语法门禁 ----------
def test_chunk_stall_detection():
    assert codegen.is_stalled("function a(){}", "function a(){}")
    assert codegen.is_stalled("x" * 100, "x" * 100)
    assert not codegen.is_stalled("function a(){}", "function b(){}")


def test_tail_anchor_is_last_lines():
    content = "\n".join(f"line{i}" for i in range(1, 51))
    anchor = codegen.tail_anchor(content, lines=5)
    assert anchor.splitlines() == ["line46", "line47", "line48", "line49", "line50"]


def test_syntax_gate_rejects_broken_js(root: Path):
    tools.write_file(root, "bad.js", "function a( { return 1 }")
    ok, msg = codegen.syntax_check(root, "bad.js")
    assert not ok and "JS" in msg


def test_syntax_gate_accepts_valid_js(root: Path):
    tools.write_file(root, "good.js", "const a = 1;\nexport default a;\n".replace("export default a;", "console.log(a);"))
    ok, _ = codegen.syntax_check(root, "good.js")
    assert ok


def test_syntax_gate_html_and_json(root: Path):
    tools.write_file(root, "a.html", "<html><body><div></body></html>")
    assert not codegen.syntax_check(root, "a.html")[0]
    tools.write_file(root, "b.html", "<!doctype html><html><body><div></div></body></html>")
    assert codegen.syntax_check(root, "b.html")[0]
    tools.write_file(root, "c.json", '{"a":1,}')
    assert not codegen.syntax_check(root, "c.json")[0]
    tools.write_file(root, "d.py", "def f(:\n  pass")
    assert not codegen.syntax_check(root, "d.py")[0]


# ---------- 审查证据核验 ----------
def test_evidence_line_number_verified(root: Path):
    tools.write_file(root, "app.js", "const a = 1;\nconst b = 2;\nrender();\n")
    v = verify.verify_issue(root, {"evidence": "app.js:3"}, ["app.js"])
    assert v["verified"] and "render()" in v["line"]


def test_evidence_out_of_range_rejected(root: Path):
    tools.write_file(root, "app.js", "const a = 1;\n")
    v = verify.verify_issue(root, {"evidence": "app.js:42"}, ["app.js"])
    assert not v["verified"] and "只有 1 行" in v["how"]


def test_evidence_quoted_fragment_verified(root: Path):
    tools.write_file(root, "app.js", "function save(){ localStorage.setItem('k', v); }\n")
    v = verify.verify_issue(root, {"evidence": "见 `localStorage.setItem`"}, ["app.js"])
    assert v["verified"]


def test_fail_without_verifiable_evidence_is_unverified(root: Path):
    tools.write_file(root, "app.js", "const a = 1;\n")
    payload = {"verdict": "FAIL", "issues": [{"severity": "P0", "problem": "架构不合理",
                                            "evidence": "整体设计有问题"}]}
    g = verify.ground_review(root, payload, ["app.js"], 0)
    assert g["verdict"] == "UNVERIFIED", "幻觉证据不能驱动返工"


def test_nonzero_exit_overrides_review(root: Path):
    tools.write_file(root, "app.js", "const a = 1;\n")
    g = verify.ground_review(root, {"verdict": "PASS", "issues": []}, ["app.js"], 2)
    assert g["verdict"] == "FAIL", "测试失败优先于审查自述"


# ---------- 命令白名单 ----------
def test_allowlist_rejects_unknown_head():
    with pytest.raises(tools.ToolError):
        tools.check_command("powershell -c Get-Process")
    with pytest.raises(tools.ToolError):
        tools.check_command("certutil -urlcache -f http://x y")


def test_allowlist_accepts_interpreters():
    tools.check_command('node -e "console.log(1)"')
    tools.check_command('python -c "print(1)"')


def test_quote_aware_segment_split():
    segs = tools._split_segments('node -e "if(a&&b){c|d}" && dir')
    assert len(segs) == 2 and segs[0].startswith("node")


def test_git_write_requires_trusted():
    with pytest.raises(tools.ToolError):
        tools.check_command("git commit -m x")
    tools.check_command("git status --porcelain")


# ---------- 预算闸门与并行调度（落库） ----------
@pytest.fixture()
def project():
    init_db()
    with SessionLocal() as db:
        p = Project(name="__engine_test__", brief="临时", budget_usd=0.01, status="running")
        db.add(p)
        db.commit()
        pid = p.id
    yield pid
    with SessionLocal() as db:
        for t in db.query(Task).filter(Task.project_id == pid).all():
            db.delete(t)
        obj = db.get(Project, pid)
        if obj:
            db.delete(obj)
        db.commit()


def test_budget_reserve_rejects_overspend(project):
    with SessionLocal() as db:
        p = db.get(Project, project)
        reserve_budget(db, p, 0.008)
        with pytest.raises(BudgetExceeded):
            reserve_budget(db, p, 0.008)
        settle_budget(db, p, 0.008, 0.003)
        assert abs(p.spent_usd - 0.003) < 1e-9
        assert p.reserved_usd == 0.0


def test_parallel_wave_excludes_file_conflict(project):
    with SessionLocal() as db:
        a = Task(project_id=project, title="A", goal="", status="READY", outputs=["app.js"])
        b = Task(project_id=project, title="B", goal="", status="READY", outputs=["app.js"])
        c = Task(project_id=project, title="C", goal="", status="READY", outputs=["styles.css"])
        db.add_all([a, b, c])
        db.commit()
        picked = _pick_wave(db, project)
        titles = {t.title for t in picked}
        assert "A" in titles and "C" in titles and "B" not in titles, "同文件任务必须串行"


def test_wave_respects_dependencies(project):
    with SessionLocal() as db:
        a = Task(project_id=project, title="base", goal="", status="READY", outputs=["a.js"])
        db.add(a)
        db.flush()
        b = Task(project_id=project, title="dep", goal="", status="PENDING",
                 deps=[a.id], outputs=["b.js"])
        db.add(b)
        db.commit()
        assert {t.title for t in _pick_wave(db, project)} == {"base"}
        a.status = "COMPLETED"
        db.commit()
        assert {t.title for t in _pick_wave(db, project)} == {"dep"}


# ---- 思考开关与成本失控（真实跑踩出来的坑，必须有回归） ----

class _FakeResp:
    def __init__(self, status=200, payload=None, text=""):
        self.status_code = status
        self._payload = payload or {
            "choices": [{"message": {"content": "ok"}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 10, "completion_tokens": 5},
        }
        self.text = text or json.dumps(self._payload)

    def json(self):
        return self._payload


def _capture_gateway(monkeypatch, base_url, responses):
    """替掉 httpx，记录每次请求体，按序返回预设响应。"""
    from app import gateway

    sent = []

    class _Client:
        def __init__(self, *a, **kw):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def post(self, url, headers=None, json=None):
            sent.append(json)
            return responses[len(sent) - 1]

    monkeypatch.setattr(gateway.httpx, "AsyncClient", _Client)
    p = gateway.OpenAICompat({"name": "t", "base_url": base_url, "api_key": "k", "models": {}})
    return p, sent


def test_ark_disables_thinking(monkeypatch):
    """方舟 seed 系列思考 token 不受 max_tokens 约束，必须显式关闭，否则成本放大十几倍。"""
    p, sent = _capture_gateway(monkeypatch, "https://ark.cn-beijing.volces.com/api/v3", [_FakeResp()])
    asyncio.run(p.chat([{"role": "user", "content": "hi"}], "doubao-seed-2-1-turbo-260628", max_tokens=400))
    assert sent[0]["thinking"] == {"type": "disabled"}
    assert sent[0]["max_tokens"] == 400


def test_thinking_field_rejected_falls_back(monkeypatch):
    """个别端点不认 thinking 字段，这种 400 应去掉字段重试，而不是判调用失败。"""
    bad = _FakeResp(400, text='{"error":{"message":"unknown field thinking"}}')
    p, sent = _capture_gateway(monkeypatch, "https://ark.cn-beijing.volces.com/api/v3", [bad, _FakeResp()])
    res = asyncio.run(p.chat([{"role": "user", "content": "hi"}], "doubao-seed-2-1-turbo-260628"))
    assert res.text == "ok"
    assert len(sent) == 2 and "thinking" not in sent[1]


def test_glm5_keeps_thinking(monkeypatch):
    """GLM-5.x 始终思考，任何关闭写法都会 400，不能给它发 thinking。"""
    p, sent = _capture_gateway(monkeypatch, "https://open.bigmodel.cn/api/paas/v4", [_FakeResp()])
    asyncio.run(p.chat([{"role": "user", "content": "hi"}], "glm-5.3-flash"))
    assert "thinking" not in sent[0]


# ---- 截断抢救（真实跑里 8000 token 用光导致整块作废） ----

def test_salvage_recovers_partial_content():
    raw = '{"path":"check.js","content":"line1\\nline2\\nconst a = \\"x\\";\\nfunction half('
    path, content, closed = codegen.salvage_truncated(raw)
    assert path == "check.js"
    assert closed is False
    assert content == 'line1\nline2\nconst a = "x";\n', "必须截到最后一个完整行"


def test_salvage_handles_complete_string():
    raw = '{"path":"a.js","content":"one\\ntwo\\n","done":true}'
    path, content, closed = codegen.salvage_truncated(raw)
    assert (path, closed) == ("a.js", True)
    assert content == "one\ntwo\n"


def test_salvage_drops_partial_escape():
    raw = '{"path":"a.js","content":"ok\\nbad\\u12'
    _, content, closed = codegen.salvage_truncated(raw)
    assert closed is False and content == "ok\n"


def test_salvage_empty_input():
    assert codegen.salvage_truncated("") == ("", "", False)
    assert codegen.salvage_truncated('{"path":"a.js"}') == ("a.js", "", False)

# ---------- 续写接缝：重叠裁剪 ----------

def test_stitch_trims_rewritten_overlap():
    """模型往回退一段重写时，必须裁掉重复而不是直接拼接。"""
    existing = "a1\na2\na3\na4\na5\n"
    incoming = "a3\na4\na5\na6\na7\n"
    merged, cut = codegen.stitch_overlap(existing, incoming)
    assert cut == 3
    assert merged == "a1\na2\na3\na4\na5\na6\na7\n"


def test_stitch_ignores_indent_drift():
    merged, cut = codegen.stitch_overlap("  a()\n  b()\n", "a()\nb()\nc()\n")
    assert cut == 2
    assert merged.count("a()") == 1


def test_stitch_single_brace_not_overlap():
    """单行 } 到处都是，不能当成重叠把后续代码裁掉。"""
    merged, cut = codegen.stitch_overlap("x\n}\n", "}\ny\n")
    assert cut == 0
    assert merged == "x\n}\n}\ny\n"


def test_stitch_no_overlap_appends():
    merged, cut = codegen.stitch_overlap("a\nb\n", "c\nd\n")
    assert cut == 0
    assert merged == "a\nb\nc\nd\n"


def test_stitch_prevents_duplicate_definitions():
    """回归真实缺陷：check.js 里 collectAll / readCounter 被定义两次。"""
    existing = "function collectAll(){\n  return [];\n}\nfunction readCounter(){\n  return 0;\n}\n"
    incoming = "function collectAll(){\n  return [];\n}\nfunction readCounter(){\n  return 0;\n}\nfunction createReport(){\n  return {};\n}\n"
    merged, cut = codegen.stitch_overlap(existing, incoming)
    assert cut == 6
    assert merged.count("function collectAll") == 1
    assert merged.count("function readCounter") == 1
    assert merged.count("function createReport") == 1


# ---------- 未定义引用门禁 ----------

def test_undefined_call_detected():
    src = "function main(){\n  var r = createReport();\n  return r;\n}\nmain();\n"
    assert codegen.undefined_calls(src) == ["createReport"]


def test_declared_function_not_flagged():
    src = "function createReport(){ return {}; }\nvar r = createReport();\n"
    assert codegen.undefined_calls(src) == []


def test_comment_and_string_not_flagged():
    """真实误报来源：注释里提到 innerHTML、字符串里带括号。"""
    src = "// 这里不用 innerHTML(x) 的写法\nvar s = 'fakeCall(1)';\nvar t = \"other(2)\";\n"
    assert codegen.undefined_calls(src) == []


def test_member_call_not_flagged():
    src = "var o = {};\no.someMethod();\ndocument.getElementById('x');\n"
    assert codegen.undefined_calls(src) == []


def test_params_and_arrow_not_flagged():
    src = "function run(cb, n){ return cb(n); }\nvar f = (x) => helper(x);\nfunction helper(v){ return v; }\n"
    assert codegen.undefined_calls(src) == []


def test_builtins_not_flagged():
    src = "setTimeout(function(){ console.log(JSON.stringify(parseInt('3'))); }, 10);\n"
    assert codegen.undefined_calls(src) == []


def test_var_declared_callable_not_flagged():
    src = "var make = function(){ return 1; };\nlet go = () => 2;\nmake();\ngo();\n"
    assert codegen.undefined_calls(src) == []


# ---------- v0.6 能力驱动调度：引擎不再认识角色名 ----------

from types import SimpleNamespace  # noqa: E402
from app import registry  # noqa: E402


def _a(key, caps, aid=None):
    return SimpleNamespace(id=aid or f"a_{key}", key=key, capabilities=caps,
                           charter="职责边界", role=key)


def test_legacy_agent_falls_back_to_key_caps():
    """老库记录没有 capabilities 字段，必须仍能按历史含义调度。"""
    old = SimpleNamespace(id="a1", key="dev", capabilities=[])
    assert registry.caps_of(old) == {registry.CAP_WRITE}


def test_pick_by_capability_ignores_role_name():
    """角色叫 gameplay_dev 也要能被引擎取到——这是通用平台的关键。"""
    team = {"gameplay_dev": _a("gameplay_dev", [registry.CAP_WRITE])}
    got = registry.pick(team, registry.CAP_WRITE)
    assert got is not None and got.key == "gameplay_dev"


def test_pick_respects_exclude_for_independence():
    team = {"x": _a("x", [registry.CAP_REVIEW], "id1"),
            "y": _a("y", [registry.CAP_REVIEW], "id2")}
    got = registry.pick(team, registry.CAP_REVIEW, exclude=["id1"])
    assert got.id == "id2"


def test_speakers_are_all_non_chair_not_four_fixed_roles():
    team = {
        "chair": _a("chair", [registry.CAP_CHAIR]),
        "lit_reviewer": _a("lit_reviewer", [registry.CAP_RESEARCH]),
        "methodologist": _a("methodologist", [registry.CAP_PLAN]),
        "referee": _a("referee", [registry.CAP_REVIEW]),
        "extra": _a("extra", [registry.CAP_ANALYZE]),
    }
    assert len(registry.speakers(team)) == 4


def _spec(key, caps, vendor):
    return {"role_key": key, "label": key, "capabilities": caps,
            "charter": "有边界", "_vendor": vendor}


def test_team_without_chair_rejected():
    ok, errs = registry.validate_team([_spec("d", [registry.CAP_WRITE], "v1")])
    assert not ok and any("主持" in e for e in errs)


def test_team_with_two_chairs_rejected():
    ok, errs = registry.validate_team([
        _spec("c1", [registry.CAP_CHAIR], "v1"),
        _spec("c2", [registry.CAP_CHAIR], "v2"),
        _spec("r", [registry.CAP_REVIEW], "v3")])
    assert not ok and any("主持" in e for e in errs)


def test_team_without_reviewer_rejected():
    ok, errs = registry.validate_team([
        _spec("c", [registry.CAP_CHAIR], "v1"),
        _spec("d", [registry.CAP_WRITE], "v2")])
    assert not ok and any("独立审查" in e for e in errs)


def test_same_vendor_reviewer_rejected():
    """审查方与产出方同厂商＝交叉审查只是形式，必须拒。"""
    ok, errs = registry.validate_team([
        _spec("c", [registry.CAP_CHAIR], "v1"),
        _spec("d", [registry.CAP_WRITE], "v2"),
        _spec("r", [registry.CAP_REVIEW], "v2")], vendor_of=lambda m: m["_vendor"])
    assert not ok and any("同一厂商" in e for e in errs)


def test_research_team_without_write_files_is_valid():
    """研究型团队没有 dev/test，必须能组建——这是方向纠偏的核心断言。"""
    members = [_spec(m["role_key"], m["capabilities"], f"v{i}")
               for i, m in enumerate(registry.library_for("research"))]
    ok, errs = registry.validate_team(members, vendor_of=lambda m: m["_vendor"])
    assert ok, errs
    assert not any(registry.CAP_WRITE in m["capabilities"]
                   and registry.CAP_TEST not in m["capabilities"] for m in members)


def test_unknown_capability_and_missing_charter_rejected():
    bad = {"role_key": "x", "label": "x", "capabilities": ["teleport"], "charter": ""}
    ok, errs = registry.validate_team([bad])
    assert not ok
    assert any("未知能力" in e for e in errs)
    assert any("职责边界" in e for e in errs)


def test_member_with_no_capability_rejected():
    ok, errs = registry.validate_team([
        _spec("c", [registry.CAP_CHAIR], "v1"),
        _spec("r", [registry.CAP_REVIEW], "v2"),
        _spec("idle", [], "v3")])
    assert not ok and any("不予组建" in e for e in errs)


def test_role_library_covers_five_domains():
    for kind in ("software", "game", "research", "data", "business"):
        lib = registry.library_for(kind)
        assert lib, kind
        assert all(m["charter"] and m["acceptance"] for m in lib), kind


# ---------- v0.6 动态团队组建 ----------

from app import team as team_mod  # noqa: E402


def test_infer_kind_across_domains():
    cases = {
        "做一个待办清单网页应用，前端 vue 后端 python": "software",
        "设计一款 roguelike 游戏的核心玩法与关卡数值策划案": "game",
        "写一篇时间序列异常检测的文献综述，要求可复现与审稿": "research",
        "对订单数据集做清洗与统计显著性回归分析，输出指标口径报表": "data",
        "做一份商业计划书，包含赛道竞品分析与财务测算营收定价": "business",
    }
    for brief, want in cases.items():
        got, _ = team_mod.infer_kind(brief)
        assert got == want, (brief, got, want)


def test_infer_kind_falls_back_to_software():
    got, scores = team_mod.infer_kind("完全无法判断的目标")
    assert got == "software"
    assert all(v == 0 for v in scores.values())


def test_compose_research_team_has_no_dev_test():
    """方向纠偏核心：学术项目不该被塞进开发和测试。"""
    members, dropped = team_mod.compose("research")
    keys = {m["role_key"] for m in members}
    assert "dev" not in keys and "test" not in keys
    assert "lit_reviewer" in keys and "referee" in keys
    assert dropped, "应说明哪些角色未组建及原因"


def test_compose_covers_required_caps_every_domain():
    for kind in ("software", "game", "research", "data", "business"):
        members, _ = team_mod.compose(kind)
        covered = set()
        for m in members:
            covered |= set(m["capabilities"])
        assert registry.required_caps(kind) <= covered, kind


def test_plan_team_is_valid_for_every_domain():
    for kind in ("software", "game", "research", "data", "business"):
        plan = team_mod.plan_team("任意目标", kind)
        assert plan["valid"], (kind, plan["errors"])
        assert plan["templates"], kind
        assert all(t["prompt"] and t["capabilities"] for t in plan["templates"])


def test_plan_team_minimizes_members():
    """不堆砌：组建人数必须少于角色库总数。"""
    for kind in ("software", "game", "research", "data", "business"):
        plan = team_mod.plan_team("任意目标", kind)
        assert len(plan["members"]) < len(registry.library_for(kind)), kind


def test_to_template_prompt_carries_charter_and_acceptance():
    spec = registry.library_for("research")[1]
    tpl = team_mod.to_template(spec)
    assert spec["charter"] in tpl["prompt"]
    assert spec["acceptance"] in tpl["prompt"]
    assert tpl["role"] == spec["label"]


def test_composed_reviewer_does_not_produce():
    """审查方不能同时是产出方，否则等于自己审自己。"""
    for kind in ("software", "game", "research", "data", "business"):
        members, _ = team_mod.compose(kind)
        revs = [m for m in members if registry.CAP_REVIEW in m["capabilities"]]
        assert revs, kind
        assert not (set(revs[0]["capabilities"]) & registry.PRODUCING), (kind, revs[0])
