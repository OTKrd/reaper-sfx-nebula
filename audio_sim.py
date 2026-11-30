"""按声音找相似：用 LAION CLAP（laion/clap-htsat-unfused）的音频部分给每个文件算一个 512 维向量。

向量按文件路径存（重建素材索引后 id 会变，路径不会），可以分几次算完：
  data/audio_clap-htsat-unfused/vectors.f16    每行 512 个 float16，只往后追加
  data/audio_clap-htsat-unfused/index.sqlite   路径 → 行号，带 size/mtime，文件变了就重算
计算由单独的后台进程 audio_build.py 做，星云关掉也能接着算；星云这边只读。
"""

from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
import threading
import time
from pathlib import Path

import numpy as np

import appconfig
import layout_build

MODEL = "laion/clap-htsat-unfused"
DIM = 512
ROW_BYTES = DIM * 2
SR = 48000  # CLAP 要 48k
CLIP_SEC = 10  # 每个文件取前 10 秒（跳过开头的静音）
LEAD_MAX_SEC = 2.0  # 开头静音最多跳过这么多
SILENCE = 0.003

DATA_DIR = layout_build.DATA_DIR / "audio_clap-htsat-unfused"
VEC_PATH = DATA_DIR / "vectors.f16"
DB_PATH = DATA_DIR / "index.sqlite"
PROGRESS_PATH = DATA_DIR / "progress.json"
LOCK_PATH = DATA_DIR / "build.lock"
STOP_PATH = DATA_DIR / "stop"
LOG_PATH = layout_build.DATA_DIR / "audio_build.log"
LOCK_STALE = 120  # 秒；计算进程每算一批就刷新一次锁
RELOAD_EVERY = 20  # 秒；星云这边最多隔这么久看一次有没有新算好的向量

_lock = threading.Lock()
_model_lock = threading.Lock()
_model = None
_index: dict | None = None
_checked = 0.0


def model_dir() -> Path:
    """只存音频那一半（约 110 MB），文字部分用不到。"""
    return appconfig.ROOT / "models" / "laion--clap-htsat-unfused-audio"


def load_model():
    import torch
    from transformers import ClapAudioModelWithProjection, ClapFeatureExtractor

    local = model_dir()
    if (local / "model.safetensors").is_file() and (local / "preprocessor_config.json").is_file():
        model = ClapAudioModelWithProjection.from_pretrained(str(local)).eval()
        extractor = ClapFeatureExtractor.from_pretrained(str(local))
    else:
        endpoint = appconfig.get().hf_endpoint
        if endpoint:
            os.environ["HF_ENDPOINT"] = endpoint
        model = ClapAudioModelWithProjection.from_pretrained(MODEL).eval()
        extractor = ClapFeatureExtractor.from_pretrained(MODEL)
        tmp = local.with_name(local.name + ".saving")
        try:
            model.save_pretrained(str(tmp))
            extractor.save_pretrained(str(tmp))
            os.replace(tmp, local)
        except OSError as exc:  # 存不下来也不影响这次使用
            print(f"[audio] 模型没能存到项目目录：{exc}", flush=True)
    torch.set_grad_enabled(False)
    return model, extractor


def read_clip(path: str) -> np.ndarray | None:
    """读开头一段，转单声道 48k。读不了返回 None。"""
    import soundfile as sf

    with sf.SoundFile(path) as f:
        sr = f.samplerate
        n = min(f.frames, int(sr * (CLIP_SEC + LEAD_MAX_SEC)))
        x = f.read(n, dtype="float32", always_2d=True).mean(axis=1)
    loud = np.flatnonzero(np.abs(x) > SILENCE)
    start = min(int(loud[0]), int(sr * LEAD_MAX_SEC)) if loud.size else 0
    x = x[start:start + int(sr * CLIP_SEC)]
    if x.size < 32:
        return None
    if sr != SR:
        import torch
        import torchaudio.functional as F

        x = F.resample(torch.from_numpy(np.ascontiguousarray(x)), sr, SR).numpy()
    return np.ascontiguousarray(x, dtype=np.float32)


def features(extractor, wave: np.ndarray):
    """单个文件的梅尔频谱，可以在读文件的线程里先算好。"""
    out = extractor([wave], sampling_rate=SR, return_tensors="np")
    return out["input_features"][0], out["is_longer"][0]


