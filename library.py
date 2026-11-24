"""收藏和插入历史。按文件路径存，重建素材索引后 id 会变，路径不会。"""
from __future__ import annotations

import sqlite3
import threading
import time

import layout_build

LIB_DB = layout_build.DATA_DIR / "library.sqlite"
HISTORY_KEEP = 200  # 历史最多留多少条
_lock = threading.Lock()


def _connect() -> sqlite3.Connection:
    LIB_DB.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(LIB_DB)
    con.execute("CREATE TABLE IF NOT EXISTS favorite (path TEXT PRIMARY KEY, added REAL NOT NULL)")
    con.execute(
        "CREATE TABLE IF NOT EXISTS history ("
        "id INTEGER PRIMARY KEY AUTOINCREMENT, path TEXT NOT NULL, mode TEXT, at REAL NOT NULL)"
    )
    return con


def _norm(path: str) -> str:
    return path.replace("/", "\\").lower()


def set_favorite(path: str, on: bool) -> None:
    with _lock:
        con = _connect()
        try:
            if on:
                con.execute("INSERT OR IGNORE INTO favorite (path, added) VALUES (?, ?)", (path, time.time()))
            else:
                con.execute("DELETE FROM favorite WHERE lower(replace(path, '/', '\\')) = ?", (_norm(path),))
            con.commit()
        finally:
            con.close()


def favorite_paths() -> list[str]:
    with _lock:
        con = _connect()
        try:
            return [row[0] for row in con.execute("SELECT path FROM favorite ORDER BY added DESC")]
        finally:
            con.close()


def is_favorite(path: str) -> bool:
    want = _norm(path)
    return any(_norm(p) == want for p in favorite_paths())


def log_insert(path: str, mode: str) -> None:
    with _lock:
        con = _connect()
        try:
            con.execute("INSERT INTO history (path, mode, at) VALUES (?, ?, ?)", (path, mode, time.time()))
            con.execute(
                "DELETE FROM history WHERE id NOT IN (SELECT id FROM history ORDER BY id DESC LIMIT ?)",
                (HISTORY_KEEP,),
            )
            con.commit()
        finally:
            con.close()


def recent_paths(limit: int = 60) -> list[tuple[str, float]]:
    """最近插入过的文件，同一个文件只留最近一次。"""
    with _lock:
        con = _connect()
        try:
            rows = con.execute(
                "SELECT path, MAX(at) AS last FROM history GROUP BY path ORDER BY last DESC LIMIT ?",
                (limit,),
            ).fetchall()
            return [(row[0], row[1]) for row in rows]
        finally:
            con.close()
