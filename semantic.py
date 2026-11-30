"""跨语言语义检索。

用多语言向量把中文意思对上英文文件名和文件夹。
索引缓存在 data/semantic/，素材库没变就不用重算。
"""

from __future__ import annotations

import hashlib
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


def _model_dir(name: str) -> Path:
    """每个模型一份向量目录，换模型时可以先在后台建好新的，旧的照常用。"""
    return layout_build.DATA_DIR / ("semantic_" + name.split("/")[-1])


def _use_model_dir() -> None:
    global DATA_DIR, META_PATH, VECTOR_PATH, ID_PATH, KEY_PATH, LOCK_PATH
    DATA_DIR = _model_dir(appconfig.get().semantic_model)
    META_PATH = DATA_DIR / "meta.json"
    VECTOR_PATH = DATA_DIR / "vectors.npy"
    ID_PATH = DATA_DIR / "ids.npy"
    KEY_PATH = DATA_DIR / "keys.npy"
    LOCK_PATH = DATA_DIR / "build.lock"


_use_model_dir()
LOCK_STALE = 180  # 秒；建索引的进程每算一批就刷新一次锁
TEXT_VERSION = "2"
# 每个模型的查询/文本前缀、向量维度和相似度门槛。门槛按 2 万个抽样文件和 36 个中文查询定：
# 只留和第一名差 window 以内、且不低于 min_score 的结果。
PROFILES = {
    "ibm-granite/granite-embedding-311m-multilingual-r2": {
        "query": "", "passage": "", "dim": 768, "min_score": 0.82, "window": 0.05,
    },
}
DEFAULT_PROFILE = {"query": "", "passage": "", "dim": None, "min_score": 0.82, "window": 0.05}
MAX_SEQ = 128  # 文件名文本最多 220 个字符，截到 128 个词元足够
BATCH = 64
TOP_K = 200
# 旧索引没有存文本指纹时，抽样核对旧向量还对不对得上现在的素材。每隔多少行抽一条。
MIGRATE_STRIDE = 25
MIGRATE_MIN_COS = 0.995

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


def _profile() -> dict:
    return PROFILES.get(appconfig.get().semantic_model, DEFAULT_PROFILE)


def _dim() -> int:
    dim = _profile()["dim"]
    return int(dim) if dim else int(_get_model().get_sentence_embedding_dimension())


def passage(text: str) -> str:
    return _profile()["passage"] + text


def query_text(text: str) -> str:
    return _profile()["query"] + text.strip()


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
        and meta.get("dim") == _dim()
        and int(meta.get("source_mtime_ns") or 0) == _source_mtime()
        and int(meta.get("count") or 0) > 0
    )


def ensure_async(force: bool = False) -> None:
    global _job
    import deps

    missing = deps.missing_message("语义检索")
    if missing:
        _set(ready=False, phase="error", message="语义检索没开：缺依赖，只能用关键词搜索", error=missing, progress=0)
        return
    with _lock:
        busy = _status.get("phase") in {"read", "model", "encode"}
        if busy and not force:
            return
        _job += 1
        job = _job
        _use_model_dir()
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


def _local_model_dir(name: str) -> Path:
    """模型放在项目的 models\\ 里，整个文件夹带走就不用重新下载。"""
    return appconfig.ROOT / "models" / name.replace("/", "--")


def _save_local(model, target: Path) -> None:
    tmp = target.with_name(target.name + ".saving")
    try:
        if tmp.exists():
            import shutil

            shutil.rmtree(tmp)
        model.save(str(tmp))
        os.replace(tmp, target)
    except Exception as exc:  # noqa: BLE001 - 存不下来也不影响这次使用
        print(f"[semantic] 模型没能存到项目目录：{exc}", flush=True)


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
    local = _local_model_dir(name)
    have_local = (local / "modules.json").is_file()
    _set(
        phase="model",
        message="正在加载多语言模型…" if have_local else "正在加载多语言模型，首次会下载…",
        progress=0.02,
    )
    import torch
    from sentence_transformers import SentenceTransformer

    torch.set_num_threads(max(1, min(8, os.cpu_count() or 4)))
    if have_local:
        _model = SentenceTransformer(str(local), device="cpu")
    else:
        _model = SentenceTransformer(name, device="cpu")
        _save_local(_model, local)
    _model.max_seq_length = min(MAX_SEQ, _model.max_seq_length or MAX_SEQ)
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


