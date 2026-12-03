"""音效星云本地服务。

启动：
    python serve.py
浏览器打开 http://127.0.0.1:8765/
"""

from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
import threading
import traceback
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlparse

import deps  # 只用标准库。先查必需的包，缺了把原因报给用户，不要只在日志里留一行 ImportError

if __name__ == "__main__":
    _problems = deps.fatal()
    if _problems:
        deps.report_fatal(_problems)
        sys.exit(1)

import numpy as np

import appconfig
import audio_sim
import layout_build
import results_layout
import library
import media_index
import semantic

HOST = "127.0.0.1"
PORT = 8765
WEB = Path(__file__).resolve().parent / "web"
SFX_DB = layout_build.SFX_DB
NEBULA_DB = layout_build.NEBULA_DB

SIMILAR_LIMIT = 200  # 找相似最多显示多少条（搜索结果仍按 results_layout.LIMIT）

AUDIO_TYPES = {
    ".wav": "audio/wav",
    ".wave": "audio/wav",
    ".aif": "audio/aiff",
    ".aiff": "audio/aiff",
    ".flac": "audio/flac",
    ".ogg": "audio/ogg",
    ".mp3": "audio/mpeg",
    ".m4a": "audio/mp4",
    ".aac": "audio/aac",
    ".wma": "audio/x-ms-wma",
}

status_lock = threading.Lock()
status = {
    "ready": False,
    "phase": "init",
    "message": "正在启动",
    "progress": 0.0,
    "error": None,
}
overview_cache: dict | None = None
overview_lock = threading.Lock()
build_lock = threading.Lock()


def log(message: str) -> None:
    print(message, flush=True)


def redirect_output_if_windowless() -> None:
    """用 pythonw 在后台跑时没有控制台，stdout/stderr 是 None，print 和库里的进度条都会出错。
    这时把输出写进 data\\serve.log（每次启动覆盖）。"""
    if sys.stdout is not None and sys.stderr is not None:
        return
    log_path = Path(__file__).resolve().parent / "data" / "serve.log"
    try:
        log_path.parent.mkdir(parents=True, exist_ok=True)
        stream = open(log_path, "w", encoding="utf-8", buffering=1)
    except OSError:
        stream = open(os.devnull, "w", encoding="utf-8")
    if sys.stdout is None:
        sys.stdout = stream
    if sys.stderr is None:
        sys.stderr = stream


def set_status(**kwargs) -> None:
    with status_lock:
        status.update(kwargs)


def snapshot_status() -> dict:
    with status_lock:
        current = dict(status)
    current["semantic"] = semantic.status()
    current["audio"] = audio_sim.status()
    current["deps"] = deps.check()
    current["config"] = appconfig.get().to_dict()
    return current


def connect_nebula() -> sqlite3.Connection:
    con = sqlite3.connect(NEBULA_DB)
    con.row_factory = sqlite3.Row
    return con


def connect_sfx() -> sqlite3.Connection:
    con = sqlite3.connect(str(SFX_DB))
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA query_only = ON")
    return con


def build_query(text: str) -> str | None:
    cleaned = []
    for raw in text.split():
        buf = []
        for ch in raw:
            if ch.isalnum() or ch in "_-":
                buf.append(ch)
            else:
                buf.append(" ")
        for sub in "".join(buf).split():
            if not sub:
                continue
            is_cjk = any(ord(ch) > 127 for ch in sub)
            if len(sub) >= 2 or (is_cjk and len(sub) >= 1):
                cleaned.append('"%s"*' % sub.lower().replace('"', ""))
    if not cleaned:
        return None
    return " AND ".join(cleaned)


def load_overview() -> dict:
    global overview_cache
    with overview_lock:
        if overview_cache is not None:
            return overview_cache
        con = connect_nebula()
        try:
            libs = []
            for row in con.execute(
                "SELECT name, label, hue, x, y, r, n, depth FROM library ORDER BY n DESC"
            ):
                libs.append({
                    "name": row["name"],
                    "label": row["label"],
                    "hue": row["hue"],
                    "x": round(row["x"], 2),
                    "y": round(row["y"], 2),
                    "r": round(row["r"], 2),
                    "n": row["n"],
                    "depth": row["depth"],
                })
            clusters = []
            min_x = min_y = float("inf")
            max_x = max_y = float("-inf")
            for row in con.execute(
                "SELECT id, db_name, name, label, x, y, r, n, hue, min_d, max_d FROM cluster"
            ):
                item = {
                    "id": row["id"],
                    "db": row["db_name"],
                    "name": row["name"],
                    "label": row["label"],
                    "x": round(row["x"], 2),
                    "y": round(row["y"], 2),
                    "r": round(row["r"], 2),
                    "n": row["n"],
                    "hue": row["hue"],
                    "min_d": round(row["min_d"] or 0, 3),
                    "max_d": round(row["max_d"] or 0, 3),
                }
                clusters.append(item)
                min_x = min(min_x, item["x"] - item["r"])
                max_x = max(max_x, item["x"] + item["r"])
                min_y = min(min_y, item["y"] - item["r"])
                max_y = max(max_y, item["y"] + item["r"])
            files = con.execute("SELECT value FROM meta WHERE key='files'").fetchone()
            overview_cache = {
                "files": int(files[0]) if files else 0,
                "libraries": libs,
                "clusters": clusters,
                "bounds": {
                    "minX": min_x, "minY": min_y, "maxX": max_x, "maxY": max_y,
                },
            }
            return overview_cache
        finally:
            con.close()


