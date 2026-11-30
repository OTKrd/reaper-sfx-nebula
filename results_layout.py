"""搜索 / 找相似结果的结果视图排布。

只取相关度最高的一批文件，按语义向量重新分组，再按相关度从里往外铺开：
越靠中心越相关，每组占一块扇区。语义索引没就绪时按原来的星团分组。
"""

from __future__ import annotations

import math
import re
import sqlite3
from collections import Counter
from pathlib import PureWindowsPath

import numpy as np

import audio_sim
import semantic

LIMIT = 500
MAX_GROUPS = 10
SECTOR_GAP = 0.07  # 扇区之间留的空隙（弧度）
MIN_SECTOR = 0.16
MIN_SPACING = 1.9  # 两颗星之间的最小距离（世界单位）
RADIAL_SLACK = 0.12  # 挤不下时允许沿半径方向偏离的比例


def build(ids: list[int], places: dict[int, int], sfx_db, seed_id: int | None = None,
          cluster_names: dict[int, str] | None = None, query: str = "", group_by: str = "name") -> dict:
    ids = [file_id for file_id in ids if file_id in places][:LIMIT]
    if not ids:
        return {"points": [], "groups": [], "radius": 0, "n": 0}
    info = _load_rows(sfx_db, ids + ([seed_id] if seed_id is not None else []))
    ids = [file_id for file_id in ids if file_id in info]
    n = len(ids)
    if n == 0:
        return {"points": [], "groups": [], "radius": 0, "n": 0}

    # 按声音找相似时按声音分组，否则按名字的语义分组
    vectors = audio_sim.vectors_for(ids) if group_by == "audio" else None
    if vectors is None:
        vectors = semantic.vectors_for(ids)
    if vectors is not None:
        assign, centroids = _kmeans(vectors, _group_count(n))
    else:
        assign, centroids = _by_cluster(ids, places)
    k = int(assign.max()) + 1
    order = _sector_order(centroids, k)
    sizes = np.bincount(assign, minlength=k)

    radius = math.sqrt(n) * 1.45 + 2.0
    inner = radius * (0.12 if seed_id is not None else 0.05)
    ranks = np.arange(n)
    rad = inner + (radius - inner) * np.sqrt((ranks + 0.5) / n)

    # 每组的扇区：宽度按人数分，最少 MIN_SECTOR
    usable = 2 * math.pi - SECTOR_GAP * (k if k > 1 else 0)
    share = np.maximum(sizes / n * usable, MIN_SECTOR if k > 1 else 0)
    share = share / share.sum() * usable
    start = {}
    angle = -math.pi / 2
    for g in order:
        start[g] = angle
        angle += share[g] + (SECTOR_GAP if k > 1 else 0)

    theta = np.zeros(n)
    golden = (math.sqrt(5) - 1) / 2
    for g in range(k):
        members = np.flatnonzero(assign == g)  # 已按相关度排好
        for j, row in enumerate(members):
            frac = (0.5 + j * golden) % 1.0
            theta[row] = start[g] + share[g] * (0.06 + 0.88 * frac)
    theta, rad = _relax(theta, rad, assign, start, share)

    xs = rad * np.cos(theta)
    ys = rad * np.sin(theta)
    names = _labels(ids, info, assign, k, places, cluster_names or {}, query)

    points = []
    for row, file_id in enumerate(ids):
        meta = info[file_id]
        points.append({
            "id": file_id,
            "name": meta["name"],
            "duration": meta["duration"],
            "db": meta["db"],
            "cluster_id": places.get(file_id),
            "x": round(float(xs[row]), 3),
            "y": round(float(ys[row]), 3),
            "g": int(assign[row]),
            "rank": row,
        })
    groups = []
    for g in range(k):
        mid = start[g] + share[g] / 2
        groups.append({
            "id": g,
            "label": names[g],
            "n": int(sizes[g]),
            "angle": round(mid, 4),
            "a0": round(start[g], 4),
            "a1": round(start[g] + share[g], 4),
        })
    seed = None
    if seed_id is not None and seed_id in info:
        meta = info[seed_id]
        seed = {"id": seed_id, "name": meta["name"], "duration": meta["duration"], "db": meta["db"],
                "cluster_id": places.get(seed_id), "x": 0.0, "y": 0.0, "g": -1, "rank": -1}
    return {"points": points, "groups": groups, "radius": round(radius, 3), "inner": round(inner, 3),
            "n": n, "seed": seed, "semantic": vectors is not None}


