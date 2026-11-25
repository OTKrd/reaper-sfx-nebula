"""本机路径和可选组件的配置。

缺省值对应当前这台机器。改 config.json 后，素材索引、星图和语义索引可以按新路径重建。
"""

from __future__ import annotations

import json
from pathlib import Path

ROOT = Path(__file__).resolve().parent
CONFIG_PATH = ROOT / "config.json"

DEFAULTS = {
    "reaper_root": r"D:\Reaper",
    # 相对路径按项目目录解析，整个文件夹挪走后不用改
    "sfx_db": r"data\sfx.db",
    "python": r"C:\Users\you\AppData\Local\Programs\Python\Python39\python.exe",
    "host": "127.0.0.1",
    "port": 8765,
    "semantic_model": "ibm-granite/granite-embedding-311m-multilingual-r2",
    "hf_endpoint": "https://huggingface.co",
}


def _relative_to_root(value: str) -> str:
    """项目目录里的路径存成相对路径，其他位置原样保留。"""
    path = Path(value)
    if path.is_absolute():
        try:
            return str(path.resolve().relative_to(ROOT))
        except ValueError:
            return value
    return value


class Settings:
    def __init__(self, data: dict):
        self.reaper_root = Path(data["reaper_root"])
        self.sfx_db_raw = _relative_to_root(str(data["sfx_db"]))
        db = Path(self.sfx_db_raw)
        self.sfx_db = db if db.is_absolute() else ROOT / db
        self.python = str(data.get("python") or "python")
        self.host = str(data.get("host") or "127.0.0.1")
        self.port = int(data.get("port") or 8765)
        self.semantic_model = str(data.get("semantic_model") or DEFAULTS["semantic_model"])
        self.hf_endpoint = str(data.get("hf_endpoint") or "")

    @property
    def media_db(self) -> Path:
        return self.reaper_root / "MediaDB"

    @property
    def reaper_ini(self) -> Path:
        return self.reaper_root / "reaper.ini"

    def to_dict(self) -> dict:
        return {
            "reaper_root": str(self.reaper_root),
            "sfx_db": self.sfx_db_raw,
            "python": self.python,
            "host": self.host,
            "port": self.port,
            "semantic_model": self.semantic_model,
            "hf_endpoint": self.hf_endpoint,
        }


_current: Settings | None = None


def load() -> Settings:
    global _current
    data = dict(DEFAULTS)
    if CONFIG_PATH.exists():
        stored = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
        for key in DEFAULTS:
            if key in stored and stored[key] not in (None, ""):
                data[key] = stored[key]
    else:
        CONFIG_PATH.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    _current = Settings(data)
    return _current


def get() -> Settings:
    return _current or load()


def save(updates: dict) -> Settings:
    current = get().to_dict()
    restart = []
    for key in ("reaper_root", "sfx_db", "python", "host", "semantic_model", "hf_endpoint"):
        if key in updates and str(updates[key]).strip():
            if str(updates[key]).strip() != str(current[key]):
                if key in ("python", "host"):
                    restart.append(key)
                current[key] = str(updates[key]).strip()
    current["sfx_db"] = _relative_to_root(current["sfx_db"])
    if "port" in updates and str(updates["port"]).strip():
        port = int(updates["port"])
        if not 1 <= port <= 65535:
            raise ValueError("端口要在 1 到 65535 之间")
        if port != int(current["port"]):
            restart.append("port")
        current["port"] = port
    CONFIG_PATH.write_text(json.dumps(current, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    settings = load()
    settings.restart = restart  # type: ignore[attr-defined]
    return settings


class LivePath:
    """始终指向当前配置里的路径，保存配置后不用改各处引用。"""

    def __init__(self, attr: str):
        self.attr = attr

    def path(self) -> Path:
        return Path(getattr(get(), self.attr))

    def __fspath__(self) -> str:
        return str(self.path())

    def __str__(self) -> str:
        return str(self.path())

    def exists(self) -> bool:
        return self.path().exists()

    def is_file(self) -> bool:
        return self.path().is_file()

    def stat(self):
        return self.path().stat()
