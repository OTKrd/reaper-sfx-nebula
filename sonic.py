"""按频谱和响度把一小批素材排到平面上。相近的点听感更接近。"""

from __future__ import annotations

import os
import sqlite3
import threading
from pathlib import Path

import layout_build

SFX_DB = layout_build.SFX_DB
NEBULA_DB = layout_build.NEBULA_DB
FEAT_DB = layout_build.DATA_DIR / "features.sqlite"
FEATURE_VERSION = "2"
LIMIT = 500
MAX_SECONDS = 1.0
MIN_SECONDS = 0.02

_lock = threading.Lock()
_state = {
    "job": 0,
    "running": False,
    "progress": 0.0,
    "message": "",
    "error": None,
    "result": None,
}


def snapshot() -> dict:
    with _lock:
        return {
            "job": _state["job"],
            "running": _state["running"],
            "progress": _state["progress"],
            "message": _state["message"],
            "error": _state["error"],
            "result": None if _state["running"] else _state["result"],
        }


def _set(**kwargs) -> None:
    with _lock:
        _state.update(kwargs)


def start(ids: list[int] | None, cluster_id: int | None, min_sec: float | None, max_sec: float | None, limited: bool) -> dict:
    file_ids = _resolve_ids(ids, cluster_id, min_sec, max_sec)
    if not file_ids:
        return {"ok": False, "error": "没有可以排列的文件"}
    with _lock:
        _state["job"] += 1
        job = _state["job"]
        _state["running"] = True
        _state["progress"] = 0.02
        _state["message"] = f"准备听 {len(file_ids)} 条…"
        _state["error"] = None
        _state["result"] = None
    threading.Thread(
        target=_run,
        args=(job, file_ids, limited),
        daemon=True,
    ).start()
    return {"ok": True, "job": job, "total": len(file_ids)}


def _resolve_ids(ids: list[int] | None, cluster_id: int | None, min_sec: float | None, max_sec: float | None) -> list[int]:
    if cluster_id is not None:
        neb = sqlite3.connect(NEBULA_DB)
        try:
            found = [row[0] for row in neb.execute(
                "SELECT file_id FROM cluster_file WHERE cluster_id = ? ORDER BY ord",
                (cluster_id,),
            )]
        finally:
            neb.close()
        ids = found
    clean = []
    seen = set()
    for raw in ids or []:
        try:
            file_id = int(raw)
        except (TypeError, ValueError):
            continue
        if file_id in seen:
            continue
        seen.add(file_id)
        clean.append(file_id)
        if len(clean) >= LIMIT:
            break
    if min_sec is None and max_sec is None:
        return clean
    if not clean:
        return []
    src = sqlite3.connect(SFX_DB)
    try:
        kept = []
        for offset in range(0, len(clean), 400):
            chunk = clean[offset:offset + 400]
            marks = ",".join("?" * len(chunk))
            durations = {
                row[0]: row[1] or 0
                for row in src.execute(
                    f"SELECT id, duration FROM sfx WHERE id IN ({marks})",
                    chunk,
                )
            }
            for file_id in chunk:
                duration = durations.get(file_id, 0) or 0
                if min_sec is not None and duration < min_sec:
                    continue
                if max_sec is not None and duration > max_sec:
                    continue
                kept.append(file_id)
        return kept[:LIMIT]
    finally:
        src.close()


def _run(job: int, file_ids: list[int], limited: bool) -> None:
    def current() -> bool:
        with _lock:
            return _state["job"] == job

    def progress(done: int, total: int, cached: int) -> None:
        if not current():
            return
        _set(
            progress=done / max(total, 1),
            message=f"正在听 {done}/{total}" + (f"，缓存 {cached}" if cached else ""),
        )

    try:
        result = arrange(file_ids, progress, current)
        if limited and result["placed"]:
            result["note"] = f"结果较多，按相关度取前 {len(file_ids)} 条。" + result["note"]
        if not current():
            return
        _set(running=False, progress=1, message=result["note"], error=None, result=result)
    except Exception as exc:  # noqa: BLE001
        if not current():
            return
        _set(running=False, progress=0, message="听感排列失败", error=str(exc), result=None)


