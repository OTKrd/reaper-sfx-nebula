"""音效星云自己的素材索引：直接读 REAPER 的 MediaDB\*.ReaperFileList，写到 data\sfx.db。

和 sfx_index\sfx.db 是两份，互不影响。比那份多存了 Media Explorer 里的描述（d 字段），
并让关键词搜索也搜描述。ReaperFileList 有变化（在 REAPER 里重新扫描过库）时自动重建。
"""

from __future__ import annotations

import os
import re
import sqlite3
import time
from pathlib import Path

INDEX_VERSION = "1"

RE_FILE = re.compile(r'^FILE\s+"([^"]+)"\s+(\d+)\s+\S+\s+(\d+)')
# DATA 行里的一项：带引号的 "k:值 可以有空格"，或不带引号的 k:值
RE_FIELD = re.compile(r'"([A-Za-z]):([^"]*)"|(?<!\S)([A-Za-z]):(\S*)')


def _decode_line(raw: bytes) -> str:
    """一行一行解码：优先 UTF-8，不行再按系统编码，免得整份文件回退把 UTF-8 路径解坏。"""
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        return raw.decode("mbcs", errors="replace")


def _seconds(text: str) -> float:
    parts = text.split(":")
    try:
        total = float(parts[-1])
        if len(parts) > 1:
            total += int(parts[-2]) * 60
        if len(parts) > 2:
            total += int(parts[-3]) * 3600
        return total
    except ValueError:
        return 0.0


def _int(text: str) -> int:
    try:
        return int(text)
    except ValueError:
        return 0


def shortcut_names(reaper_ini: Path) -> dict[str, str]:
    """reaper.ini 的 [reaper_explorer] 段：ReaperFileList 文件名 -> Media Explorer 里显示的库名。"""
    if not reaper_ini.exists():
        return {}
    raw = reaper_ini.read_bytes()
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        text = raw.decode("mbcs", errors="replace")
    in_section = False
    files: dict[str, str] = {}
    titles: dict[str, str] = {}
    for line in text.splitlines():
        line = line.strip()
        if line.startswith("[") and line.endswith("]"):
            in_section = line.lower() == "[reaper_explorer]"
            continue
        if not in_section:
            continue
        match = re.match(r"Shortcut(\d+)=(.+)", line)
        if match:
            files[match.group(1)] = match.group(2)
            continue
        match = re.match(r"ShortcutT(\d+)=(.+)", line)
        if match:
            titles[match.group(1)] = match.group(2)
    return {name: titles.get(idx, name) for idx, name in files.items()}


def parse_filelist(path: Path, db_name: str):
    """逐个文件给出 (path, size, mtime, db_name, album, comment, description, samplerate, channels, duration, bitdepth)。"""
    cur: list | None = None
    for raw in path.read_bytes().splitlines():
        line = _decode_line(raw)
        if line.startswith("FILE "):
            if cur:
                yield tuple(cur)
            match = RE_FILE.match(line)
            cur = [match.group(1), int(match.group(2)), int(match.group(3)), db_name,
                   "", "", "", 0, 0, 0.0, 0] if match else None
        elif line.startswith("DATA ") and cur:
            for field in RE_FIELD.finditer(line[5:]):
                key = field.group(1) or field.group(3)
                value = (field.group(2) if field.group(1) else field.group(4)) or ""
                value = value.strip()
                if key == "a":
                    cur[4] = value
                elif key == "c":
                    cur[5] = value
                elif key == "d":
                    cur[6] = value
                elif key == "s":
                    cur[7] = _int(value)
                elif key == "n":
                    cur[8] = _int(value)
                elif key == "l":
                    cur[9] = _seconds(value)
                elif key == "i":
                    cur[10] = _int(value)
    if cur:
        yield tuple(cur)


def signature(media_db: Path) -> str:
    """所有 ReaperFileList 的文件名、大小、修改时间。变了就说明 REAPER 里重新扫描过。"""
    parts = []
    for item in sorted(media_db.glob("*.ReaperFileList")):
        stat = item.stat()
        parts.append(f"{item.name}:{stat.st_size}:{stat.st_mtime_ns}")
    return INDEX_VERSION + "|" + "|".join(parts)


def stored_signature(db_path: Path) -> str:
    if not db_path.exists():
        return ""
    try:
        con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
        try:
            row = con.execute("SELECT value FROM meta WHERE key = 'signature'").fetchone()
        finally:
            con.close()
    except sqlite3.Error:
        return ""
    return row[0] if row else ""


def is_stale(reaper_root: Path, db_path: Path) -> bool:
    media_db = Path(reaper_root) / "MediaDB"
    if not media_db.is_dir():
        return False  # 找不到 MediaDB 时不去动已有索引，由依赖检查提示
    return stored_signature(Path(db_path)) != signature(media_db)


def build(reaper_root, db_path, progress=None) -> int:
    reaper_root = Path(reaper_root)
    db_path = Path(db_path)
    media_db = reaper_root / "MediaDB"
    if not media_db.is_dir():
        raise FileNotFoundError(f"找不到 MediaDB：{media_db}")
    db_path.parent.mkdir(parents=True, exist_ok=True)

    def report(message: str) -> None:
        print(message, flush=True)
        if progress:
            progress(message)

    sig = signature(media_db)
    names = shortcut_names(reaper_root / "reaper.ini")
    lists = sorted(media_db.glob("*.ReaperFileList"))
    report(f"正在读取 {len(lists)} 个 Media Explorer 数据库…")

    building = db_path.with_name(db_path.name + ".building")
    if building.exists():
        building.unlink()
    con = sqlite3.connect(building)
    con.executescript(
        """
        CREATE TABLE sfx (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            path        TEXT NOT NULL,
            size        INTEGER,
            mtime       INTEGER,
            db_name     TEXT,
            album       TEXT,
            comment     TEXT,
            description TEXT,
            samplerate  INTEGER,
            channels    INTEGER,
            duration    REAL,
            bitdepth    INTEGER
        );
        CREATE VIRTUAL TABLE sfx_fts USING fts5(
            path, album, comment, description, filename,
            tokenize='unicode61'
        );
        CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT);
        """
    )
    t0 = time.time()
    total = 0
    for index, item in enumerate(lists, 1):
        db_name = names.get(item.name, item.stem)
        rows = list(parse_filelist(item, db_name))
        for row in rows:
            cursor = con.execute(
                "INSERT INTO sfx (path,size,mtime,db_name,album,comment,description,samplerate,channels,duration,bitdepth) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                row,
            )
            # 描述和备注常常一模一样，相同时只进一次全文索引，免得同一个词算两遍分
            description = row[6] if row[6] != row[5] else ""
            con.execute(
                "INSERT INTO sfx_fts (rowid, path, album, comment, description, filename) VALUES (?,?,?,?,?,?)",
                (cursor.lastrowid, row[0], row[4], row[5], description, os.path.basename(row[0])),
            )
        total += len(rows)
        report(f"[{index}/{len(lists)}] {db_name}：{len(rows):,} 个文件")
    con.execute("CREATE INDEX idx_path ON sfx(path)")
    con.execute("CREATE INDEX idx_db ON sfx(db_name)")
    con.execute("INSERT INTO meta VALUES ('signature', ?)", (sig,))
    con.commit()
    con.close()
    os.replace(building, db_path)
    report(f"素材索引 {total:,} 个文件，用时 {time.time() - t0:.1f} 秒")
    return total
