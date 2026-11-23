"""把 Media Explorer 索引排布成文件夹星云，写入 data/nebula.sqlite。"""

from __future__ import annotations

import math
import os
import sqlite3
import time
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from pathlib import Path, PureWindowsPath

from appconfig import LivePath

SFX_DB = LivePath("sfx_db")
ROOT = Path(__file__).resolve().parent
DATA_DIR = ROOT / "data"
NEBULA_DB = DATA_DIR / "nebula.sqlite"
BUILD_DB = DATA_DIR / "nebula.build.sqlite"
LAYOUT_VERSION = "3"
MAX_CLUSTER = 420

GOLDEN = math.pi * (3 - math.sqrt(5))
GENERIC_FOLDERS = {
    "wav", "wave", "audio", "sfx", "sample", "samples",
    "sound", "sounds", "media", "processed", "files",
}


@dataclass
class Cluster:
    db: str
    key: tuple[str, ...]
    name: str
    label: str
    files: list[tuple[int, str, float]] = field(default_factory=list)
    x: float = 0.0
    y: float = 0.0
    r: float = 12.0
    hue: int = 200
    weight: int = 0

    def stats(self) -> tuple[float, float]:
        durations = [d for _, _, d in self.files if d and d > 0]
        if not durations:
            return 0.0, 0.0
        return min(durations), max(durations)


@dataclass
class Library:
    name: str
    hue: int
    clusters: list[Cluster]
    x: float = 0.0
    y: float = 0.0
    r: float = 1.0
    depth: int = 1

    @property
    def weight(self) -> int:
        return sum(c.weight for c in self.clusters)


def display_db(name: str) -> str:
    if name.startswith("DB: "):
        return name[4:].strip() or name
    return name


def pretty_parts(key: tuple[str, ...]) -> tuple[str, str]:
    shown = [
        part for part in key
        if part != "(本层)" and part.casefold() not in GENERIC_FOLDERS
    ]
    if not shown:
        shown = list(key) or ["(根目录)"]
    name = shown[-1]
    # 一个文件夹被拆成多团时，最后一段是序号加文件名前缀，地图上仍显示文件夹名。
    head, _, _ = name.partition(" ")
    if len(shown) > 1 and head.isdigit():
        name = shown[-2]
    return name, " / ".join(shown)


def common_prefix_len(folders: list[tuple[str, ...]]) -> int:
    if not folders:
        return 0
    limit = min(len(parts) for parts in folders)
    n = 0
    while n < limit:
        token = folders[0][n].casefold()
        if any(parts[n].casefold() != token for parts in folders):
            break
        n += 1
    return n