def clear_overview() -> None:
    global overview_cache
    with overview_lock:
        overview_cache = None


def run_build(force: bool) -> None:
    if not build_lock.acquire(blocking=False):
        return
    try:
        set_status(ready=False, phase="build", message="正在排布星云…", progress=0.02, error=None)
        clear_overview()

        def progress(phase: str, message: str, frac: float) -> None:
            set_status(phase=phase, message=message, progress=frac)

        layout_build.ensure_layout(progress, force=force)
        data = load_overview()
        set_status(
            ready=True,
            phase="done",
            message="星图已就绪",
            progress=1,
            error=None,
            files=data["files"],
            clusters=len(data["clusters"]),
            libraries=len(data["libraries"]),
        )
    except Exception as exc:  # noqa: BLE001 - surface build failures in the UI
        log(traceback.format_exc())
        set_status(ready=False, phase="error", message="排布失败", error=str(exc), progress=0)
    finally:
        build_lock.release()


def start_build(force: bool = False) -> None:
    set_status(ready=False, phase="build", message="正在排布星云…", progress=0.01, error=None)
    threading.Thread(target=run_build, args=(force,), daemon=True).start()


index_lock = threading.Lock()


def start_index_rebuild(reason: str = "正在扫描 Media Explorer…") -> bool:
    if not index_lock.acquire(blocking=False):
        return False

    def run() -> None:
        try:
            set_status(ready=False, phase="index", message=reason, progress=0.02, error=None)
            cfg = appconfig.get()
            media_index.build(
                cfg.reaper_root,
                cfg.sfx_db,
                progress=lambda message: set_status(phase="index", message=message),
            )
            clear_overview()

            def progress(phase: str, message: str, frac: float) -> None:
                set_status(phase=phase, message=message, progress=frac)

            layout_build.ensure_layout(progress, force=True)
            data = load_overview()
            set_status(
                ready=True,
                phase="done",
                message="素材索引和星图已重建",
                progress=1,
                error=None,
                files=data["files"],
                clusters=len(data["clusters"]),
                libraries=len(data["libraries"]),
            )
            semantic.ensure_async(force=True)
        except Exception as exc:  # noqa: BLE001
            log(traceback.format_exc())
            set_status(ready=False, phase="error", message="重建素材索引失败", error=str(exc))
        finally:
            index_lock.release()

    threading.Thread(target=run, daemon=True).start()
    return True


def lookup_file(file_id: int) -> sqlite3.Row | None:
    con = connect_sfx()
    try:
        return con.execute(
            "SELECT id, path, duration, samplerate, channels, db_name, album, comment, description "
            "FROM sfx WHERE id = ?",
            (file_id,),
        ).fetchone()
    finally:
        con.close()


def probe_wav(path: str) -> dict | None:
    """索引里缺时长时，从 WAV 头补上。只在打开单条详情时用。"""
    try:
        with open(path, "rb") as handle:
            if handle.read(4) != b"RIFF":
                return None
            handle.read(4)
            if handle.read(4) != b"WAVE":
                return None
            sample_rate = channels = byte_rate = None
            data_size = None
            while True:
                header = handle.read(8)
                if len(header) < 8:
                    break
                chunk = header[:4]
                size = int.from_bytes(header[4:8], "little")
                if chunk == b"fmt " and size >= 16:
                    fmt = handle.read(min(size, 64))
                    if size > len(fmt):
                        handle.seek(size - len(fmt), 1)
                    channels = int.from_bytes(fmt[2:4], "little")
                    sample_rate = int.from_bytes(fmt[4:8], "little")
                    byte_rate = int.from_bytes(fmt[8:12], "little")
                    if size % 2:
                        handle.seek(1, 1)
                elif chunk == b"data":
                    data_size = size
                    break
                else:
                    handle.seek(size + (size & 1), 1)
            if not sample_rate or not byte_rate or data_size is None:
                return None
            return {
                "duration": data_size / byte_rate,
                "samplerate": sample_rate,
                "channels": channels or 0,
            }
    except OSError:
        return None


def file_payload(row: sqlite3.Row, cluster_id: int | None = None) -> dict:
    path = row["path"] or ""
    exists = bool(path) and os.path.isfile(path)
    duration = float(row["duration"] or 0)
    sample_rate = int(row["samplerate"] or 0)
    channels = int(row["channels"] or 0)
    if exists and (duration <= 0 or sample_rate <= 0) and path.lower().endswith(".wav"):
        probed = probe_wav(path)
        if probed:
            duration = duration or probed["duration"]
            sample_rate = sample_rate or probed["samplerate"]
            channels = channels or probed["channels"]
    return {
        "id": row["id"],
        "path": path,
        "name": Path(path).name,
        "folder": str(Path(path).parent),
        "duration": round(duration, 3),
        "samplerate": sample_rate,
        "channels": channels,
        "db": row["db_name"] or "",
        "album": row["album"] or "",
        "comment": row["comment"] or "",
        "description": row["description"] or "",
        "exists": exists,
        "cluster_id": cluster_id,
        "favorite": bool(path) and library.is_favorite(path),
    }


