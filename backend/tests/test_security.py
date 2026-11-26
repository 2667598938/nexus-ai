"""安全边界单测：路径穿越、绝对路径、危险命令。"""
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app import tools  # noqa: E402


@pytest.fixture()
def root(tmp_path: Path) -> Path:
    r = tmp_path / "proj"
    r.mkdir()
    return r


def test_blocks_parent_traversal(root: Path):
    with pytest.raises(tools.ToolError):
        tools.safe_path(root, "../outside.txt")
    with pytest.raises(tools.ToolError):
        tools.safe_path(root, "a/../../outside.txt")


def test_blocks_absolute_path(root: Path):
    with pytest.raises(tools.ToolError):
        tools.safe_path(root, "C:/Windows/win.ini")
    with pytest.raises(tools.ToolError):
        tools.write_file(root, "/etc/passwd", "x")


def test_blocks_git_dir(root: Path):
    with pytest.raises(tools.ToolError):
        tools.safe_path(root, ".git/config")


def test_write_and_read_inside(root: Path):
    info = tools.write_file(root, "src/a.txt", "hello")
    assert info["bytes"] == 5
    assert tools.read_file(root, "src/a.txt") == "hello"
    assert [f["path"] for f in tools.list_files(root)] == ["src/a.txt"]


def test_dangerous_command_rejected(root: Path):
    for cmd in ["rm -rf /", "del /s /q C:\\", "curl http://example.com", "git push origin main", "shutdown /s"]:
        with pytest.raises(tools.ToolError):
            tools.check_command(cmd)


def test_absolute_path_in_command_rejected(root: Path):
    with pytest.raises(tools.ToolError):
        tools.check_command("node C:\\Windows\\system32\\calc.exe")


def test_safe_command_runs_in_workspace(root: Path):
    (root / "check.js").write_text("console.log('ok')", encoding="utf-8")
    r = tools.run_command(root, 'node -e "console.log(require(\'fs\').existsSync(\'check.js\'))"')
    assert r["exit_code"] == 0
    assert "true" in r["stdout"].lower()