def encode_features(model, feats: list) -> np.ndarray:
    import torch

    with torch.no_grad():
        inputs = {
            "input_features": torch.from_numpy(np.stack([f for f, _l in feats])),
            "is_longer": torch.from_numpy(np.stack([l for _f, l in feats])),
        }
        emb = model(**inputs).audio_embeds
        return torch.nn.functional.normalize(emb.float(), dim=-1).numpy()


def encode(model, extractor, waves: list[np.ndarray]) -> np.ndarray:
    import torch

    with torch.no_grad():
        inputs = extractor(waves, sampling_rate=SR, return_tensors="pt")
        emb = model(**inputs).audio_embeds
        return torch.nn.functional.normalize(emb.float(), dim=-1).numpy()


def connect_store() -> sqlite3.Connection:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(DB_PATH, timeout=30)
    con.execute("PRAGMA journal_mode=WAL")
    # row = -1 表示这个文件读不了，文件不变就不再重试
    con.execute("CREATE TABLE IF NOT EXISTS vec (path TEXT PRIMARY KEY, size INTEGER, mtime INTEGER, row INTEGER NOT NULL)")
    return con


def path_key(path: str) -> str:
    return path.replace("/", "\\").lower()


# ---------- 后台计算进程的状态 ----------

def read_progress() -> dict:
    try:
        return json.loads(PROGRESS_PATH.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def running() -> bool:
    try:
        return time.time() - LOCK_PATH.stat().st_mtime < LOCK_STALE
    except OSError:
        return False


def start_build() -> bool:
    """起一个独立的后台进程去算。已经在算就不重复起。"""
    if running():
        return False
    try:
        STOP_PATH.unlink()
    except OSError:
        pass
    python = Path(appconfig.get().python or sys.executable)
    windowless = python.with_name("pythonw.exe")
    exe = str(windowless if windowless.is_file() else python)
    LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
    log = open(LOG_PATH, "a", encoding="utf-8")
    flags = 0
    if os.name == "nt":
        flags = subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.CREATE_NO_WINDOW
    subprocess.Popen(
        [exe, "-W", "ignore", "-X", "utf8", str(appconfig.ROOT / "audio_build.py")],
        cwd=str(appconfig.ROOT), stdout=log, stderr=log, stdin=subprocess.DEVNULL,
        creationflags=flags, close_fds=True,
    )
    log.close()
    return True


def stop_build() -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    STOP_PATH.write_text("stop", encoding="utf-8")


def resume_if_interrupted() -> None:
    """上次没算完、也不是用户点的暂停（比如关机了），星云启动时接着算。"""
    import deps

    if deps.missing_message("按声音找相似"):
        return
    progress = read_progress()
    if progress.get("phase") in {"model", "encode"} and not running():
        start_build()


# ---------- 星云这边：读向量、找相似 ----------

def _store_stamp() -> tuple:
    parts = []
    for path in (DB_PATH, DB_PATH.with_name(DB_PATH.name + "-wal"), VEC_PATH):
        try:
            st = path.stat()
            parts.append((st.st_size, st.st_mtime_ns))
        except OSError:
            parts.append(None)
    return tuple(parts)


_sfx_cache: dict = {"stamp": None, "files": {}}


def _sfx_files() -> dict:
    """素材索引里 路径 → (id, size, mtime)。素材索引不变就不重读（29 万条要 2 秒）。"""
    stamp = layout_build.SFX_DB.stat().st_mtime_ns
    if _sfx_cache["stamp"] != stamp:
        src = sqlite3.connect(layout_build.SFX_DB)
        try:
            rows = src.execute("SELECT id, path, size, mtime FROM sfx").fetchall()
        finally:
            src.close()
        _sfx_cache["files"] = {path_key(path or ""): (file_id, size, mtime) for file_id, path, size, mtime in rows}
        _sfx_cache["stamp"] = stamp
    return _sfx_cache["files"]


def _load(force: bool = False) -> dict | None:
    """把已算好的向量对到当前素材索引的 id 上。隔 RELOAD_EVERY 秒才检查一次有没有变化。"""
    global _index, _checked
    with _lock:
        now = time.time()
        if not force and _index is not None and now - _checked < RELOAD_EVERY:
            return _index
        _checked = now
        if not DB_PATH.exists() or not VEC_PATH.exists():
            _index = None
            return None
        stamp = (_store_stamp(), layout_build.SFX_DB.stat().st_mtime_ns if layout_build.SFX_DB.exists() else 0)
        if _index is not None and _index["stamp"] == stamp:
            return _index
        con = connect_store()
        try:
            stored = {path: (size, mtime, row) for path, size, mtime, row in con.execute("SELECT path, size, mtime, row FROM vec")}
        finally:
            con.close()
        size = VEC_PATH.stat().st_size
        count = size // ROW_BYTES
        old = _index["vectors"] if _index is not None else None
        if old is not None and 0 < len(old) <= count:
            # 计算进程只往后追加，只读新增的那部分
            with open(VEC_PATH, "rb") as f:
                f.seek(len(old) * ROW_BYTES)
                extra = np.frombuffer(f.read((count - len(old)) * ROW_BYTES), dtype=np.float16)
            vectors = np.concatenate([old, extra.reshape(-1, DIM)]) if extra.size else old
        else:
            vectors = np.fromfile(VEC_PATH, dtype=np.float16, count=count * DIM).reshape(count, DIM)
        count = len(vectors)
        files = _sfx_files()
        ids, picked = [], []
        for key, (size, mtime, row) in stored.items():
            if row < 0 or row >= count:
                continue
            current = files.get(key)
            if current is None or current[1] != size or current[2] != mtime:
                continue
            ids.append(current[0])
            picked.append(row)
        ids_arr = np.asarray(ids, dtype=np.int64)
        _index = {
            "stamp": stamp,
            "vectors": vectors,
            "ids": ids_arr,
            "rows": np.asarray(picked, dtype=np.int64),
            "pos": {int(file_id): i for i, file_id in enumerate(ids)},
            "total": len(files),
            "done": len(ids),
        }
        return _index


def _counts() -> tuple[int, int]:
    """(已算好的文件数, 素材总数)。只数数，不读向量，给进度显示用。"""
    done = total = 0
    if DB_PATH.exists():
        try:
            con = connect_store()
            done = con.execute("SELECT count(*) FROM vec WHERE row >= 0").fetchone()[0]
            con.close()
        except sqlite3.Error:
            pass
    if layout_build.SFX_DB.exists():
        try:
            con = sqlite3.connect(layout_build.SFX_DB)
            total = con.execute("SELECT count(*) FROM sfx").fetchone()[0]
            con.close()
        except sqlite3.Error:
            pass
    return done, total


def status() -> dict:
    progress = read_progress()
    done, total = _counts()
    return {
        "running": running(),
        "phase": progress.get("phase") or "idle",
        "message": progress.get("message") or "",
        "done": min(done, total) if total else done,
        "total": total,
        "failed": int(progress.get("failed") or 0),
        "rate": progress.get("rate"),
        "eta_s": progress.get("eta_s"),
    }


def _model_for_query():
    global _model
    with _model_lock:
        if _model is None:
            _model = load_model()
        return _model


def _query_vector(index: dict | None, file_id: int, path: str) -> np.ndarray | None:
    """有算好的向量就直接用；这个文件还没算到时，现场算一个（第一次要加载模型，几秒钟）。"""
    if index is not None:
        pos = index["pos"].get(int(file_id))
        if pos is not None:
            return np.asarray(index["vectors"][index["rows"][pos]], dtype=np.float32)
    if not path or not os.path.isfile(path):
        return None
    wave = read_clip(path)
    if wave is None:
        return None
    model, extractor = _model_for_query()
    with _model_lock:
        return encode(model, extractor, [wave])[0].astype(np.float32)


def scores_for(file_id: int, path: str) -> tuple[np.ndarray, np.ndarray] | None:
    """返回 (ids, 相似度)，覆盖所有已算好向量的文件（含它自己，调用方去掉）。"""
    index = _load()
    query = _query_vector(index, file_id, path)
    if query is None or index is None or index["done"] == 0:
        return None
    vectors = index["vectors"]
    by_row = np.empty(len(vectors), dtype=np.float32)
    step = 65536
    for start in range(0, len(vectors), step):
        by_row[start:start + step] = vectors[start:start + step].astype(np.float32) @ query
    return index["ids"], by_row[index["rows"]]


def vectors_for(file_ids: list[int]) -> np.ndarray | None:
    """取一批文件的声音向量（float32），顺序同 file_ids。有文件没算到时返回 None。"""
    index = _load()
    if index is None:
        return None
    pos = [index["pos"].get(int(file_id)) for file_id in file_ids]
    if any(p is None for p in pos):
        return None
    rows = index["rows"][np.asarray(pos, dtype=np.int64)]
    return np.asarray(index["vectors"][rows], dtype=np.float32)