def library_payload() -> dict:
    """收藏和最近插入，按路径换回当前索引里的文件。索引里已经没有的标成 missing。"""
    favs = library.favorite_paths()
    recent = library.recent_paths()
    paths = list(dict.fromkeys(favs + [p for p, _at in recent]))
    found: dict[str, sqlite3.Row] = {}
    con = connect_sfx()
    try:
        for path in paths:
            row = con.execute("SELECT id, path, duration, db_name FROM sfx WHERE path = ?", (path,)).fetchone()
            if row is not None:
                found[path] = row
    finally:
        con.close()
    clusters: dict[int, int] = {}
    ids = [row["id"] for row in found.values()]
    if ids and NEBULA_DB.exists():
        ncon = connect_nebula()
        try:
            for start in range(0, len(ids), 500):
                chunk = ids[start:start + 500]
                marks = ",".join("?" * len(chunk))
                for fid, cid in ncon.execute(
                    f"SELECT file_id, cluster_id FROM cluster_file WHERE file_id IN ({marks})", chunk
                ):
                    clusters[fid] = cid
        finally:
            ncon.close()

    def item(path: str, **extra) -> dict:
        row = found.get(path)
        base = {"path": path, "name": Path(path).name, **extra}
        if row is None:
            return {**base, "id": None, "missing": True}
        return {
            **base,
            "id": row["id"],
            "duration": round(float(row["duration"] or 0), 3),
            "db": row["db_name"] or "",
            "cluster_id": clusters.get(row["id"]),
            "missing": False,
        }

    return {
        "favorites": [item(p) for p in favs],
        "history": [item(p, at=at) for p, at in recent],
    }


def cluster_of(file_id: int) -> int | None:
    if not NEBULA_DB.exists():
        return None
    con = connect_nebula()
    try:
        row = con.execute(
            "SELECT cluster_id FROM cluster_file WHERE file_id = ?",
            (file_id,),
        ).fetchone()
        return int(row["cluster_id"]) if row else None
    finally:
        con.close()


def _filter_ids(ids: list[int], dbs: list[str], min_sec: float | None, max_sec: float | None) -> list[int]:
    if not ids or (not dbs and min_sec is None and max_sec is None):
        return ids
    allowed = set()
    con = connect_sfx()
    try:
        for offset in range(0, len(ids), 400):
            chunk = ids[offset:offset + 400]
            marks = ",".join("?" * len(chunk))
            sql = f"SELECT id, db_name, duration FROM sfx WHERE id IN ({marks})"
            for file_id, db_name, duration in con.execute(sql, chunk):
                if dbs and db_name not in dbs:
                    continue
                length = duration or 0
                if min_sec is not None and length < min_sec:
                    continue
                if max_sec is not None and length > max_sec:
                    continue
                allowed.add(int(file_id))
    finally:
        con.close()
    return [file_id for file_id in ids if file_id in allowed]


def search_files(text: str, dbs: list[str], min_sec: float | None, max_sec: float | None) -> dict:
    query = build_query(text)
    fts_ids: list[int] = []
    fts_total = 0
    fts_error = None
    if query:
        where = "WHERE sfx_fts MATCH ?"
        params: list = [query]
        if dbs:
            where += " AND s.db_name IN (%s)" % ",".join("?" * len(dbs))
            params.extend(dbs)
        if min_sec is not None:
            where += " AND s.duration >= ?"
            params.append(min_sec)
        if max_sec is not None:
            where += " AND s.duration <= ?"
            params.append(max_sec)
        base = "FROM sfx_fts JOIN sfx s ON s.id = sfx_fts.rowid " + where
        con = connect_sfx()
        try:
            fts_total = int(con.execute("SELECT count(*) " + base, params).fetchone()[0])
            rows = con.execute(
                "SELECT s.id, bm25(sfx_fts) AS rank " + base + " ORDER BY rank LIMIT 12000",
                params,
            ).fetchall()
            fts_ids = [int(row["id"]) for row in rows]
        except sqlite3.OperationalError as exc:
            fts_error = str(exc)
        finally:
            con.close()

    sem_state = semantic.status()
    sem_hits: list[tuple[int, float]] = []
    if sem_state.get("ready"):
        sem_hits = semantic.search(text, limit=results_layout.LIMIT)
        if dbs or min_sec is not None or max_sec is not None:
            allowed = set(_filter_ids([file_id for file_id, _score in sem_hits], dbs, min_sec, max_sec))
            sem_hits = [item for item in sem_hits if item[0] in allowed]
    ids = semantic.merge(text, fts_ids, sem_hits) if (fts_ids or sem_hits) else []
    if not ids:
        if not query and not semantic.has_cjk(text) and len(text.strip()) < 2:
            message = "请再多输入一点"
        elif not sem_state.get("ready"):
            message = sem_state.get("message") or "语义索引还在建立，中文检索稍后可用"
        elif fts_error:
            message = f"搜索失败：{fts_error}"
        else:
            message = "没有匹配"
        return {
            "total": 0,
            "returned": 0,
            "ids": [],
            "clusters": [],
            "error": message,
            "semantic_message": message if not sem_state.get("ready") else "",
        }

    fts_set = set(fts_ids)
    semantic_only = sum(1 for file_id, _score in sem_hits if file_id not in fts_set)
    semantic_message = ""
    if not sem_state.get("ready"):
        semantic_message = sem_state.get("message") or "语义索引还在建立"
    elif sem_hits:
        semantic_message = f"语义 {len(sem_hits)} 条"
    return hits_payload(ids, int(fts_total) + semantic_only, semantic_message, query=text)


