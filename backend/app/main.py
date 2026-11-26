"""FastAPI 入口。"""
from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles
from sqlalchemy import select

from . import registry
from .api import router
from .config import APP_VERSION
from .db import Provider, SessionLocal, init_db
from .engine import recover_on_boot
from .security import ApiAuthMiddleware


def bootstrap_mock_provider() -> None:
    """首次启动时建一个确定性模拟器，保证离线也能把完整链路跑通（明确标记为 mock）。"""
    with SessionLocal() as db:
        if db.scalars(select(Provider)).first():
            return
        # 模拟器不再绑定六个固定角色名：团队是动态组建的，模型槽位按能力开。
        models = {f"mock-{c}": {"in": 2.0, "out": 4.0} for c in sorted(registry.CAPABILITIES)}
        models["mock-generic"] = {"in": 2.0, "out": 4.0}
        db.add(Provider(name="本地确定性模拟器", kind="mock", base_url="mock://local",
                        api_key_enc="", enabled=True, models=models,
                        capabilities={"is_mock": True, "tools": True}))
        db.commit()


def ensure_mock_slots() -> None:
    """给存量 mock 服务商补齐按能力命名的槽位（幂等、只增不改）。

    bootstrap 只在首次建库时跑，老库里的 mock 只有 mock-lead/pm/arch/dev/test/reviewer。
    动态团队里的 research / analyze 成员匹配不到槽位，会按序号乱分到 mock-arch，
    导致非软件项目一律跑不起来。这里补齐，单价 0 保证零成本。
    """
    with SessionLocal() as db:
        for prov in db.scalars(select(Provider).where(Provider.kind == "mock")).all():
            models = dict(prov.models or {})
            added = False
            for c in sorted(registry.CAPABILITIES) + ["generic"]:
                name = f"mock-{c}"
                if name not in models:
                    models[name] = {"in": 0.0, "out": 0.0}
                    added = True
            if added:
                prov.models = models
        db.commit()


@asynccontextmanager
async def lifespan(app: FastAPI):
    init_db()
    bootstrap_mock_provider()
    ensure_mock_slots()
    recover_on_boot()
    yield


app = FastAPI(title="NEXUS AI", version=APP_VERSION, lifespan=lifespan)
app.add_middleware(ApiAuthMiddleware)
app.add_middleware(
    CORSMiddleware, allow_origins=["http://localhost:5173", "http://127.0.0.1:5173"],
    allow_methods=["*"], allow_headers=["*"],
)
app.include_router(router)

_DIST = Path(__file__).resolve().parents[2] / "frontend" / "dist"
if _DIST.exists():
    app.mount("/", StaticFiles(directory=str(_DIST), html=True), name="ui")
