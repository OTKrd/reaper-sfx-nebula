"""启动时检查本机依赖。缺了就给出安装命令，不阻止已经能用的功能。"""

from __future__ import annotations

import importlib.util

import appconfig


def _has(module: str) -> bool:
    return importlib.util.find_spec(module) is not None


def _pip(cfg: appconfig.Settings, packages: str) -> str:
    python = cfg.python or "python"
    return f'"{python}" -m pip install {packages}'


def check(cfg: appconfig.Settings | None = None) -> dict:
    cfg = cfg or appconfig.get()
    items = []

    def add(name: str, ok: bool, required: bool, hint: str, detail: str = ""):
        items.append({
            "name": name,
            "ok": ok,
            "required": required,
            "hint": "" if ok else hint,
            "detail": detail,
        })

    reaper_ok = cfg.reaper_ini.is_file()
    add(
        "REAPER 资源目录",
        reaper_ok,
        True,
        "把 reaper_root 改成 REAPER 的资源目录，里面应有 reaper.ini",
        str(cfg.reaper_root),
    )
    add(
        "Media Explorer 数据库",
        cfg.media_db.is_dir(),
        True,
        "确认 reaper_root\\MediaDB 存在",
        str(cfg.media_db),
    )
    add(
        "素材索引",
        cfg.sfx_db.is_file(),
        True,
        "在页面底部重建素材索引",
        str(cfg.sfx_db),
    )
    add(
        "语义检索",
        _has("torch") and _has("sentence_transformers"),
        False,
        _pip(cfg, "sentence-transformers"),
    )
    add(
        "按声音找相似",
        _has("torch") and _has("transformers") and _has("soundfile") and _has("torchaudio"),
        False,
        _pip(cfg, "transformers soundfile torchaudio"),
    )
    add("插入 REAPER", _has("reapy"), False, _pip(cfg, "reapy"))
    missing = [item["name"] for item in items if not item["ok"]]
    return {"items": items, "missing": missing}