def _text_key(text: str) -> int:
    """向量只取决于这段文本，用文本指纹判断旧向量能不能复用。"""
    return int.from_bytes(hashlib.blake2b(text.encode("utf-8"), digest_size=8).digest(), "little", signed=True)


def _reuse_old(vectors, keys, ids, texts) -> "np.ndarray":
    """把旧索引里还能用的向量拷进新的 vectors，返回哪些行已经填好。

    有旧指纹时按文本指纹对应，和文件编号无关。旧索引没有指纹（第一次升级）时，
    只能按编号对应，再按块抽样重算核对，对不上的块整块重算。
    """
    total = len(keys)
    filled = np.zeros(total, dtype=bool)
    if not META_PATH.exists():
        return filled
    try:
        meta = json.loads(META_PATH.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return filled
    if (
        meta.get("model") != appconfig.get().semantic_model
        or meta.get("text_version") != TEXT_VERSION
        or meta.get("dim") != _dim()
    ):
        return filled
    old_vectors_path, old_ids_path = _active_paths()
    old_keys_path = DATA_DIR / str(meta.get("keys") or "")
    if not old_vectors_path.is_file() or not old_ids_path.is_file():
        return filled
    try:
        old_vectors = np.load(old_vectors_path, mmap_mode="r")
        if old_vectors.shape[1:] != (_dim(),):
            return filled
        if meta.get("keys") and old_keys_path.is_file():
            old_keys = np.load(old_keys_path)
            if len(old_keys) != len(old_vectors):
                return filled
            position = {int(key): row for row, key in enumerate(old_keys.tolist())}
            src = np.fromiter((position.get(int(key), -1) for key in keys.tolist()), dtype=np.int64, count=total)
        else:
            old_ids = np.load(old_ids_path)
            if len(old_ids) != len(old_vectors):
                return filled
            position = {int(file_id): row for row, file_id in enumerate(old_ids.tolist())}
            src = np.fromiter((position.get(int(file_id), -1) for file_id in ids.tolist()), dtype=np.int64, count=total)
            src = _verify_by_sample(vectors, filled, src, old_vectors, texts)
        hit = np.flatnonzero(src >= 0)
        for start in range(0, len(hit), 65536):
            rows = hit[start:start + 65536]
            vectors[rows] = old_vectors[src[rows]]
        filled[hit] = True
        return filled
    except Exception as exc:  # noqa: BLE001 - 复用失败就全量重算，不影响结果
        print(f"[semantic] reuse skipped: {exc}", flush=True)
        filled[:] = False
        return filled
    finally:
        old_vectors = None  # noqa: F841 - 放开内存映射，后面要替换这个文件


def _verify_by_sample(vectors, filled, src, old_vectors, texts):
    """旧索引只能按编号对应时，按块核对：每块重算首尾两条，和旧向量几乎一样才整块复用。"""
    total = len(src)
    blocks = []
    samples = []
    for start in range(0, total, MIGRATE_STRIDE):
        end = min(start + MIGRATE_STRIDE, total) - 1
        if (src[start:end + 1] < 0).any():
            src[start:end + 1] = -1
            continue
        picks = [start] if start == end else [start, end]
        blocks.append((start, end, len(samples), len(picks)))
        samples.extend(picks)
    if not samples:
        return src
    _set(phase="encode", message=f"正在核对旧的语义索引（抽样 {len(samples):,} 条）…")
    fresh = np.empty((len(samples), _dim()), dtype=np.float32)
    for start in range(0, len(samples), BATCH * 8):
        chunk = samples[start:start + BATCH * 8]
        fresh[start:start + len(chunk)] = _encode([texts[i] for i in chunk])
    rows = np.asarray(samples, dtype=np.int64)
    old = np.asarray(old_vectors[src[rows]], dtype=np.float32)
    cos = np.sum(fresh * old, axis=1) / (np.linalg.norm(fresh, axis=1) * np.linalg.norm(old, axis=1) + 1e-12)
    vectors[rows] = fresh.astype(np.float16)
    filled[rows] = True
    rejected = 0
    for start, end, offset, count in blocks:
        if (cos[offset:offset + count] < MIGRATE_MIN_COS).any():
            src[start:end + 1] = -1
            rejected += 1
    src[rows] = -1  # 抽样行已经用新算的向量
    print(f"[semantic] legacy check: {len(blocks) - rejected}/{len(blocks)} blocks reusable", flush=True)
    return src


def _cleanup_stale(keep: set[str]) -> None:
    for path in DATA_DIR.glob("*.npy"):
        if path.name in keep or ".build." in path.name:
            continue
        if path.name.split(".")[0] not in {"vectors", "ids", "keys"}:
            continue
        try:
            path.unlink()
        except OSError:
            pass


def _take_lock() -> bool:
    """同一时间只让一个进程建语义索引（比如后台单独在建，这时又打开了星云）。"""
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    for _ in range(2):
        try:
            fd = os.open(LOCK_PATH, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            os.write(fd, str(os.getpid()).encode())
            os.close(fd)
            return True
        except FileExistsError:
            try:
                if time.time() - LOCK_PATH.stat().st_mtime < LOCK_STALE:
                    return False
                LOCK_PATH.unlink()
            except OSError:
                pass
    return False


def _touch_lock() -> None:
    try:
        os.utime(LOCK_PATH)
    except OSError:
        pass


def _drop_lock() -> None:
    try:
        LOCK_PATH.unlink()
    except OSError:
        pass


def _wait_other(job: int) -> None:
    """别的进程在建时，等它建完再读结果。"""
    while _job == job:
        if cache_valid():
            try:
                _load_index()
                _set_job(job, ready=True, phase="ready", progress=1, message="语义检索已就绪",
                         error=None, count=int(_index["count"]))
            except Exception as exc:  # noqa: BLE001
                _set_job(job, ready=False, phase="error", message="语义索引读取失败", error=str(exc))
            return
        if not LOCK_PATH.exists() or time.time() - LOCK_PATH.stat().st_mtime >= LOCK_STALE:
            _build(job)
            return
        _set_job(job, ready=False, phase="encode", message="另一个进程正在建语义索引，建完自动可用")
        time.sleep(10)


def _build(job: int) -> None:
    if not _take_lock():
        _wait_other(job)
        return
    try:
        _build_locked(job)
    finally:
        _drop_lock()


def _build_locked(job: int) -> None:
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
        keys = np.asarray([_text_key(text) for text in texts], dtype=np.int64)
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        dim = _dim()
        vector_tmp = DATA_DIR / "vectors.build.npy"
        id_tmp = DATA_DIR / "ids.build.npy"
        key_tmp = DATA_DIR / "keys.build.npy"
        for tmp in (vector_tmp, id_tmp, key_tmp):
            if tmp.exists():
                tmp.unlink()
        vectors = np.lib.format.open_memmap(vector_tmp, mode="w+", dtype=np.float16, shape=(total, dim))
        if not report(phase="read", message="正在对比旧的语义索引…", progress=0.06):
            del vectors
            return
        reused = _reuse_old(vectors, keys, ids, texts)
        todo = np.flatnonzero(~reused)
        need = len(todo)
        print(f"[semantic] reuse {total - need:,}, encode {need:,}", flush=True)
        if not report(phase="encode", message=f"复用 {total - need:,} 条，需要计算 {need:,} 条", progress=0.08):
            del vectors
            return
        done = 0
        while done < need:
            if _job != job:
                del vectors
                return
            chunk = todo[done:done + BATCH * 8]
            embedded = _encode([texts[i] for i in chunk])
            if embedded.shape[1] != dim:
                raise RuntimeError(f"向量维度是 {embedded.shape[1]}，不是 {dim}")
            vectors[chunk] = embedded.astype(np.float16)
            done += len(chunk)
            _touch_lock()
            report(
                phase="encode",
                progress=0.08 + 0.9 * done / need,
                message=f"语义索引 {done:,}/{need:,}（复用 {total - need:,} 条）",
            )
        vectors.flush()
        del vectors
        if _job != job:
            return
        np.save(id_tmp, ids)
        np.save(key_tmp, keys)
        vector_file = _replace_retry(vector_tmp, VECTOR_PATH)
        id_file = _replace_retry(id_tmp, ID_PATH)
        key_file = _replace_retry(key_tmp, KEY_PATH)
        meta = {
            "model": appconfig.get().semantic_model,
            "text_version": TEXT_VERSION,
            "dim": dim,
            "count": total,
            "source_mtime_ns": _source_mtime(),
            "vectors": vector_file.name,
            "ids": id_file.name,
            "keys": key_file.name,
        }
        META_PATH.write_text(json.dumps(meta), encoding="utf-8")
        _cleanup_stale({vector_file.name, id_file.name, key_file.name})
        _load_index()
        report(ready=True, phase="ready", progress=1, message="语义检索已就绪", error=None, count=total)
        print(f"[semantic] indexed {total} files ({need} encoded)", flush=True)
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
    try:
        _encode([query_text("warm up")])  # 第一次编码要几秒，放在加载时做，免得第一次搜索卡住
    except Exception:  # noqa: BLE001 - 预热失败不影响正常搜索
        pass


def _dot(vectors, query: np.ndarray) -> np.ndarray:
    """所有向量和 query 的点积。torch 直接算 float16 比 numpy 先转 float32 快约 20 倍（29 万条约 0.03 秒）。"""
    try:
        import torch

        mat = torch.from_numpy(np.asarray(vectors))
        return torch.mv(mat, torch.from_numpy(np.asarray(query, dtype=mat.numpy().dtype))).float().numpy()
    except Exception:  # noqa: BLE001 - 没有 torch 或类型不支持时用 numpy 分块算
        scores = np.empty(len(vectors), dtype=np.float32)
        query = np.asarray(query, dtype=np.float32)
        step = 65536
        for start in range(0, len(vectors), step):
            scores[start:start + step] = vectors[start:start + step].astype(np.float32) @ query
        return scores


def search(text: str, limit: int = TOP_K) -> list[tuple[int, float]]:
    text = (text or "").strip()
    if len(text) < 1 or _index is None or not status().get("ready"):
        return []
    query = _encode([query_text(text)])[0].astype(np.float32)
    scores = _dot(_index["vectors"], query)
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
    profile = _profile()
    floor = max(profile["min_score"], hits[0][1] - profile["window"])
    return [item for item in hits if item[1] >= floor]


def similar(file_id: int, limit: int = TOP_K) -> list[tuple[int, float]] | None:
    """按语义向量找和某个文件最像的素材，不含它自己。文件不在索引里时返回 None。"""
    index = _index
    if index is None or not status().get("ready"):
        return None
    ids = index["ids"]
    where = np.flatnonzero(np.asarray(ids) == int(file_id))
    if where.size == 0:
        return None
    vectors = index["vectors"]
    query = np.asarray(vectors[int(where[0])], dtype=np.float32)
    scores = _dot(vectors, query)
    scores[where] = -1.0
    count = min(limit, len(scores) - where.size)
    if count <= 0:
        return []
    picked = np.argpartition(scores, -count)[-count:]
    picked = picked[np.argsort(scores[picked])[::-1]]
    return [(int(ids[i]), round(float(scores[i]), 4)) for i in picked]


def scores_for(file_id: int) -> tuple[np.ndarray, np.ndarray] | None:
    """按名字语义：这个文件和所有文件的相似度，返回 (ids, 相似度)。文件不在索引里时返回 None。"""
    index = _index
    if index is None or not status().get("ready"):
        return None
    ids = np.asarray(index["ids"])
    where = np.flatnonzero(ids == int(file_id))
    if where.size == 0:
        return None
    vectors = index["vectors"]
    query = np.asarray(vectors[int(where[0])], dtype=np.float32)
    scores = _dot(vectors, query)
    return ids, scores


def vectors_for(file_ids: list[int]) -> "np.ndarray | None":
    """取一批文件的语义向量（float32），顺序同 file_ids。索引没就绪或有文件不在索引里时返回 None。"""
    index = _index
    if index is None or not status().get("ready"):
        return None
    rows = index.get("rows")
    if rows is None:
        ids = np.asarray(index["ids"])
        rows = {int(file_id): row for row, file_id in enumerate(ids.tolist())}
        index["rows"] = rows
    picked = [rows.get(int(file_id)) for file_id in file_ids]
    if any(row is None for row in picked):
        return None
    return np.asarray(index["vectors"][np.asarray(picked, dtype=np.int64)], dtype=np.float32)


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