def hits_payload(ids: list[int], total: int, semantic_message: str = "", seed_id: int | None = None,
                 query: str = "", group_by: str = "name") -> dict:
    """把一串文件编号换成前端要的形状：保留在星图上的文件，每个星团命中多少，以及结果视图的排布。"""
    places: dict[int, int] = {}
    cluster_names: dict[int, str] = {}
    lookup = ids + ([seed_id] if seed_id is not None else [])
    if NEBULA_DB.exists():
        neb = connect_nebula()
        try:
            for offset in range(0, len(lookup), 600):
                chunk = lookup[offset:offset + 600]
                marks = ",".join("?" * len(chunk))
                for row in neb.execute(
                    f"SELECT file_id, cluster_id FROM cluster_file WHERE file_id IN ({marks})",
                    chunk,
                ):
                    places[int(row["file_id"])] = int(row["cluster_id"])
            top = list({places[i] for i in ids[:results_layout.LIMIT] if i in places})
            for offset in range(0, len(top), 600):
                chunk = top[offset:offset + 600]
                marks = ",".join("?" * len(chunk))
                for row in neb.execute(f"SELECT id, name FROM cluster WHERE id IN ({marks})", chunk):
                    cluster_names[int(row["id"])] = row["name"] or ""
        finally:
            neb.close()

    hits: dict[int, int] = {}
    kept = []
    for file_id in ids:
        cluster_id = places.get(file_id)
        if cluster_id is None:
            continue
        hits[cluster_id] = hits.get(cluster_id, 0) + 1
        if len(kept) < 8000:
            kept.append(file_id)
    try:
        view = results_layout.build(kept, places, SFX_DB, seed_id=seed_id, cluster_names=cluster_names, query=query,
                                    group_by=group_by)
    except Exception:  # noqa: BLE001 - 结果视图排布失败时前端退回原来的高亮
        log(traceback.format_exc())
        view = None
    return {
        "total": int(total),
        "returned": len(kept),
        "ids": kept,
        "clusters": [{"id": cid, "hits": n} for cid, n in hits.items()],
        "semantic_message": semantic_message,
        "view": view,
    }


def _standardize(scores: np.ndarray) -> np.ndarray:
    """两种相似度的分布差很多（名字的普遍在 0.8 以上，声音的分得开），先各自换成标准分再加权。"""
    std = float(scores.std())
    return (scores - float(scores.mean())) / (std if std > 1e-6 else 1.0)


def similar_files(file_id: int, dbs: list[str], min_sec: float | None, max_sec: float | None,
                  use_name: bool = True, use_audio: bool = False, audio_weight: float = 0.5) -> dict:
    empty = {"total": 0, "returned": 0, "ids": [], "clusters": []}
    if not use_name and not use_audio:
        use_name = True
    name = None
    if use_name:
        if not semantic.status().get("ready"):
            return {**empty, "error": semantic.status().get("message") or "语义索引还没就绪"}
        name = semantic.scores_for(file_id)
        if name is None:
            return {**empty, "error": "语义索引里没有这个文件"}
    audio = None
    if use_audio:
        missing = deps.missing_message("按声音找相似")
        if missing:
            return {**empty, "error": missing}
        row = lookup_file(file_id)
        try:
            audio = audio_sim.scores_for(file_id, row["path"] if row is not None else "")
        except Exception as exc:  # noqa: BLE001 - 声音模型加载失败等
            log(traceback.format_exc())
            return {**empty, "error": f"按声音找相似失败：{exc}"}
        if audio is None:
            info = audio_sim.status()
            if not info["done"]:
                return {**empty, "error": "声音向量还没开始算，在侧栏底部「路径、依赖与重建」里点开始计算"}
            return {**empty, "error": "这个文件读不了，没法按声音找相似"}

    if name is not None and audio is not None:
        # 只在两边都有的文件里比；声音向量没算完时，没算到的文件不参与
        name_ids, name_scores = name
        audio_ids, audio_scores = audio
        pos = {int(fid): i for i, fid in enumerate(name_ids.tolist())}
        keep = np.asarray([pos.get(int(fid), -1) for fid in audio_ids.tolist()], dtype=np.int64)
        ok = keep >= 0
        ids_all = audio_ids[ok]
        w = min(1.0, max(0.0, audio_weight))
        scores = w * _standardize(audio_scores[ok]) + (1 - w) * _standardize(name_scores[keep[ok]])
        how = f"按名字和声音（声音占 {round(w * 100)}%）"
    elif audio is not None:
        ids_all, scores = audio
        how = "按声音"
    else:
        ids_all, scores = name
        how = "按名字"
    scores = np.asarray(scores, dtype=np.float32).copy()
    scores[ids_all == int(file_id)] = -np.inf
    # 多取一些，按素材库和时长筛完再截到结果视图的上限
    want = min(len(scores), results_layout.LIMIT * 6)
    if want <= 0:
        return {**empty, "error": "没有找到相似的素材"}
    picked = np.argpartition(scores, -want)[-want:]
    picked = picked[np.argsort(scores[picked])[::-1]]
    picked = picked[np.isfinite(scores[picked])]
    ids = _filter_ids([int(ids_all[i]) for i in picked], dbs, min_sec, max_sec)[:SIMILAR_LIMIT]
    if not ids:
        return {**empty, "error": "没有找到相似的素材"}
    message = f"{how}找相似，前 {len(ids)} 条"
    if audio is not None:
        info = audio_sim.status()
        if info["total"] and info["done"] < info["total"]:
            message += f"（声音向量已算 {info['done']:,}/{info['total']:,}，只在算好的里面找）"
    payload = hits_payload(ids, len(ids), message, seed_id=file_id,
                           group_by="audio" if audio is not None and name is None else "name")
    return payload


