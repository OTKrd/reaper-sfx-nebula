"""后台算声音向量（按声音找相似用）。星云里点「开始计算」时启动，也可以手动跑：

    python audio_build.py

已经算过、文件没变的跳过，所以可以随时停、下次接着算。停：星云里点「暂停」，或建 data/audio_*/stop 文件。
进程优先级调低，免得影响 REAPER。
"""

from __future__ import annotations

import json
import os
import queue
import sqlite3
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import numpy as np

import audio_sim as A
import layout_build

BATCH = 16
READERS = 4


def _low_priority() -> None:
    if os.name != "nt":
        return
    try:
        import ctypes

        BELOW_NORMAL = 0x4000
        ctypes.windll.kernel32.SetPriorityClass(ctypes.windll.kernel32.GetCurrentProcess(), BELOW_NORMAL)
    except Exception:  # noqa: BLE001
        pass


def _take_lock() -> bool:
    A.DATA_DIR.mkdir(parents=True, exist_ok=True)
    for _ in range(2):
        try:
            fd = os.open(A.LOCK_PATH, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            os.write(fd, str(os.getpid()).encode())
            os.close(fd)
            return True
        except FileExistsError:
            if A.running():
                return False
            try:
                A.LOCK_PATH.unlink()
            except OSError:
                pass
    return False


def _progress(**kwargs) -> None:
    tmp = A.PROGRESS_PATH.with_suffix(".tmp")
    tmp.write_text(json.dumps(kwargs, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, A.PROGRESS_PATH)


def _todo(store: sqlite3.Connection) -> tuple[list[tuple[str, int, int]], int]:
    src = sqlite3.connect(layout_build.SFX_DB)
    try:
        rows = src.execute("SELECT path, size, mtime FROM sfx").fetchall()
    finally:
        src.close()
    have = {path: (size, mtime) for path, size, mtime in store.execute("SELECT path, size, mtime FROM vec")}
    todo = []
    for path, size, mtime in rows:
        if not path:
            continue
        if have.get(A.path_key(path)) == (size, mtime):
            continue
        todo.append((path, size, mtime))
    todo.sort(key=lambda item: item[0].lower())  # 同一个文件夹挨着读，硬盘寻道少一些
    return todo, len(rows)


def main() -> int:
    _low_priority()
    if not _take_lock():
        print("[audio] 已经有一个进程在算", flush=True)
        return 0
    stop_flag = threading.Event()

    def heartbeat():
        while not stop_flag.wait(20):
            try:
                os.utime(A.LOCK_PATH)
            except OSError:
                pass

    threading.Thread(target=heartbeat, daemon=True).start()
    try:
        return _run()
    except Exception as exc:  # noqa: BLE001
        _progress(phase="error", message=f"计算出错：{exc}")
        print(f"[audio] 出错：{exc}", flush=True)
        raise
    finally:
        stop_flag.set()
        try:
            A.LOCK_PATH.unlink()
        except OSError:
            pass


def _run() -> int:
    import torch

    torch.set_num_threads(max(1, (os.cpu_count() or 4) - 2))
    store = A.connect_store()
    todo, total = _todo(store)
    print(f"[audio] {time.strftime('%Y-%m-%d %H:%M:%S')} 共 {total:,} 个文件，要算 {len(todo):,} 个", flush=True)
    if not todo:
        _progress(phase="done", message="声音向量已全部算完")
        return 0
    _progress(phase="model", message="正在加载声音模型…")
    model, extractor = A.load_model()

    with open(A.VEC_PATH, "ab") as out:
        next_row = out.tell() // A.ROW_BYTES
        out.seek(next_row * A.ROW_BYTES)
        out.truncate()  # 上次中断时可能留了半行

        def read(item):
            try:
                wave = A.read_clip(item[0])
                return item, (None if wave is None else A.features(extractor, wave))
            except Exception:  # noqa: BLE001 - 坏文件、格式不支持
                return item, None

        loaded: queue.Queue = queue.Queue(maxsize=BATCH * 4)

        def feeder():
            # Executor.map 会一次把所有任务交出去、读到的音频全堆在内存里，这里限制同时在读的数量
            with ThreadPoolExecutor(READERS) as pool:
                pending: list = []
                for item in todo:
                    if A.STOP_PATH.exists():
                        break
                    pending.append(pool.submit(read, item))
                    if len(pending) >= READERS * 4:
                        loaded.put(pending.pop(0).result())
                for future in pending:
                    if A.STOP_PATH.exists():
                        break
                    loaded.put(future.result())
            loaded.put(None)

        threading.Thread(target=feeder, daemon=True).start()
        started = time.time()
        done = failed = 0
        finished = False
        while not finished:
            batch, bad = [], []
            while len(batch) < BATCH:
                result = loaded.get()
                if result is None:
                    finished = True
                    break
                item, wave = result
                (bad if wave is None else batch).append((item, wave))
            if batch:
                vecs = A.encode_features(model, [feat for _item, feat in batch]).astype(np.float16)
                out.write(vecs.tobytes())
                out.flush()
            records = []
            for i, (item, _wave) in enumerate(batch):
                records.append((A.path_key(item[0]), item[1], item[2], next_row + i))
            next_row += len(batch)
            records += [(A.path_key(item[0]), item[1], item[2], -1) for item, _wave in bad]
            if records:
                store.executemany("INSERT OR REPLACE INTO vec (path, size, mtime, row) VALUES (?, ?, ?, ?)", records)
                store.commit()
            done += len(records)
            failed += len(bad)
            elapsed = max(1e-6, time.time() - started)
            rate = done / elapsed
            left = len(todo) - done
            if A.STOP_PATH.exists():
                _progress(phase="paused", message="已暂停，下次接着算", failed=failed)
                print(f"[audio] 暂停，本次算了 {done:,} 个", flush=True)
                return 0
            if done % (BATCH * 8) < len(records) or finished:
                _progress(
                    phase="encode",
                    message=f"本次 {done:,}/{len(todo):,}",
                    failed=failed,
                    rate=round(rate, 2),
                    eta_s=int(left / rate) if rate > 0 else None,
                )
    _progress(phase="done", message="声音向量已全部算完", failed=failed)
    print(f"[audio] {time.strftime('%Y-%m-%d %H:%M:%S')} 完成，本次 {done:,} 个，读不了 {failed:,} 个", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
