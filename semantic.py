"""跨语言语义检索。

用多语言向量把中文意思对上英文文件名和文件夹。
索引缓存在 data/semantic/，素材库没变就不用重算。
"""

from __future__ import annotations

import json
import os
import re
import sqlite3
import threading
import time
from pathlib import Path, PureWindowsPath

import numpy as np

import appconfig
import layout_build

SFX_DB = layout_build.SFX_DB
DATA_DIR = layout_build.DATA_DIR / "semantic"
META_PATH = DATA_DIR / "meta.json"
VECTOR_PATH = DATA_DIR / "vectors.npy"
ID_PATH = DATA_DIR / "ids.npy"
TEXT_VERSION = "2"
DIM = 384
BATCH = 64
TOP_K = 200
MIN_SCORE = 0.82

_STOP = {
    "wav", "wave", "aif", "aiff", "flac", "mp3", "ogg", "m4a", "aac", "wma",
    "sfx", "audio", "sound", "sounds", "sample", "samples", "file", "files",
    "stereo", "mono", "designed", "raw", "processed", "mastered",
    "b00m", "boom", "uw", "amb", "ambisonics", "ambisonic",
    "24bit", "32bit", "16bit", "96k", "48k", "192k", "44k", "44100", "48000",
    "the", "and", "with", "from", "vol", "volume", "cd", "track", "tracks",
    "source", "bit", "bits", "float", "khz", "hz", "version", "update",
    "part", "parts", "library", "series", "general", "various",
}

_CAMEL = re.compile(r"(?<=[a-z0-9])(?=[A-Z])|(?<=[A-Za-z])(?=\d)|(?<=\d)(?=[A-Za-z])")
_JUNK_ALBUM = re.compile(r"copyright|distributed|all rights|splice|exclusively", re.I)

_lock = threading.Lock()
_encode_lock = threading.Lock()
_model = None
_loaded_model = ""
_index = None
_job = 0
_status = {
    "ready": False,
    "phase": "idle",
    "progress": 0.0,
    "message": "语义索引未建立",
    "error": None,
    "count": 0,
}


def status() -> dict:
    with _lock:
        return dict(_status)


def _set(**kwargs) -> None:
    with _lock:
        _status.update(kwargs)


def has_cjk(text: str) -> bool:
    return any("\u4e00" <= ch <= "\u9fff" for ch in text)


def _keep_token(token: str) -> bool:
    if token.casefold() in _STOP or token.isdigit() or len(token) <= 1:
        return False
    if any("\u4e00" <= char <= "\u9fff" for char in token):
        return True
    letters = [char for char in token if char.isalpha()]
    if not letters:
        return False
    vowels = sum(char.lower() in "aeiou" for char in letters)
    return vowels > 0 or len(letters) > 6


def _tokens(text: str) -> list[str]:
    cleaned = _CAMEL.sub(" ", text.replace("_", " ").replace("-", " ").replace(".", " ").replace("&", " "))
    return [token for token in cleaned.split() if _keep_token(token)]


def searchable_text(path: str, album: str | None) -> str:
    pure = PureWindowsPath(path or "")
    name_tokens = _tokens(pure.stem)[:14]
    parent_tokens = _tokens(pure.parent.name) if pure.parent.name else []
    cjk_count = sum(1 for token in parent_tokens for char in token if "\u4e00" <= char <= "\u9fff")
    if len(parent_tokens) > 6 or cjk_count > 10:
        parent_tokens = []
    else:
        parent_tokens = parent_tokens[:4]
    pieces = []
    if name_tokens:
        pieces.append(" ".join(name_tokens))
    if parent_tokens:
        pieces.append(" ".join(parent_tokens))
    album = (album or "").strip()
    if album and not _JUNK_ALBUM.search(album):
        album_tokens = _tokens(album)[:8]
        if album_tokens:
            pieces.append(" ".join(album_tokens))
    text = " ".join(pieces).strip()
    return text[:220] or pure.stem[:220]


def passage(text: str) -> str:
    return "passage: " + text


def query_text(text: str) -> str:
    return "query: " + text.strip()