def choose_depth(rel_folders: list[tuple[str, ...]]) -> int:
    best: tuple[float, int] | None = None
    for depth in range(1, 8):
        counts: Counter[tuple[str, ...]] = Counter()
        for rel in rel_folders:
            key = rel[:depth] if rel else ("(根目录)",)
            if not key:
                key = ("(根目录)",)
            counts[key] += 1
        n = len(counts)
        if n > 6000:
            continue
        sizes = sorted(counts.values())
        median = sizes[len(sizes) // 2]
        maximum = sizes[-1]
        score = abs(math.log(max(median, 1)) - math.log(40))
        if maximum > MAX_CLUSTER:
            score += math.log(maximum / MAX_CLUSTER) * 1.6
        if n < 4:
            score += 1.3
        if best is None or score < best[0]:
            best = (score, depth)
    return 2 if best is None else best[1]


def relative_items(files: list[tuple[int, str, float]]) -> list[tuple[int, str, float, tuple[str, ...]]]:
    """按盘符各自去掉公共前缀，避免 D: 和 E: 把整个库压成一个星团。"""
    parsed = []
    by_drive: dict[str, list[tuple[str, ...]]] = defaultdict(list)
    for file_id, path, duration in files:
        parts = tuple(PureWindowsPath(path).parts)
        drive = parts[0].casefold() if parts else ""
        parsed.append((file_id, duration, parts, drive))
        by_drive[drive].append(parts[:-1])
    prefix = {drive: common_prefix_len(folders) for drive, folders in by_drive.items()}
    items = []
    for file_id, duration, parts, drive in parsed:
        rel = parts[prefix[drive]:-1]
        name = parts[-1] if parts else ""
        items.append((file_id, name, float(duration or 0), rel))
    return items


def filename_token(name: str) -> str:
    stem = PureWindowsPath(name).stem
    for sep in ("_", "-", " "):
        if sep in stem:
            stem = stem.split(sep, 1)[0]
            break
    stem = stem.strip() or (name[:4] if name else "文件")
    return stem[:18]


def chunk_members(key: tuple[str, ...], members: list[tuple]) -> dict[tuple[str, ...], list[tuple]]:
    ordered = sorted(members, key=lambda item: item[1].casefold())
    out = {}
    for index in range(0, len(ordered), MAX_CLUSTER):
        chunk = ordered[index:index + MAX_CLUSTER]
        label = f"{index // MAX_CLUSTER + 1} {chunk[0][1][:10]}"
        out[key + (label,)] = chunk
    return out


def split_flat(key: tuple[str, ...], members: list[tuple]) -> dict[tuple[str, ...], list[tuple]]:
    buckets: dict[tuple[str, ...], list[tuple]] = defaultdict(list)
    for item in members:
        buckets[key + (filename_token(item[1]),)].append(item)
    if len(buckets) <= 1:
        return chunk_members(key, members)
    out: dict[tuple[str, ...], list[tuple]] = {}
    for child_key, child_members in buckets.items():
        if len(child_members) <= MAX_CLUSTER:
            out[child_key] = child_members
        else:
            out.update(chunk_members(child_key, child_members))
    return out


def explode(key: tuple[str, ...], members: list[tuple]) -> dict[tuple[str, ...], list[tuple]]:
    if len(members) <= MAX_CLUSTER:
        return {key: members}
    deeper: dict[tuple[str, ...], list[tuple]] = defaultdict(list)
    for item in members:
        rel = item[3]
        if len(rel) > len(key):
            deeper[rel[:len(key) + 1]].append(item)
        else:
            deeper[key + ("(本层)",)].append(item)
    if len(deeper) <= 1:
        return split_flat(key, members)
    out: dict[tuple[str, ...], list[tuple]] = {}
    for child_key, child_members in deeper.items():
        out.update(explode(child_key, child_members))
    return out


def cluster_radius(weight: int, median: float) -> float:
    median = max(median, 1.0)
    return max(12.0, min(36.0, 18.0 * (weight / median) ** 0.3))


def place_clusters(clusters: list[Cluster]) -> float:
    clusters.sort(key=lambda c: c.weight, reverse=True)
    if not clusters:
        return 0.0
    weights = sorted(c.weight for c in clusters)
    median = float(weights[len(weights) // 2])
    for cluster in clusters:
        cluster.r = cluster_radius(cluster.weight, median)
    if len(clusters) == 1:
        clusters[0].x = 0.0
        clusters[0].y = 0.0
        return clusters[0].r
    avg_r = sum(c.r for c in clusters) / len(clusters)
    max_r = max(c.r for c in clusters)
    spacing = max(avg_r * 2.15, max_r * 1.28)
    for i, cluster in enumerate(clusters):
        if i == 0:
            cluster.x = 0.0
            cluster.y = 0.0
            continue
        ang = i * GOLDEN
        rad = spacing * math.sqrt(i)
        cluster.x = math.cos(ang) * rad
        cluster.y = math.sin(ang) * rad
    reach = 0.0
    for cluster in clusters:
        reach = max(reach, math.hypot(cluster.x, cluster.y) + cluster.r)
    return reach


def separate_islands(libs: list[Library]) -> None:
    if len(libs) < 2:
        return
    avg = sum(lib.r for lib in libs) / len(libs)
    spacing = avg * 2.55
    order = sorted(libs, key=lambda lib: lib.weight, reverse=True)
    for i, lib in enumerate(order):
        if i == 0:
            lib.x = 0.0
            lib.y = 0.0
            continue
        ang = i * GOLDEN
        rad = spacing * math.sqrt(i)
        lib.x = math.cos(ang) * rad
        lib.y = math.sin(ang) * rad
    for _ in range(48):
        moved = False
        for i, a in enumerate(order):
            for b in order[i + 1:]:
                dx = b.x - a.x
                dy = b.y - a.y
                dist = math.hypot(dx, dy) or 0.001
                min_d = (a.r + b.r) * 1.1
                if dist < min_d:
                    push = (min_d - dist) / 2 + 0.5
                    ux, uy = dx / dist, dy / dist
                    a.x -= ux * push
                    a.y -= uy * push
                    b.x += ux * push
                    b.y += uy * push
                    moved = True
        if not moved:
            break


def cache_valid() -> bool:
    if not NEBULA_DB.exists() or not SFX_DB.exists():
        return False
    con = sqlite3.connect(NEBULA_DB)
    try:
        row_v = con.execute("SELECT value FROM meta WHERE key='version'").fetchone()
        row_m = con.execute("SELECT value FROM meta WHERE key='source_mtime_ns'").fetchone()
        if not row_v or not row_m:
            return False
        return row_v[0] == LAYOUT_VERSION and int(row_m[0]) == SFX_DB.stat().st_mtime_ns
    except sqlite3.Error:
        return False
    finally:
        con.close()


def build(progress=None) -> dict:
    def report(phase: str, message: str, frac: float) -> None:
        print(f"[{phase}] {message}", flush=True)
        if progress:
            progress(phase, message, frac)

    if not SFX_DB.exists():
        raise FileNotFoundError(f"找不到素材索引：{SFX_DB}")

    t0 = time.time()
    report("read", "正在读取 Media Explorer 索引…", 0.05)
    src = sqlite3.connect(str(SFX_DB))
    rows = src.execute("SELECT id, path, db_name, duration FROM sfx").fetchall()
    src.close()
    report("read", f"已读取 {len(rows):,} 条", 0.2)

    by_db: dict[str, list[tuple[int, str, float]]] = defaultdict(list)
    for file_id, path, db_name, duration in rows:
        by_db[db_name or "(未命名库)"].append((file_id, path or "", float(duration or 0)))

    names = sorted(by_db)
    hues = {
        name: int((i * 360 / max(len(names), 1) + 18) % 360)
        for i, name in enumerate(names)
    }

    libraries: list[Library] = []
    report("group", "正在按文件夹分组…", 0.3)
    for name in sorted(by_db, key=lambda n: len(by_db[n]), reverse=True):
        files = by_db[name]
        items = relative_items(files)
        depth = choose_depth([item[3] for item in items])
        seeded: dict[tuple[str, ...], list[tuple]] = defaultdict(list)
        for item in items:
            rel = item[3]
            key = rel[:depth] if rel else ("(根目录)",)
            if not key:
                key = ("(根目录)",)
            seeded[key].append(item)
        grouped: dict[tuple[str, ...], list[tuple]] = {}
        for key, members in seeded.items():
            grouped.update(explode(key, members))
        clusters: list[Cluster] = []
        for key, members in grouped.items():
            members.sort(key=lambda item: item[1].casefold())
            cname, label = pretty_parts(key)
            cluster = Cluster(
                db=name,
                key=key,
                name=cname,
                label=label,
                files=[(item[0], item[1], item[2]) for item in members],
                hue=hues[name],
                weight=len(members),
            )
            clusters.append(cluster)
        lib = Library(name=name, hue=hues[name], clusters=clusters, depth=depth)
        lib.r = place_clusters(lib.clusters)
        libraries.append(lib)
        sizes = sorted(c.weight for c in clusters)
        median = sizes[len(sizes) // 2] if sizes else 0
        biggest = sorted(clusters, key=lambda c: c.weight, reverse=True)[:4]
        sample = ", ".join(f"{c.name}({c.weight})" for c in biggest)
        print(
            f"  {display_db(name):<22} files={len(files):>7}  "
            f"clusters={len(clusters):>5}  depth={depth}  median={median}  max={sizes[-1] if sizes else 0}",
            flush=True,
        )
        print(f"    {sample}", flush=True)

    report("place", "正在排布星云…", 0.62)
    separate_islands(libraries)
    total_n = sum(lib.weight for lib in libraries) or 1
    cx = sum(lib.x * lib.weight for lib in libraries) / total_n
    cy = sum(lib.y * lib.weight for lib in libraries) / total_n
    for lib in libraries:
        lib.x -= cx
        lib.y -= cy
        for cluster in lib.clusters:
            cluster.x += lib.x
            cluster.y += lib.y

    report("write", "正在写入星图缓存…", 0.8)
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    if BUILD_DB.exists():
        BUILD_DB.unlink()
    out = sqlite3.connect(BUILD_DB)
    cur = out.cursor()
    cur.executescript(
        """
        PRAGMA journal_mode = OFF;
        PRAGMA synchronous = OFF;
        CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT);
        CREATE TABLE library (
            name TEXT PRIMARY KEY,
            label TEXT,
            hue INTEGER,
            x REAL, y REAL, r REAL,
            n INTEGER,
            depth INTEGER
        );
        CREATE TABLE cluster (
            id INTEGER PRIMARY KEY,
            db_name TEXT,
            name TEXT,
            label TEXT,
            x REAL, y REAL, r REAL,
            n INTEGER,
            hue INTEGER,
            min_d REAL,
            max_d REAL
        );
        CREATE TABLE cluster_file (
            cluster_id INTEGER NOT NULL,
            ord INTEGER NOT NULL,
            file_id INTEGER NOT NULL,
            name TEXT NOT NULL,
            duration REAL,
            PRIMARY KEY (cluster_id, ord)
        );
        """
    )
    cluster_id = 0
    file_rows: list[tuple] = []
    for lib in libraries:
        cur.execute(
            "INSERT INTO library (name, label, hue, x, y, r, n, depth) VALUES (?,?,?,?,?,?,?,?)",
            (lib.name, display_db(lib.name), lib.hue, lib.x, lib.y, lib.r, lib.weight, lib.depth),
        )
        for cluster in lib.clusters:
            cluster_id += 1
            min_d, max_d = cluster.stats()
            cur.execute(
                "INSERT INTO cluster (id, db_name, name, label, x, y, r, n, hue, min_d, max_d) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                (
                    cluster_id, cluster.db, cluster.name, cluster.label,
                    cluster.x, cluster.y, cluster.r, cluster.weight, cluster.hue,
                    min_d, max_d,
                ),
            )
            for ord_, (file_id, fname, duration) in enumerate(cluster.files):
                file_rows.append((cluster_id, ord_, file_id, fname, duration))
                if len(file_rows) >= 8000:
                    cur.executemany(
                        "INSERT INTO cluster_file (cluster_id, ord, file_id, name, duration) "
                        "VALUES (?,?,?,?,?)",
                        file_rows,
                    )
                    file_rows.clear()
    if file_rows:
        cur.executemany(
            "INSERT INTO cluster_file (cluster_id, ord, file_id, name, duration) VALUES (?,?,?,?,?)",
            file_rows,
        )
    cur.execute("CREATE INDEX ix_cluster_file_file ON cluster_file(file_id)")
    cur.execute("CREATE INDEX ix_cluster_db ON cluster(db_name)")
    cur.executemany(
        "INSERT INTO meta (key, value) VALUES (?, ?)",
        [
            ("version", LAYOUT_VERSION),
            ("source_mtime_ns", str(SFX_DB.stat().st_mtime_ns)),
            ("source", str(SFX_DB)),
            ("files", str(total_n)),
            ("clusters", str(cluster_id)),
            ("built_at", str(int(time.time()))),
        ],
    )
    out.commit()
    out.close()
    os.replace(BUILD_DB, NEBULA_DB)
    elapsed = time.time() - t0
    message = f"完成：{total_n:,} 个文件，{cluster_id:,} 个星团，用时 {elapsed:.1f} 秒"
    report("done", message, 1.0)
    return {"files": total_n, "clusters": cluster_id, "seconds": elapsed}


def ensure_layout(progress=None, force: bool = False) -> dict:
    if not force and cache_valid():
        if progress:
            progress("done", "星图已就绪", 1.0)
        return {"cached": True}
    return build(progress)


if __name__ == "__main__":
    ensure_layout(force=True)
