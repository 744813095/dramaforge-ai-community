"""应用配置"""

import os
from functools import lru_cache
from pathlib import Path
from pydantic_settings import BaseSettings


class Settings(BaseSettings):
    """全局配置"""

    # 应用
    app_name: str = "DramaForge"
    app_version: str = "0.1.1"
    debug: bool = False

    # 服务器
    host: str = "127.0.0.1"
    port: int = 8000

    # 数据库（使用 BASE_DIR 绝对路径，避免工作目录变化导致数据丢失）
    database_url: str = f"sqlite+aiosqlite:///{(Path(__file__).resolve().parent.parent / 'data' / 'dramaforge.db').as_posix()}"

    # 存储
    storage_path: str = (Path(__file__).resolve().parent.parent / "data" / "storage").as_posix()

    # AI 默认配置
    ai_default_provider: str = "openai"
    ai_default_base_url: str = "https://api.openai.com/v1"
    ai_default_api_key: str = ""
    ai_default_model: str = "gpt-4o-mini"
    ai_temperature: float = 0.8

    # CORS
    cors_origins: list[str] = ["http://localhost:5173", "http://localhost:3000"]

    model_config = {
        "env_file": ".env",
        "env_prefix": "DF_",
    }


@lru_cache
def get_settings() -> Settings:
    return Settings()


# 路径常量
BASE_DIR = Path(__file__).resolve().parent.parent
DATA_DIR = BASE_DIR / "data"
STORAGE_DIR = DATA_DIR / "storage"
KNOWLEDGE_DIR = BASE_DIR / "knowledge"