def insert_into_reaper(path: str, new_track: bool, fallback_length: float,
                       sel_start: float | None = None, sel_end: float | None = None) -> dict:
    missing = deps.missing_message("在浏览器里插入 REAPER")
    if missing:
        raise RuntimeError(missing + "。也可以从 REAPER 里运行 SFX_Nebula 打开星云，在那个窗口里插入不需要 reapy")
    import reapy
    from reapy import reascript_api as RPR

    if not reapy.dist_api_is_enabled():
        reapy.reconnect()
    if not reapy.dist_api_is_enabled():
        raise RuntimeError(
            "连不上 REAPER 里的 reapy 服务。请在 REAPER 动作列表里运行 "
            "「Custom: activate_reapy_server.py」，并确认 Web 控制面（端口 2307）已开启，然后再插入"
        )
    project = reapy.Project()
    stem = Path(path).stem[:64]
    with reapy.inside_reaper():
        project.begin_undo_block()
        try:
            selected = project.selected_tracks
            if new_track or not selected:
                track = project.add_track(index=project.n_tracks, name=stem)
            else:
                track = selected[0]
            pos = float(project.cursor_position)
            src = RPR.PCM_Source_CreateFromFile(path)
            if isinstance(src, (list, tuple)):
                src = src[0]
            if not src:
                raise RuntimeError("REAPER 无法打开这个文件")
            length, _, _ = RPR.GetMediaSourceLength(src, False)
            length = float(length or 0)
            if length <= 0:
                length = float(fallback_length or 0) or 1.0
            offset = 0.0
            if sel_start is not None and sel_end is not None:
                offset = max(0.0, min(float(sel_start), length))
                end = max(offset, min(float(sel_end), length))
                if end - offset >= 0.005:
                    length = end - offset
                else:
                    offset = 0.0
            item = track.add_item(start=pos, length=length)
            take = item.add_take()
            RPR.SetMediaItemTake_Source(take.id, src)
            if offset > 0:
                RPR.SetMediaItemTakeInfo_Value(take.id, "D_STARTOFFS", offset)
            RPR.UpdateItemInProject(item.id)
            RPR.SelectAllMediaItems(project.id, False)
            RPR.SetMediaItemSelected(item.id, True)
            RPR.SetEditCurPos(pos + length, True, False)
            RPR.Main_OnCommand(40047, 0)  # 补建峰值文件，否则缩小时只显示白条
            RPR.UpdateArrange()
            track_name = track.name or stem
        finally:
            project.end_undo_block("音效星云插入")
    return {"track": track_name, "position": pos, "length": length, "offset": offset}


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def handle(self) -> None:
        try:
            super().handle()
        except ConnectionError:
            return

    def log_message(self, fmt: str, *args) -> None:
        if args and str(args[0]).startswith("GET /api/audio"):
            return
        if args and str(args[0]).startswith("GET /api/cluster"):
            return
        super().log_message(fmt, *args)

    def do_GET(self) -> None:  # noqa: N802
        parsed = urlparse(self.path)
        path = unquote(parsed.path)
        qs = parse_qs(parsed.query)
        try:
            if path == "/api/health":
                self.send_json({"ok": True, "app": "sfx-nebula"})
            elif path == "/api/config":
                self.send_json(appconfig.get().to_dict())
            elif path == "/api/status":
                self.send_json(snapshot_status())
            elif path == "/api/overview":
                if not snapshot_status().get("ready"):
                    self.send_json({"ready": False, **snapshot_status()}, 503)
                else:
                    self.send_json(load_overview())
            elif path.startswith("/api/cluster/"):
                self.handle_cluster(path)
            elif path.startswith("/api/file/"):
                self.handle_file(path)
            elif path == "/api/search":
                self.handle_search(qs)
            elif path.startswith("/api/similar/"):
                self.handle_similar(path, qs)
            elif path == "/api/library":
                self.send_json(library_payload())
            elif path == "/api/searches":
                self.send_json(library.searches())
            elif path.startswith("/api/audio/"):
                self.handle_audio(path)
            elif path in ("/", "/index.html"):
                self.send_file(WEB / "index.html", "text/html; charset=utf-8")
            elif path == "/app.js":
                self.send_file(WEB / "app.js", "text/javascript; charset=utf-8")
            elif path == "/style.css":
                self.send_file(WEB / "style.css", "text/css; charset=utf-8")
            elif path in ("/favicon.svg", "/favicon.ico"):
                self.send_file(WEB / "favicon.svg", "image/svg+xml")
            else:
                self.send_json({"error": "没有这个地址"}, 404)
        except Exception as exc:  # noqa: BLE001
            log(traceback.format_exc())
            self.send_json({"error": str(exc)}, 500)

    def do_POST(self) -> None:  # noqa: N802
        parsed = urlparse(self.path)
        path = unquote(parsed.path)
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length) if length else b"{}"
        try:
            body = json.loads(raw.decode("utf-8") or "{}")
        except json.JSONDecodeError:
            self.send_json({"error": "请求不是 JSON"}, 400)
            return
        try:
            if path == "/api/insert":
                self.handle_insert(body)
            elif path == "/api/reveal":
                self.handle_reveal(body)
            elif path == "/api/rebuild":
                self.handle_rebuild(body)
            elif path == "/api/config":
                self.handle_config(body)
            elif path == "/api/favorite":
                self.handle_favorite(body)
            elif path == "/api/insert_log":
                self.handle_insert_log(body)
            elif path == "/api/searches":
                self.handle_searches(body)
            elif path == "/api/audio":
                self.handle_audio_build(body)
            else:
                self.send_json({"error": "没有这个地址"}, 404)
        except Exception as exc:  # noqa: BLE001
            log(traceback.format_exc())
            self.send_json({"error": str(exc)}, 500)

    def handle_audio_build(self, body: dict) -> None:
        """声音向量的后台计算：action = start | stop"""
        action = body.get("action")
        if action == "start":
            missing = deps.missing_message("按声音找相似")
            if missing:
                self.send_json({"ok": False, "error": missing}, 400)
                return
            started = audio_sim.start_build()
            self.send_json({"ok": True, "started": started, "audio": audio_sim.status()})
        elif action == "stop":
            audio_sim.stop_build()
            self.send_json({"ok": True, "audio": audio_sim.status()})
        else:
            self.send_json({"ok": False, "error": "不认识的操作"}, 400)

    def handle_searches(self, body: dict) -> None:
        """搜索历史和保存的搜索。action: log | save | unsave | forget"""
        query = str(body.get("query") or "").strip()[:200]
        filters = body.get("filters") if isinstance(body.get("filters"), dict) else {}
        action = body.get("action")
        if action == "clear":
            library.clear_search_history()
            self.send_json(library.searches())
            return
        if not query:
            self.send_json({"error": "搜索词是空的"}, 400)
            return
        if action == "log":
            library.log_search(query, filters)
        elif action in ("save", "unsave"):
            library.save_search(query, filters, action == "save")
        elif action == "forget":
            library.delete_search_history(query, filters)
        else:
            self.send_json({"error": "不认识的操作"}, 400)
            return
        self.send_json(library.searches())

    def handle_rebuild(self, body: dict) -> None:
        target = body.get("target") or "nebula"
        if target == "nebula":
            start_build(force=True)
            self.send_json({"ok": True})
        elif target == "semantic":
            missing = deps.missing_message("语义检索")
            if missing:
                self.send_json({"ok": False, "error": missing}, 400)
                return
            semantic.ensure_async(force=True)
            self.send_json({"ok": True})
        elif target == "index":
            if not start_index_rebuild():
                self.send_json({"ok": False, "error": "素材索引正在重建"}, 409)
                return
            self.send_json({"ok": True})
        else:
            self.send_json({"ok": False, "error": "未知的重建目标"}, 400)

    def handle_config(self, body: dict) -> None:
        try:
            settings = appconfig.save(body if isinstance(body, dict) else {})
        except (TypeError, ValueError) as exc:
            self.send_json({"ok": False, "error": str(exc)}, 400)
            return
        restart = getattr(settings, "restart", [])
        message = "配置已保存。"
        if restart:
            message += "端口、地址或 Python 要下次启动才生效。"
        message += "改了 REAPER 目录或索引路径后，请重建素材索引。"
        self.send_json({"ok": True, "config": settings.to_dict(), "restart": restart, "message": message})

    def handle_cluster(self, path: str) -> None:
        try:
            cluster_id = int(path.rsplit("/", 1)[-1])
        except ValueError:
            self.send_json({"error": "星团编号不对"}, 400)
            return
        con = connect_nebula()
        try:
            rows = con.execute(
                "SELECT file_id, ord, name, duration FROM cluster_file "
                "WHERE cluster_id = ? ORDER BY ord",
                (cluster_id,),
            ).fetchall()
        finally:
            con.close()
        if not rows:
            self.send_json({"error": "没有这个星团"}, 404)
            return
        self.send_json({
            "id": cluster_id,
            "files": [
                {
                    "id": row["file_id"],
                    "ord": row["ord"],
                    "name": row["name"],
                    "duration": round(row["duration"] or 0, 3),
                }
                for row in rows
            ],
        })

    def handle_file(self, path: str) -> None:
        try:
            file_id = int(path.rsplit("/", 1)[-1])
        except ValueError:
            self.send_json({"error": "文件编号不对"}, 400)
            return
        row = lookup_file(file_id)
        if row is None:
            self.send_json({"error": "索引里没有这个文件"}, 404)
            return
        self.send_json(file_payload(row, cluster_of(file_id)))

    def handle_search(self, qs: dict) -> None:
        text = (qs.get("q") or [""])[0]
        dbs = qs.get("db") or []
        min_sec = _float_arg(qs, "min_sec")
        max_sec = _float_arg(qs, "max_sec")
        try:
            self.send_json(search_files(text, dbs, min_sec, max_sec))
        except sqlite3.OperationalError as exc:
            self.send_json({"error": f"搜索失败：{exc}", "total": 0, "ids": [], "clusters": []}, 400)

    def handle_similar(self, path: str, qs: dict) -> None:
        try:
            file_id = int(path.rsplit("/", 1)[-1])
        except ValueError:
            self.send_json({"error": "文件编号不对"}, 400)
            return
        dbs = qs.get("db") or []
        by = set((qs.get("by") or ["name"])[0].split(","))
        weight = _float_arg(qs, "audio_weight")
        self.send_json(similar_files(
            file_id, dbs, _float_arg(qs, "min_sec"), _float_arg(qs, "max_sec"),
            use_name="name" in by, use_audio="audio" in by,
            audio_weight=0.5 if weight is None else weight,
        ))

    def handle_audio(self, path: str) -> None:
        try:
            file_id = int(path.rsplit("/", 1)[-1])
        except ValueError:
            self.send_error(404)
            return
        row = lookup_file(file_id)
        if row is None or not row["path"] or not os.path.isfile(row["path"]):
            self.send_error(404)
            return
        audio_path = row["path"]
        ctype = AUDIO_TYPES.get(Path(audio_path).suffix.lower(), "application/octet-stream")
        self.stream_file(audio_path, ctype)

    def handle_insert(self, body: dict) -> None:
        try:
            file_id = int(body.get("id"))
        except (TypeError, ValueError):
            self.send_json({"error": "没有选中文件"}, 400)
            return
        row = lookup_file(file_id)
        if row is None or not row["path"]:
            self.send_json({"error": "索引里没有这个文件"}, 404)
            return
        if not os.path.isfile(row["path"]):
            self.send_json({"error": "文件不在磁盘上，可能是失效路径"}, 404)
            return
        new_track = body.get("mode") == "new_track"
        sel_start = _optional_float(body.get("sel_start"))
        sel_end = _optional_float(body.get("sel_end"))
        if sel_start is None or sel_end is None or sel_end <= sel_start:
            sel_start = sel_end = None
        try:
            placed = insert_into_reaper(row["path"], new_track, float(row["duration"] or 0), sel_start, sel_end)
        except Exception as exc:  # noqa: BLE001
            self.send_json({"error": f"没能插入 REAPER：{exc}"}, 503)
            return
        try:
            library.log_insert(row["path"], "new_track" if new_track else "cursor")
        except sqlite3.Error:
            log(traceback.format_exc())
        self.send_json({"ok": True, **placed, "name": Path(row["path"]).name})

    def handle_insert_log(self, body: dict) -> None:
        """REAPER 窗口里由 Lua 直接插入，插完只来这里记一笔「最近插入」。"""
        try:
            file_id = int(body.get("id"))
        except (TypeError, ValueError):
            self.send_json({"error": "没有选中文件"}, 400)
            return
        row = lookup_file(file_id)
        if row is None or not row["path"]:
            self.send_json({"error": "索引里没有这个文件"}, 404)
            return
        library.log_insert(row["path"], "new_track" if body.get("mode") == "new_track" else "cursor")
        self.send_json({"ok": True})

    def handle_favorite(self, body: dict) -> None:
        try:
            file_id = int(body.get("id"))
        except (TypeError, ValueError):
            self.send_json({"error": "没有选中文件"}, 400)
            return
        row = lookup_file(file_id)
        if row is None or not row["path"]:
            self.send_json({"error": "索引里没有这个文件"}, 404)
            return
        on = bool(body.get("on"))
        library.set_favorite(row["path"], on)
        self.send_json({"ok": True, "id": file_id, "favorite": on})

    def handle_reveal(self, body: dict) -> None:
        try:
            file_id = int(body.get("id"))
        except (TypeError, ValueError):
            self.send_json({"error": "没有选中文件"}, 400)
            return
        row = lookup_file(file_id)
        if row is None or not row["path"]:
            self.send_json({"error": "索引里没有这个文件"}, 404)
            return
        path = os.path.normpath(row["path"])
        if not os.path.exists(path):
            self.send_json({"error": "文件不在磁盘上"}, 404)
            return
        subprocess.Popen(["explorer", "/select,", path])
        self.send_json({"ok": True})

    def send_json(self, payload: dict, code: int = 200) -> None:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def send_file(self, path: Path, content_type: str) -> None:
        if not path.is_file():
            self.send_json({"error": "页面文件缺失"}, 404)
            return
        data = path.read_bytes()
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-cache")
        self.end_headers()
        self.wfile.write(data)

    def stream_file(self, path: str, content_type: str) -> None:
        size = os.path.getsize(path)
        start, end = 0, size - 1
        code = 200
        range_header = self.headers.get("Range")
        if range_header and range_header.startswith("bytes="):
            spec = range_header.split("=", 1)[1].split(",")[0].strip()
            left, _, right = spec.partition("-")
            try:
                if left == "":
                    # 后缀范围：最后 N 个字节
                    take = int(right)
                    start = max(0, size - take)
                    end = size - 1
                else:
                    start = int(left)
                    end = int(right) if right else size - 1
            except ValueError:
                self.send_error(416)
                return
            if start >= size or start < 0 or end < start:
                self.send_response(416)
                self.send_header("Content-Range", f"bytes */{size}")
                self.end_headers()
                return
            end = min(end, size - 1)
            code = 206
        length = end - start + 1
        self.send_response(code)
        self.send_header("Content-Type", content_type)
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Length", str(length))
        if code == 206:
            self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
        self.end_headers()
        with open(path, "rb") as handle:
            handle.seek(start)
            remaining = length
            while remaining > 0:
                chunk = handle.read(min(256 * 1024, remaining))
                if not chunk:
                    break
                try:
                    self.wfile.write(chunk)
                except (BrokenPipeError, ConnectionAbortedError, ConnectionResetError):
                    break
                remaining -= len(chunk)