def arrange(file_ids: list[int], progress, still_current) -> dict:
    import numpy as np

    rows = _load_rows(file_ids)
    total = len(rows)
    vectors = []
    kept = []
    skipped = 0
    missing = 0
    cached = 0
    feat_db = _open_features()
    try:
        for index, row in enumerate(rows, 1):
            if not still_current():
                return {"points": [], "placed": 0, "skipped": 0, "note": "已取消"}
            if not row["path"] or not Path(row["path"]).is_file():
                missing += 1
                if index == total or index % 12 == 0:
                    progress(index, total, cached)
                continue
            vec, from_cache = _vector_for(feat_db, row)
            if from_cache:
                cached += 1
            if vec is None:
                skipped += 1
            else:
                vectors.append(vec)
                kept.append(row)
            if index == total or index % 12 == 0:
                progress(index, total, cached)
        feat_db.commit()
    finally:
        feat_db.close()

    if not kept:
        if missing and not skipped:
            note = f"{missing} 条不在磁盘上"
        elif missing or skipped:
            note = "这些文件读不出音色"
            if missing:
                note += f"，其中 {missing} 条不在磁盘上"
        else:
            note = "这些文件读不出音色"
        return {"points": [], "placed": 0, "skipped": skipped, "note": note}

    coords = _project(np, vectors)
    points = []
    for row, (x_pos, y_pos) in zip(kept, coords):
        points.append({
            "id": row["id"],
            "name": Path(row["path"]).name,
            "duration": round(row["duration"] or 0, 3),
            "db": row["db_name"] or "",
            "x": round(float(x_pos), 4),
            "y": round(float(y_pos), 4),
            "cluster_id": row["cluster_id"],
        })
    note = f"已按听感排列 {len(points)} 条"
    if missing:
        note += f"，{missing} 条不在磁盘上"
    if skipped:
        note += f"，{skipped} 条读不出来"
    note += "。靠近的声音更像。"
    return {"points": points, "placed": len(points), "skipped": skipped, "note": note}


def _load_rows(file_ids: list[int]) -> list[dict]:
    src = sqlite3.connect(SFX_DB)
    src.row_factory = sqlite3.Row
    neb = sqlite3.connect(NEBULA_DB)
    try:
        found = {}
        clusters = {}
        for offset in range(0, len(file_ids), 400):
            chunk = file_ids[offset:offset + 400]
            marks = ",".join("?" * len(chunk))
            for row in src.execute(
                f"SELECT id, path, duration, db_name, size, mtime FROM sfx WHERE id IN ({marks})",
                chunk,
            ):
                found[row["id"]] = row
            for file_id, cluster_id in neb.execute(
                f"SELECT file_id, cluster_id FROM cluster_file WHERE file_id IN ({marks})",
                chunk,
            ):
                clusters[file_id] = cluster_id
        rows = []
        for file_id in file_ids:
            row = found.get(file_id)
            if row is None:
                continue
            rows.append({
                "id": row["id"],
                "path": row["path"] or "",
                "duration": row["duration"] or 0,
                "db_name": row["db_name"] or "",
                "size": row["size"] or 0,
                "mtime": row["mtime"] or 0,
                "cluster_id": clusters.get(file_id),
            })
        return rows
    finally:
        src.close()
        neb.close()


def _open_features() -> sqlite3.Connection:
    layout_build.DATA_DIR.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(FEAT_DB)
    con.execute("PRAGMA journal_mode = WAL")
    con.execute(
        """
        CREATE TABLE IF NOT EXISTS meta (
            key TEXT PRIMARY KEY,
            value TEXT
        )
        """
    )
    row = con.execute("SELECT value FROM meta WHERE key = 'version'").fetchone()
    if row is None or row[0] != FEATURE_VERSION:
        # 版本 2 起按文件路径缓存：素材索引重建后文件编号会变，路径不会。
        con.execute("DROP TABLE IF EXISTS feat")
        con.execute(
            "INSERT INTO meta (key, value) VALUES ('version', ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (FEATURE_VERSION,),
        )
    con.execute(
        """
        CREATE TABLE IF NOT EXISTS feat (
            path TEXT PRIMARY KEY,
            size INTEGER NOT NULL,
            mtime INTEGER NOT NULL,
            vec BLOB NOT NULL
        )
        """
    )
    return con


def _path_key(path: str) -> str:
    return os.path.normcase(os.path.normpath(path))


def _vector_for(con: sqlite3.Connection, row: dict):
    import numpy as np

    key = _path_key(row["path"])
    cached = con.execute(
        "SELECT size, mtime, vec FROM feat WHERE path = ?",
        (key,),
    ).fetchone()
    if cached and cached[0] == row["size"] and cached[1] == row["mtime"]:
        vec = np.frombuffer(cached[2], dtype=np.float32).copy()
        if vec.size == 16 and np.all(np.isfinite(vec)):
            return vec, True
    vec = _analyze(row["path"], float(row["duration"] or 0))
    if vec is None:
        return None, False
    con.execute(
        "INSERT INTO feat (path, size, mtime, vec) VALUES (?, ?, ?, ?) "
        "ON CONFLICT(path) DO UPDATE SET size = excluded.size, mtime = excluded.mtime, vec = excluded.vec",
        (key, row["size"], row["mtime"], vec.tobytes()),
    )
    return vec, False