def _active_paths() -> tuple[Path, Path]:
    if not META_PATH.exists():
        return VECTOR_PATH, ID_PATH
    try:
        meta = json.loads(META_PATH.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return VECTOR_PATH, ID_PATH
    vectors = DATA_DIR / str(meta.get("vectors") or VECTOR_PATH.name)
    ids = DATA_DIR / str(meta.get("ids") or ID_PATH.name)
    return vectors, ids


def _release_index() -> None:
    global _index
    _index = None
    import gc
    gc.collect()


def _replace_retry(src: Path, dest: Path) -> Path:
    """Windows 上目标文件若仍被内存映射，覆盖会报拒绝访问。先放开映射，仍失败就换一个文件名。"""
    _release_index()
    for _ in range(6):
        try:
            os.replace(src, dest)
            return dest
        except PermissionError:
            time.sleep(0.25)
            _release_index()
    stamped = dest.with_name(f"{dest.stem}.{time.time_ns()}{dest.suffix}")
    os.replace(src, stamped)
    return stamped


def _source_mtime() -> int:
    return SFX_DB.stat().st_mtime_ns


def cache_valid() -> bool:
    vectors, ids = _active_paths()
    if not META_PATH.exists() or not vectors.exists() or not ids.exists() or not SFX_DB.exists():
        return False
    try:
        meta = json.loads(META_PATH.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return False
    return (
        meta.get("model") == appconfig.get().semantic_model
        and meta.get("text_version") == TEXT_VERSION
        and meta.get("dim") == DIM
        and int(meta.get("source_mtime_ns") or 0) == _source_mtime()
        and int(meta.get("count") or 0) > 0
    )


def ensure_async(force: bool = False) -> None:
    global _job
    with _lock:
        busy = _status.get("phase") in {"read", "model", "encode"}
        if busy and not force:
            return
        _job += 1
        job = _job
    if not force and cache_valid():
        try:
            _load_index()
            _set_job(job, ready=True, phase="ready", progress=1, message="语义检索已就绪", error=None, count=int(_index["count"]))
            return
        except Exception as exc:  # noqa: BLE001
            _set_job(job, ready=False, phase="error", message="语义索引读取失败", error=str(exc))
    _set_job(job, ready=False, phase="read", message="准备建立语义索引…", progress=0.01, error=None)
    threading.Thread(target=_build, args=(job,), daemon=True).start()


def _set_job(job: int, **kwargs) -> bool:
    with _lock:
        if _job != job:
            return False
        _status.update(kwargs)
        return True


def _get_model():
    global _model, _loaded_model
    name = appconfig.get().semantic_model
    endpoint = appconfig.get().hf_endpoint
    if endpoint:
        os.environ["HF_ENDPOINT"] = endpoint
    elif not os.environ.get("HF_ENDPOINT"):
        os.environ["HF_ENDPOINT"] = "https://hf-mirror.com"
    if _model is not None and _loaded_model == name:
        return _model
    _set(phase="model", message="正在加载多语言模型，首次会下载…", progress=0.02)
    import torch
    from sentence_transformers import SentenceTransformer

    torch.set_num_threads(max(1, min(8, os.cpu_count() or 4)))
    _model = SentenceTransformer(name, device="cpu")
    _loaded_model = name
    return _model


def _encode(texts: list[str]):
    model = _get_model()
    with _encode_lock:
        return model.encode(
            texts,
            batch_size=BATCH,
            normalize_embeddings=True,
            convert_to_numpy=True,
            show_progress_bar=False,
        )


def _build(job: int) -> None:
    def report(**kwargs) -> bool:
        return _set_job(job, **kwargs)

    if not SFX_DB.exists():
        report(ready=False, phase="error", message="找不到素材索引", error=str(SFX_DB))
        return
    try:
        if not report(phase="read", message="正在读取素材名称…", progress=0.04):
            return
        src = sqlite3.connect(SFX_DB)
        rows = src.execute("SELECT id, path, album FROM sfx").fetchall()
        src.close()
        total = len(rows)
        if total == 0:
            report(ready=False, phase="error", message="素材索引是空的", error="empty")
            return
        texts = [passage(searchable_text(path or "", album)) for _, path, album in rows]
        ids = np.asarray([row[0] for row in rows], dtype=np.int32)
        if not report(phase="encode", message=f"正在为 {total:,} 条素材建立语义索引", progress=0.08):
            return
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        vector_tmp = DATA_DIR / "vectors.build.npy"
        id_tmp = DATA_DIR / "ids.build.npy"
        if vector_tmp.exists():
            vector_tmp.unlink()
        if id_tmp.exists():
            id_tmp.unlink()
        vectors = np.lib.format.open_memmap(vector_tmp, mode="w+", dtype=np.float16, shape=(total, DIM))
        done = 0
        while done < total:
            if _job != job:
                del vectors
                return
            end = min(done + BATCH * 8, total)
            embedded = _encode(texts[done:end])
            if embedded.shape[1] != DIM:
                raise RuntimeError(f"向量维度是 {embedded.shape[1]}，不是 {DIM}")
            vectors[done:end] = embedded.astype(np.float16)
            done = end
            report(
                phase="encode",
                progress=0.08 + 0.9 * done / total,
                message=f"语义索引 {done:,}/{total:,}",
            )
        vectors.flush()
        del vectors
        if _job != job:
            return
        np.save(id_tmp, ids)
        vector_file = _replace_retry(vector_tmp, VECTOR_PATH)
        id_file = _replace_retry(id_tmp, ID_PATH)
        meta = {
            "model": appconfig.get().semantic_model,
            "text_version": TEXT_VERSION,
            "dim": DIM,
            "count": total,
            "source_mtime_ns": _source_mtime(),
            "vectors": vector_file.name,
            "ids": id_file.name,
        }
        META_PATH.write_text(json.dumps(meta), encoding="utf-8")
        _load_index()
        report(ready=True, phase="ready", progress=1, message="语义检索已就绪", error=None, count=total)
        print(f"[semantic] indexed {total} files", flush=True)
    except Exception as exc:  # noqa: BLE001
        report(ready=False, phase="error", message="语义索引失败", error=str(exc), progress=0)
        print(f"[semantic] build failed: {exc}", flush=True)


def _load_index() -> None:
    global _index
    vectors_path, ids_path = _active_paths()
    vectors = np.load(vectors_path, mmap_mode="r")
    ids = np.load(ids_path, mmap_mode="r")
    if len(ids) != len(vectors):
        raise RuntimeError("语义索引文件对不上")
    _index = {"vectors": vectors, "ids": ids, "count": len(ids)}


def search(text: str, limit: int = TOP_K) -> list[tuple[int, float]]:
    text = (text or "").strip()
    if len(text) < 1 or _index is None or not status().get("ready"):
        return []
    query = _encode([query_text(text)])[0].astype(np.float32)
    vectors = _index["vectors"]
    scores = np.empty(len(vectors), dtype=np.float32)
    step = 65536
    for start in range(0, len(vectors), step):
        block = vectors[start:start + step].astype(np.float32)
        scores[start:start + step] = block @ query
    count = min(limit, len(scores))
    if count <= 0:
        return []
    if count == len(scores):
        picked = np.argsort(scores)[::-1]
    else:
        picked = np.argpartition(scores, -count)[-count:]
        picked = picked[np.argsort(scores[picked])[::-1]]
    hits = []
    ids = _index["ids"]
    for index in picked:
        score = float(scores[index])
        hits.append((int(ids[index]), round(score, 4)))
    hits.sort(key=lambda item: item[1], reverse=True)
    if not hits:
        return []
    floor = max(MIN_SCORE, hits[0][1] - 0.05)
    return [item for item in hits if item[1] >= floor]


def merge(text: str, fts_ids: list[int], semantic_hits: list[tuple[int, float]]) -> list[int]:
    semantic = {file_id: score for file_id, score in semantic_hits}
    fts_score = {file_id: 1 / (1 + index / 30) for index, file_id in enumerate(fts_ids)}
    cjk = has_cjk(text)
    ranked = []
    for file_id in set(fts_score) | set(semantic):
        keyword = fts_score.get(file_id, 0.0)
        meaning = semantic.get(file_id, 0.0)
        if cjk:
            score = 0.84 * meaning + 0.16 * keyword
        else:
            score = 0.22 * meaning + 0.78 * keyword
        if keyword and meaning:
            score += 0.06
        ranked.append((score, file_id))
    ranked.sort(key=lambda item: item[0], reverse=True)
    return [file_id for _, file_id in ranked[:8000]]
