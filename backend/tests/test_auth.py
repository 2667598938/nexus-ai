"""访问控制：敏感读取、SSE、写操作都必须认证；跨站请求必须被挡。"""
from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from app.main import app
from app.security import COOKIE_NAME, api_token


@pytest.fixture()
def guarded(monkeypatch):
    monkeypatch.setenv("NEXUS_AUTH", "on")
    monkeypatch.setenv("NEXUS_API_TOKEN", "unit-test-token")
    with TestClient(app) as c:
        yield c


def test_sensitive_read_requires_auth(guarded):
    # 只保护写操作是不够的：聊天记录、文件、调用详情同样是敏感数据
    for path in ["/api/projects", "/api/providers", "/api/projects/x/messages",
                 "/api/projects/x/files", "/api/projects/x/calls"]:
        r = guarded.get(path)
        assert r.status_code == 401, path


def test_write_requires_auth(guarded):
    r = guarded.post("/api/projects/x/say", json={"content": "hi"})
    assert r.status_code == 401


def test_header_token_allows_access(guarded):
    r = guarded.get("/api/health", headers={"X-Nexus-Token": api_token()})
    assert r.status_code == 200
    r2 = guarded.get("/api/projects", headers={"X-Nexus-Token": api_token()})
    assert r2.status_code == 200


def test_sse_requires_auth(guarded):
    r = guarded.get("/api/projects/x/stream")
    assert r.status_code == 401


def test_cross_site_post_is_blocked_even_with_token(guarded):
    r = guarded.post("/api/projects/x/say", json={"content": "hi"},
                     headers={"X-Nexus-Token": api_token(),
                              "Origin": "http://evil.example.com"})
    assert r.status_code == 403
    assert "跨站" in r.json()["detail"]


def test_index_issues_session_cookie_then_api_works(guarded):
    # 浏览器从首页进入：下发 HttpOnly 会话 cookie，前端不需要拿到令牌
    guarded.get("/")
    assert guarded.cookies.get(COOKIE_NAME)
    r = guarded.get("/api/projects")
    assert r.status_code == 200


def test_token_not_exposed_by_public_health(guarded):
    r = guarded.get("/api/health")
    assert r.status_code == 200
    body = r.text
    assert api_token() not in body
    assert "token" not in body.lower()
