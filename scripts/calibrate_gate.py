"""用真实产出物校准 undefined_calls：check.js 应报 createReport，app.js 应零误报。"""
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "backend"))
from app import codegen  # noqa: E402

ws = ROOT / "workspace" / "p_98c70d954c0942"
for name in ("app.js", "check.js", "index.html", "styles.css"):
    p = ws / name
    if not p.exists() or p.suffix not in (".js", ".mjs", ".cjs"):
        continue
    print(name, "->", codegen.undefined_calls(p.read_text(encoding="utf-8")))

# 重叠裁剪：模拟模型往回退一段重写
existing = "line1\nline2\nline3\nline4\nline5\n"
incoming = "line3\nline4\nline5\nline6\nline7\n"
merged, cut = codegen.stitch_overlap(existing, incoming)
print("裁掉行数", cut, "合并结果", repr(merged))

# 缩进漂移也要能识别
merged2, cut2 = codegen.stitch_overlap("  a()\n  b()\n", "a()\nb()\nc()\n")
print("缩进漂移裁掉", cut2, repr(merged2))

# 单行 } 不该被当重叠
merged3, cut3 = codegen.stitch_overlap("x\n}\n", "}\ny\n")
print("单行不误裁", cut3, repr(merged3))