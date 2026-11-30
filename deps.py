"""启动时检查本机依赖。缺了就给出安装命令，不阻止已经能用的功能。"""

from __future__ import annotations

import importlib.util
import platform
import sys
from pathlib import Path

import appconfig



def _has(module: str) -> bool:
    try:
        return importlib.util.find_spec(module) is not None
    except (ImportError, ValueError):
        return False


def _python() -> str:
    """装依赖要装进正在跑服务的这个 Python；pythonw 换成 python，方便在 PowerShell 里看输出。"""
    exe = Path(sys.executable)
    if exe.name.lower() == "pythonw.exe" and exe.with_name("python.exe").is_file():
        exe = exe.with_name("python.exe")
    return str(exe)


def _pip(_cfg, packages: str) -> str:
    return f'& "{_python()}" -m pip install {packages}'


def _install(modules: dict[str, str], torch: bool = False) -> str:
    """modules: 模块名 → pip 包名。只列出缺的。torch / torchaudio 从 CPU 源装，
    免得 pip 拉几个 GB 的 CUDA 版，两个也要从同一个源装才对得上版本。"""
    steps = []
    cpu = [pkg for mod, pkg in (("torch", "torch"), ("torchaudio", "torchaudio"))
           if (torch and mod == "torch" or mod in modules) and not _has(mod)]
    if cpu:
        steps.append(_pip(None, " ".join(cpu) + " --index-url https://download.pytorch.org/whl/cpu"))
    packages = [pkg for mod, pkg in modules.items() if mod != "torchaudio" and not _has(mod)]
    if packages:
        steps.append(_pip(None, " ".join(packages)))
    if not steps:
        return ""
    return "在 PowerShell 里运行：" + "；然后运行：".join(steps) + "。装好后重新打开星云"


def fatal() -> list[str]:
    """缺了就完全起不来的东西。服务启动最前面检查，有问题直接报给启动脚本。"""
    problems = []
    if sys.version_info < (3, 9):
        problems.append(f"Python 版本太旧（{platform.python_version()}），要 3.9 或更新：{sys.executable}")
    if not _has("numpy"):
        problems.append("缺少 numpy。" + _install({"numpy": "numpy"}))
    return problems


def feature(name: str) -> dict | None:
    """按名字取一项检查结果，例如 feature("语义检索")。"""
    return next((item for item in check()["items"] if item["name"] == name), None)


def missing_message(name: str) -> str:
    item = feature(name)
    if item is None or item["ok"]:
        return ""
    return f"「{name}」要的依赖没装。{item['hint']}"


def report_fatal(problems: list[str]) -> None:
    """服务起不来时告诉用户：REAPER 窗口里启动的，写进就绪文件让启动脚本弹窗；否则自己弹窗。"""
    text = "音效星云起不来：\n\n" + "\n\n".join(problems)
    print(text, flush=True)
    if "--ready-file" in sys.argv:
        try:
            target = Path(sys.argv[sys.argv.index("--ready-file") + 1])
            target.write_text("error\t" + text.replace("\n", "\\n"), encoding="utf-8")
            return
        except (IndexError, OSError):
            pass
    try:
        import ctypes

        ctypes.windll.user32.MessageBoxW(None, text, "音效星云", 0x10)
    except Exception:  # noqa: BLE001 - 不是 Windows，或者没有桌面
        pass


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
        _install({"sentence_transformers": "sentence-transformers"}, torch=True)
        + "。没装时只能用关键词搜索、按名字找相似也用不了",
    )
    add(
        "按声音找相似",
        _has("torch") and _has("transformers") and _has("soundfile") and _has("torchaudio"),
        False,
        _install({"transformers": "transformers", "soundfile": "soundfile", "torchaudio": "torchaudio"}, torch=True),
    )
    add(
        "在浏览器里插入 REAPER",
        _has("reapy"),
        False,
        _install({"reapy": "reapy"}) + "。只在系统浏览器里打开时需要，REAPER 窗口里打开不用",
    )
    missing = [item["name"] for item in items if not item["ok"]]
    return {"items": items, "missing": missing}