def _group_count(n: int) -> int:
    if n < 12:
        return 1
    return int(min(MAX_GROUPS, max(2, round(math.sqrt(n / 5)))))


def _kmeans(x: np.ndarray, k: int, iters: int = 30):
    x = x / (np.linalg.norm(x, axis=1, keepdims=True) + 1e-12)
    n = len(x)
    k = min(k, n)
    rng = np.random.default_rng(0)
    centers = [x[0]]  # 第一名当第一个中心，结果稳定
    for _ in range(1, k):
        sim = np.max(np.stack([x @ c for c in centers]), axis=0)
        dist = np.clip(1 - sim, 0, None) ** 2
        if dist.sum() <= 0:
            break
        centers.append(x[rng.choice(n, p=dist / dist.sum())])
    c = np.stack(centers)
    assign = np.zeros(n, dtype=np.int64)
    for _ in range(iters):
        new = np.argmax(x @ c.T, axis=1)
        if _ and np.array_equal(new, assign):
            break
        assign = new
        for g in range(len(c)):
            members = x[assign == g]
            if len(members):
                m = members.mean(axis=0)
                c[g] = m / (np.linalg.norm(m) + 1e-12)
    # 重新编号，去掉空组；组号按组里最相关的那条排序
    used = []
    for g in assign:
        if g not in used:
            used.append(int(g))
    remap = {old: new for new, old in enumerate(used)}
    assign = np.asarray([remap[int(g)] for g in assign], dtype=np.int64)
    return assign, c[used]


def _by_cluster(ids, places):
    counts = Counter(places[file_id] for file_id in ids)
    top = [cid for cid, _ in counts.most_common(MAX_GROUPS - 1)]
    slot = {}
    assign = []
    for file_id in ids:
        cid = places[file_id]
        key = cid if cid in top else "other"
        if key not in slot:
            slot[key] = len(slot)
        assign.append(slot[key])
    return np.asarray(assign, dtype=np.int64), None


def _sector_order(centroids, k: int) -> list[int]:
    """让意思相近的组挨着：把组中心投到二维，按角度排一圈。"""
    if centroids is None or k <= 2:
        return list(range(k))
    c = centroids - centroids.mean(axis=0)
    try:
        u, s, _vt = np.linalg.svd(c, full_matrices=False)
    except np.linalg.LinAlgError:
        return list(range(k))
    xy = u[:, :2] * s[:2]
    ang = np.arctan2(xy[:, 1], xy[:, 0])
    order = list(np.argsort(ang))
    first = order.index(0)  # 最相关那条所在的组放在正上方
    return [int(g) for g in order[first:] + order[:first]]


