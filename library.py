"""收藏、插入历史、搜索历史和保存的搜索。文件按路径存，重建素材索引后 id 会变，路径不会。"""
from __future__ import annotations

import json
import sqlite3
import threading
import time

import layout_build

LIB_DB = layout_build.DATA_DIR / "library.sqlite"
HISTORY_KEEP = 200  # 历史最多留多少条
SEARCH_KEEP = 30  # 搜索历史最多留多少条
_lock = threading.Lock()


def _connect() -> sqlite3.Connection:
    LIB_DB.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(LIB_DB)
    con.execute("CREATE TABLE IF NOT EXISTS favorite (path TEXT PRIMARY KEY, added REAL NOT NULL)")
    con.execute(
        "CREATE TABLE IF NOT EXISTS history ("
        "id INTEGER PRIMARY KEY AUTOINCREMENT, path TEXT NOT NULL, mode TEXT, at REAL NOT NULL)"
    )
    # 搜索：同一组「搜索词 + 筛选条件」只留一条，filters 是 JSON（时长上下限、隐藏的素材库）
    con.execute(
        "CREATE TABLE IF NOT EXISTS search_history (key TEXT PRIMARY KEY, query TEXT NOT NULL, filters TEXT, at REAL NOT NULL)"
    )
    con.execute(
        "CREATE TABLE IF NOT EXISTS saved_search (key TEXT PRIMARY KEY, query TEXT NOT NULL, filters TEXT, added REAL NOT NULL)"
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


def _search_key(query: str, filters: dict) -> tuple[str, str]:
    clean = {
        "min_sec": filters.get("min_sec"),
        "max_sec": filters.get("max_sec"),
        "hidden": sorted(str(x) for x in (filters.get("hidden") or [])),
    }
    text = json.dumps(clean, ensure_ascii=False, sort_keys=True)
    return f"{query.strip()}\u0001{text}", text


def log_search(query: str, filters: dict) -> None:
    query = query.strip()
    if not query:
        return
    key, text = _search_key(query, filters)
    with _lock:
        con = _connect()
        try:
            con.execute(
                "INSERT INTO search_history (key, query, filters, at) VALUES (?, ?, ?, ?) "
                "ON CONFLICT(key) DO UPDATE SET at = excluded.at",
                (key, query, text, time.time()),
            )
            con.execute(
                "DELETE FROM search_history WHERE key NOT IN (SELECT key FROM search_history ORDER BY at DESC LIMIT ?)",
                (SEARCH_KEEP,),
            )
            con.commit()
        finally:
            con.close()


def save_search(query: str, filters: dict, on: bool) -> None:
    query = query.strip()
    if not query:
        return
    key, text = _search_key(query, filters)
    with _lock:
        con = _connect()
        try:
            if on:
                con.execute(
                    "INSERT OR IGNORE INTO saved_search (key, query, filters, added) VALUES (?, ?, ?, ?)",
                    (key, query, text, time.time()),
                )
            else:
                con.execute("DELETE FROM saved_search WHERE key = ?", (key,))
            con.commit()
        finally:
            con.close()


def clear_search_history() -> None:
    """清空搜索历史。收藏的搜索存在 saved_search 里，不受影响。"""
    with _lock:
        con = _connect()
        try:
            con.execute("DELETE FROM search_history")
            con.commit()
        finally:
            con.close()


def delete_search_history(query: str, filters: dict) -> None:
    key, _text = _search_key(query, filters)
    with _lock:
        con = _connect()
        try:
            con.execute("DELETE FROM search_history WHERE key = ?", (key,))
            con.commit()
        finally:
            con.close()


def searches() -> dict:
    def rows(sql: str) -> list[dict]:
        out = []
        for query, text, at in con.execute(sql):
            try:
                filters = json.loads(text or "{}")
            except ValueError:
                filters = {}
            out.append({"query": query, "filters": filters, "at": at})
        return out

    with _lock:
        con = _connect()
        try:
            return {
                "saved": rows("SELECT query, filters, added FROM saved_search ORDER BY added DESC"),
                "history": rows("SELECT query, filters, at FROM search_history ORDER BY at DESC"),
            }
        finally:
            con.close()