def _analyze(path: str, duration: float):
    import numpy as np
    import soundfile as sf

    if not path or not Path(path).is_file():
        return None
    try:
        with sf.SoundFile(path) as handle:
            sample_rate = handle.samplerate or 0
            if sample_rate <= 0:
                return None
            frames = min(len(handle), int(sample_rate * MAX_SECONDS))
            if frames < int(sample_rate * MIN_SECONDS):
                return None
            audio = handle.read(frames, dtype="float32", always_2d=True)
    except Exception:
        return None
    if audio.size == 0:
        return None
    samples = audio.mean(axis=1).astype(np.float32)
    if duration <= 0:
        duration = frames_to_seconds(len(samples), sample_rate)
    vec = _features(samples, sample_rate, duration)
    if not np.all(np.isfinite(vec)):
        return None
    return vec


def frames_to_seconds(frames: int, sample_rate: int) -> float:
    if sample_rate <= 0:
        return 0.0
    return frames / sample_rate


def _features(samples, sample_rate: int, duration: float):
    import numpy as np

    samples = np.ascontiguousarray(samples, dtype=np.float32)
    rms = float(np.sqrt(np.mean(samples * samples) + 1e-12))
    peak = float(np.max(np.abs(samples)) + 1e-12)
    zcr = float(np.mean(np.abs(np.diff(np.signbit(samples).astype(np.float32)))))
    n_fft = 2048
    hop = 1024
    if len(samples) < n_fft:
        padded = np.zeros(n_fft, dtype=np.float32)
        padded[:len(samples)] = samples
        samples = padded
    window = np.hanning(n_fft).astype(np.float32)
    count = 1 + (len(samples) - n_fft) // hop
    frames = np.empty((count, n_fft), dtype=np.float32)
    for index in range(count):
        start = index * hop
        frames[index] = samples[start:start + n_fft] * window
    magnitude = np.abs(np.fft.rfft(frames, axis=1)).mean(axis=0) + 1e-10
    freqs = np.fft.rfftfreq(n_fft, 1 / sample_rate)
    nyquist = sample_rate / 2
    centroid = float(np.sum(freqs * magnitude) / np.sum(magnitude) / nyquist)
    spread = float(np.sqrt(np.sum(((freqs / nyquist) - centroid) ** 2 * magnitude) / np.sum(magnitude)))
    cumulative = np.cumsum(magnitude)
    rolloff_bin = min(int(np.searchsorted(cumulative, 0.85 * cumulative[-1])), len(freqs) - 1)
    rolloff = float(freqs[rolloff_bin] / nyquist)
    flatness = float(np.exp(np.mean(np.log(magnitude))) / np.mean(magnitude))
    edges = np.geomspace(40, max(nyquist, 41), 9)
    bands = []
    for low, high in zip(edges[:-1], edges[1:]):
        chosen = magnitude[(freqs >= low) & (freqs < high)]
        bands.append(np.log10(chosen.mean() + 1e-10) if chosen.size else -10.0)
    band_arr = np.asarray(bands, dtype=np.float32)
    band_arr = band_arr - float(band_arr.mean())
    vec = np.array([
        np.log1p(max(duration, 0.0)),
        np.log10(rms + 1e-8),
        np.log10(peak / rms),
        zcr,
        centroid,
        spread,
        rolloff,
        np.log10(flatness + 1e-8),
        *band_arr.tolist(),
    ], dtype=np.float32)
    return np.nan_to_num(vec, nan=0.0, posinf=0.0, neginf=0.0)


def _project(np, vectors: list) -> list[tuple[float, float]]:
    if len(vectors) == 1:
        return [(0.0, 0.0)]
    matrix = np.stack(vectors).astype(np.float64)
    center = matrix.mean(axis=0)
    scale = matrix.std(axis=0)
    scale[scale < 1e-8] = 1.0
    standardized = (matrix - center) / scale
    _, _, vt = np.linalg.svd(standardized, full_matrices=False)
    coords = standardized @ vt[:2].T
    for column in range(coords.shape[1]):
        if float(np.sum(coords[:, column])) < 0:
            coords[:, column] *= -1
    return [(float(x_pos), float(y_pos)) for x_pos, y_pos in coords]
