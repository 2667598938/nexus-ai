"""集中配置：路径、主密钥、API Key 加密。

原则：明文 API Key 绝不落库、绝不进日志、绝不下发到前端。
"""
from __future__ import annotations

import os
import secrets
from pathlib import Path

from cryptography.fernet import Fernet
from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parents[2]
ENV_FILE = BASE_DIR / ".env"
load_dotenv(ENV_FILE)

DATA_DIR = Path(os.getenv("NEXUS_DATA_DIR") or (BASE_DIR / "data"))
WORKSPACE_DIR = Path(os.getenv("NEXUS_WORKSPACE_DIR") or (BASE_DIR / "workspace"))
DATA_DIR.mkdir(parents=True, exist_ok=True)
WORKSPACE_DIR.mkdir(parents=True, exist_ok=True)

DB_PATH = DATA_DIR / "nexus.db"
DB_URL = f"sqlite:///{DB_PATH.as_posix()}"

# 单次模型调用的硬上限，防止失控
MAX_CALL_SECONDS = float(os.getenv("NEXUS_MAX_CALL_SECONDS", "240"))
MAX_TOKENS_DEFAULT = int(os.getenv("NEXUS_MAX_TOKENS", "2048"))
# 单项目单轮自动推进最多调用的模型次数（防无限循环）
MAX_AUTO_CALLS = int(os.getenv("NEXUS_MAX_AUTO_CALLS", "400"))


def _load_or_create_master_key() -> str:
    key = os.getenv("NEXUS_MASTER_KEY", "").strip()
    if key:
        return key
    key = Fernet.generate_key().decode()
    with ENV_FILE.open("a", encoding="utf-8") as f:
        f.write(f"\nNEXUS_MASTER_KEY={key}\n")
    os.environ["NEXUS_MASTER_KEY"] = key
    return key


_MASTER = _load_or_create_master_key()
_FERNET = Fernet(_MASTER.encode())


def encrypt_secret(plain: str) -> str:
    return _FERNET.encrypt(plain.encode()).decode()


def decrypt_secret(token: str) -> str:
    try:
        return _FERNET.decrypt(token.encode()).decode()
    except Exception:
        return ""


def mask_secret(plain: str) -> str:
    if not plain:
        return ""
    if len(plain) <= 8:
        return "*" * len(plain)
    return plain[:4] + "*" * 8 + plain[-4:]


def new_token(n: int = 6) -> str:
    return secrets.token_hex(n)

# 版本号单一来源：此前 main.py 写 0.1.0 而 /api/health 写 0.5.1，两处对不上。
APP_VERSION = "0.7.0-dev"