def _optional_float(raw) -> float | None:
    if raw is None or raw == "":
        return None
    try:
        return float(raw)
    except (TypeError, ValueError):
        return None


def _float_arg(qs: dict, key: str) -> float | None:
    raw = (qs.get(key) or [""])[0].strip()
    if raw == "":
        return None
    try:
        return float(raw)
    except ValueError:
        return None


def port_is_ours(host: str, port: int) -> bool:
    import urllib.request
    try:
        with urllib.request.urlopen(f"http://{host}:{port}/api/health", timeout=1.5) as resp:
            body = resp.read().decode("utf-8", "replace")
        return "sfx-nebula" in body
    except Exception:  # noqa: BLE001
        return False


def watch_heartbeat(httpd) -> None:
    """--heartbeat <文件>：REAPER 里的启动脚本窗口开着时每秒刷新这个文件。
    超过 10 秒没刷新（窗口关了、REAPER 退出或崩溃）就停掉服务，服务跟着窗口开关。"""
    if "--heartbeat" not in sys.argv:
        return
    try:
        target = Path(sys.argv[sys.argv.index("--heartbeat") + 1])
    except IndexError:
        return

    def loop() -> None:
        import time
        while True:
            time.sleep(2)
            try:
                age = time.time() - target.stat().st_mtime
            except OSError:
                age = float("inf")
            if age > 10:
                log("REAPER 里的星云窗口已关闭，服务退出")
                httpd.shutdown()
                return

    threading.Thread(target=loop, daemon=True).start()