def _relax(theta, rad, assign, start, share, rounds: int = 90):
    """在自己的扇区里推开挤在一起的星。主要沿圆周推；半径（代表相关度）只允许小幅偏离。"""
    n = len(theta)
    if n < 2:
        return theta, rad
    lo = np.asarray([start[g] + share[g] * 0.03 for g in assign])
    hi = np.asarray([start[g] + share[g] * 0.97 for g in assign])
    base = rad.copy()
    rad = rad.copy()
    slack = np.maximum(base * RADIAL_SLACK, MIN_SPACING * 0.6)
    diag = np.arange(n)
    spacing = np.float32(MIN_SPACING)
    # n×n 的距离矩阵用 float32、原地算，500 个点时比原来快约 5 倍，结果差别在 1e-4 以内
    for _ in range(rounds):
        x = (rad * np.cos(theta)).astype(np.float32)
        y = (rad * np.sin(theta)).astype(np.float32)
        dx = x[:, None] - x[None, :]
        dy = y[:, None] - y[None, :]
        d = np.sqrt(dx * dx + dy * dy)
        d[diag, diag] = 1e9
        push = (spacing - d) / d
        np.maximum(push, 0, out=push)
        if not push.any():
            break
        fx = (push * dx).sum(axis=1, dtype=np.float64) * 0.5
        fy = (push * dy).sum(axis=1, dtype=np.float64) * 0.5
        tangential = -np.sin(theta) * fx + np.cos(theta) * fy
        radial = np.cos(theta) * fx + np.sin(theta) * fy
        theta = np.clip(theta + tangential / np.maximum(rad, 0.5), lo, hi)
        rad = np.clip(rad + radial * 0.5, base - slack, base + slack)
    return theta, rad


def _labels(ids, info, assign, k, places, cluster_names, query: str = "") -> list[str]:
    """组名取这组文件名里比其他组明显更常见的词。文件夹名多是厂商和库名，不参与。"""
    n = len(ids)
    skip = {word.casefold() for word in semantic._tokens(query)}  # noqa: SLF001
    docs = []
    for file_id in ids:
        meta = info[file_id]
        lib_words = {w.casefold() for w in semantic._tokens(meta["db"])}  # noqa: SLF001
        stem = _PUNCT.sub(" ", PureWindowsPath(meta["path"]).stem)
        seen = {}
        for word in semantic._tokens(stem):  # noqa: SLF001
            key = word.casefold()
            if key in skip or key in lib_words or key in _LABEL_STOP or any(ch.isdigit() for ch in key):
                continue
            if not semantic.has_cjk(key) and (len(key) < 3 or (word.isupper() and len(word) <= 4)):
                continue
            seen.setdefault(key, word)
        docs.append(seen)
    overall = Counter(key for doc in docs for key in doc)
    labels = []
    for g in range(k):
        rows = np.flatnonzero(assign == g)
        size = len(rows)
        local = Counter(key for row in rows for key in docs[row])
        shown = {}
        for row in rows:
            for key, word in docs[row].items():
                shown.setdefault(key, word)
        scored = []
        for key, count in local.items():
            if size > 3 and count < max(2, 0.25 * size):
                continue
            lift = count / size - (overall[key] - count) / max(1, n - size)
            if lift <= 0.05 and k > 1:
                continue
            scored.append((lift + 0.15 * count / size, key))
        scored.sort(reverse=True)
        words = [shown[key] for _score, key in scored[:2]]
        if not words and local:
            words = [shown[local.most_common(1)[0][0]]]
        if words:
            labels.append(" · ".join(_pretty(word) for word in words))
            continue
        cids = Counter(places.get(ids[row]) for row in rows)
        cid = cids.most_common(1)[0][0] if cids else None
        labels.append(cluster_names.get(cid) or f"第 {g + 1} 组")
    return labels


_PUNCT = re.compile(r"[\[\](){},;:+#@!]+")
_LABEL_STOP = {"wav", "khz", "bit", "one", "neutral", "ueds", "dsgnsrce", "within", "ideas", "fox"}


def _pretty(word: str) -> str:
    return word[:1].upper() + word[1:] if word.islower() else word


def _load_rows(sfx_db, ids: list[int]) -> dict[int, dict]:
    con = sqlite3.connect(sfx_db)
    try:
        out = {}
        for offset in range(0, len(ids), 400):
            chunk = ids[offset:offset + 400]
            marks = ",".join("?" * len(chunk))
            for file_id, path, duration, db_name in con.execute(
                f"SELECT id, path, duration, db_name FROM sfx WHERE id IN ({marks})", chunk
            ):
                out[int(file_id)] = {
                    "path": path or "",
                    "name": PureWindowsPath(path or "").name,
                    "duration": round(float(duration or 0), 3),
                    "db": db_name or "",
                }
        return out
    finally:
        con.close()
