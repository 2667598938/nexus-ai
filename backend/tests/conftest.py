"""测试必须在独立数据目录里跑。

踩过的坑：test_recovery 调 recover_on_boot()，会把库里所有 running 项目改成 paused。
早先测试直连生产库 data/nexus.db，结果一次 pytest 把正在真实跑的项目按停了。
这里在导入 app 之前就把数据目录与工作区指向临时目录，物理隔绝。
"""
import os
import tempfile
from pathlib import Path

_TMP = Path(tempfile.mkdtemp(prefix="nexus-test-"))
os.environ["NEXUS_DATA_DIR"] = str(_TMP / "data")
os.environ["NEXUS_WORKSPACE_DIR"] = str(_TMP / "workspace")
# 单测直接调接口，关闭本地令牌；鉴权本身由 test_api_say / test_security 单独打开验证
os.environ["NEXUS_AUTH"] = "off"