def write_ready_file(url: str) -> None:
    """--ready-file <路径>：服务能连上后把地址写进去。REAPER 里的启动脚本靠它判断什么时候开窗口。"""
    if "--ready-file" not in sys.argv:
        return
    try:
        target = Path(sys.argv[sys.argv.index("--ready-file") + 1])
        target.write_text(url, encoding="utf-8")
    except (IndexError, OSError) as exc:
        log(f"写不了就绪文件：{exc}")


def main() -> None:
    redirect_output_if_windowless()
    cfg = appconfig.load()
    missing = deps.check(cfg)
    for item in missing["items"]:
        if item["ok"]:
            continue
        level = "缺少" if item["required"] else "可选"
        log(f"[{level}] {item['name']}：{item['hint']}")
    no_browser = "--no-browser" in sys.argv
    port = cfg.port
    host = cfg.host
    if "--port" in sys.argv:
        port = int(sys.argv[sys.argv.index("--port") + 1])
    if port_is_ours(host, port):
        url = f"http://{host}:{port}/"
        log(f"音效星云已经在运行：{url}")
        write_ready_file(url)
        if not no_browser:
            webbrowser.open(url)
        return

    class Server(ThreadingHTTPServer):
        allow_reuse_address = True
        daemon_threads = True

    try:
        httpd = Server((host, port), Handler)
    except OSError as exc:
        log(f"端口 {port} 无法监听：{exc}")
        sys.exit(1)

    cfg = appconfig.get()
    if not cfg.sfx_db.exists() or media_index.is_stale(cfg.reaper_root, cfg.sfx_db):
        # 第一次用，或在 REAPER 里重新扫描过库：先重建素材索引，它完成后会接着排布星图、算语义索引
        start_index_rebuild("Media Explorer 数据库有变化，正在更新素材索引…")
    elif layout_build.cache_valid():
        data = load_overview()
        set_status(
            ready=True,
            phase="done",
            message="星图已就绪",
            progress=1,
            error=None,
            files=data["files"],
            clusters=len(data["clusters"]),
            libraries=len(data["libraries"]),
        )
        semantic.ensure_async()
    else:
        start_build(force=False)
        semantic.ensure_async()
    try:
        audio_sim.resume_if_interrupted()
    except Exception:  # noqa: BLE001 - 声音向量是可选功能，起不来不影响星云
        log(traceback.format_exc())
    url = f"http://{host}:{port}/"
    log(f"音效星云：{url}")
    write_ready_file(url)
    watch_heartbeat(httpd)
    if not no_browser:
        threading.Timer(0.6, lambda: webbrowser.open(url)).start()
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        log("已停止")
        httpd.shutdown()


if __name__ == "__main__":
    try:
        main()
    except SystemExit:
        raise
    except Exception as exc:  # noqa: BLE001 - 启动时意外出错，也要让启动脚本马上弹出原因，不用干等 60 秒
        log(traceback.format_exc())
        deps.report_fatal([f"{type(exc).__name__}: {exc}", "详细信息见 " + str(Path(__file__).resolve().parent / "data" / "serve.log")])
        sys.exit(1)
