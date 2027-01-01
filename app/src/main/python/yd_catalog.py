# -*- coding: utf-8 -*-
"""云碟音乐 · 群文件本地索引（catalog）

背景：
    bdp 的 `gsearch` 是「每次全量遍历群目录 + 30 分钟目录缓存」的模式。
    群里的音乐库有上万个目录、十万多个文件，一次冷搜索要好几分钟，
    而界面/接口最多只能等 40 秒 —— 于是搜索经常返回空结果（不是没有歌，是没扫到）。

方案：
    后台线程用 bdp 的 listFiles 接口把群分享库的目录树逐层抓下来，落进本地 SQLite。
    - 走常驻的 node worker（yd_crawl_worker.js）批量并发抓，一个目录几十毫秒，十分钟内建完
    - 搜索直接查本地表（毫秒级、结果完整）；名称做过「去标点归一化」，周杰伦晴天 / 周杰伦-晴天 都能命中
    - 目录按 12 小时 TTL 增量刷新，抓取中断不影响使用：已落库的部分马上能搜到
"""
import json
import os
import re
import sqlite3
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

CREATE_NO_WINDOW = 0x08000000

if getattr(sys, "frozen", False):
    BASE_DIR = Path(sys.executable).resolve().parent
else:
    BASE_DIR = Path(__file__).resolve().parent

DATA_DIR = Path(os.getenv("LOCALAPPDATA", str(BASE_DIR))) / "YunDieMusic"
DATA_DIR.mkdir(parents=True, exist_ok=True)
GROUP_CONFIG = DATA_DIR / "bdp_config"
GROUP_CONFIG.mkdir(parents=True, exist_ok=True)
DB_FILE = DATA_DIR / "group_catalog.db"

NODE = BASE_DIR / "runtime" / "node" / "node.exe"
BDP = BASE_DIR / "runtime" / "bdp" / "node_modules" / "baiduwangpan-cli" / "bin" / "bdp.js"

STALE_SECONDS = int(os.getenv("YD_CATALOG_STALE", str(12 * 3600)))
WORKERS = int(os.getenv("YD_CATALOG_WORKERS", "12"))
MAX_PAGES_PER_DIR = 30

_LOCK = threading.Lock()
_WAKE = threading.Event()
_conn = None
_conn_pid = None
_bg_started = False
_norm_ready = False

_NORM_RE = re.compile(r"[^0-9a-z\u4e00-\u9fff]+")
_SPLIT_RE = re.compile(r"[\s\.\-_·,，、/\\()（）\[\]【】]+")


def log(msg):
    try:
        line = time.strftime("%Y-%m-%d %H:%M:%S [catalog] ") + str(msg) + "\n"
        with open(DATA_DIR / "logs" / "catalog.log", "a", encoding="utf-8") as f:
            f.write(line)
    except Exception:
        pass


def norm_text(value):
    """归一化：小写 + 去掉所有标点空格（周杰伦 - 晴天.flac → 周杰伦晴天flac）"""
    return _NORM_RE.sub("", str(value or "").lower())


def _db():
    """单连接 + 锁（同一进程内多线程共用）。"""
    global _conn, _conn_pid
    with _LOCK:
        if _conn is None or _conn_pid != os.getpid():
            DATA_DIR.mkdir(parents=True, exist_ok=True)
            _conn = sqlite3.connect(str(DB_FILE), check_same_thread=False, timeout=30)
            _conn.row_factory = sqlite3.Row
            _conn.execute("PRAGMA journal_mode=WAL")
            _conn.execute("PRAGMA synchronous=NORMAL")
            _conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS dirs (
                    gid TEXT NOT NULL,
                    fs_id TEXT NOT NULL,
                    path TEXT,
                    from_uk TEXT,
                    msg_id TEXT,
                    scanned_at REAL,
                    files_n INTEGER DEFAULT 0,
                    error TEXT,
                    PRIMARY KEY (gid, fs_id)
                );
                CREATE TABLE IF NOT EXISTS files (
                    gid TEXT NOT NULL,
                    fs_id TEXT NOT NULL,
                    name TEXT,
                    norm TEXT,
                    path TEXT,
                    size INTEGER,
                    category INTEGER,
                    from_uk TEXT,
                    msg_id TEXT,
                    ctime TEXT,
                    mtime TEXT,
                    seen_at REAL,
                    PRIMARY KEY (gid, fs_id)
                );
                CREATE TABLE IF NOT EXISTS shares (
                    gid TEXT NOT NULL,
                    fs_id TEXT NOT NULL,
                    name TEXT,
                    scanned_at REAL,
                    PRIMARY KEY (gid, fs_id)
                );
                CREATE INDEX IF NOT EXISTS idx_files_gid ON files(gid);
                CREATE INDEX IF NOT EXISTS idx_files_name ON files(name);
                CREATE INDEX IF NOT EXISTS idx_dirs_scan ON dirs(scanned_at);
                """
            )
            # v1.2.0 的旧库没有 norm 列：补上，后面回填
            cols = [r[1] for r in _conn.execute("PRAGMA table_info(files)").fetchall()]
            if "norm" not in cols:
                _conn.execute("ALTER TABLE files ADD COLUMN norm TEXT")
                _conn.commit()
            _conn_pid = os.getpid()
        return _conn


def ensure_norm():
    """把旧库里没有 norm 的记录补上（只跑一次，十万行约 1 秒）。"""
    global _norm_ready
    if _norm_ready:
        return
    conn = _db()
    with _LOCK:
        rows = conn.execute("SELECT fs_id, gid, name FROM files WHERE norm IS NULL").fetchall()
    if rows:
        with _LOCK:
            conn.executemany(
                "UPDATE files SET norm = ? WHERE gid = ? AND fs_id = ?",
                [(norm_text(r[2]), r[1], r[0]) for r in rows],
            )
            conn.commit()
        log("回填 norm 字段 %d 行" % len(rows))
    _norm_ready = True


def _bdp_json(args, timeout=45):
    if not NODE.exists() or not BDP.exists():
        return None, "群文件组件缺失：node.exe 或 bdp.js 不存在"
    env = os.environ.copy()
    env["BDP_CONFIG_DIR"] = str(GROUP_CONFIG)
    env["PYTHONIOENCODING"] = "utf-8"
    try:
        proc = subprocess.run(
            [str(NODE), str(BDP)] + args,
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=timeout, creationflags=CREATE_NO_WINDOW, env=env, cwd=str(BASE_DIR),
        )
        txt = (proc.stdout or "") + (proc.stderr or "")
    except subprocess.TimeoutExpired:
        return None, "超时（%ss）" % timeout
    except Exception as e:  # noqa: BLE001
        return None, str(e)
    body = txt.strip()
    try:
        return json.loads(body), ""
    except Exception:
        pass
    cand = []
    for opener, closer in (("{", "}"), ("[", "]")):
        s = body.find(opener)
        e = body.rfind(closer)
        if s >= 0 and e > s:
            cand.append((s, e))
    for s, e in sorted(cand):
        try:
            return json.loads(body[s:e + 1]), ""
        except Exception:
            continue
    return None, txt[-300:]


def _gls_page(gid, fs_id, from_uk, msg_id, page):
    args = ["gls", str(gid), str(fs_id), "--page", str(page), "--page-size", "100", "--json"]
    if from_uk:
        args += ["--from-uk", str(from_uk)]
    if msg_id:
        args += ["--msg-id", str(msg_id)]
    return _bdp_json(args, 45)


def _worker_path():
    cands = [BASE_DIR / "yd_crawl_worker.js"]
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        cands.append(Path(meipass) / "yd_crawl_worker.js")
    cands.append(DATA_DIR / "yd_crawl_worker.js")
    for c in cands:
        try:
            if c.exists():
                return c
        except Exception:
            pass
    return None


def _crawl_worker(rows, concurrency=None, timeout=240):
    """常驻 node worker 批量抓一批目录。失败返回 None（调用方退回逐目录 gls）。"""
    worker = _worker_path()
    if not worker or not NODE.exists():
        return None
    concurrency = int(concurrency or WORKERS)
    tasks = [{
        "gid": str(r["gid"]), "fsId": str(r["fs_id"]),
        "fromUk": str(r["from_uk"] or ""), "msgId": str(r["msg_id"] or ""),
    } for r in rows]
    env = os.environ.copy()
    env["BDP_CONFIG_DIR"] = str(GROUP_CONFIG)
    env["BDP_ROOT"] = str(BASE_DIR / "runtime" / "bdp" / "node_modules" / "baiduwangpan-cli")
    env["PYTHONIOENCODING"] = "utf-8"
    payload = json.dumps({"tasks": tasks, "concurrency": concurrency, "maxPages": MAX_PAGES_PER_DIR}, ensure_ascii=False)
    t0 = time.time()
    try:
        p = subprocess.run(
            [str(NODE), str(worker)],
            input=payload, capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=timeout, creationflags=CREATE_NO_WINDOW, env=env, cwd=str(BASE_DIR),
        )
    except subprocess.TimeoutExpired:
        log("worker 抓取超时（%ss，%d 个目录）" % (timeout, len(rows)))
        return None
    except Exception as e:  # noqa: BLE001
        log("worker 异常：%r" % (e,))
        return None
    if p.returncode != 0 or not (p.stdout or "").strip():
        log("worker 退出码 %s：%s" % (p.returncode, (p.stderr or "")[-200:]))
        return None
    try:
        data = json.loads(p.stdout)
    except Exception:
        log("worker 输出无法解析：%s" % (p.stdout or "")[:200])
        return None
    by_key = {}
    for item in data.get("results") or []:
        by_key[(str(item.get("gid")), str(item.get("fsId")))] = item
    out = []
    for r in rows:
        item = by_key.get((str(r["gid"]), str(r["fs_id"])))
        if item is None:
            out.append((r, [], "worker 未返回该目录"))
        else:
            out.append((r, item.get("files") or [], str(item.get("error") or "")))
    log("worker 抓取 %d 个目录，耗时 %.1fs" % (len(rows), time.time() - t0))
    return out


def _scan_one(row):
    """逐目录兜底：抓一个目录的全部页，返回 (row, entries, error)。"""
    gid = row["gid"]
    entries = []
    page = 1
    err = ""
    while True:
        data, error = _gls_page(gid, row["fs_id"], row["from_uk"], row["msg_id"], page)
        if data is None:
            err = error
            break
        items = data.get("files") or []
        entries.extend(items)
        if not data.get("hasMore") or page >= MAX_PAGES_PER_DIR:
            break
        page += 1
    return row, entries, err


def ensure_shares(gid, refresh=False):
    """抓群分享库列表，作为目录树的根。手动刷新时绕过顶层列表缓存。"""
    gid = str(gid)
    args = ["gshares", gid, "--json"]
    if refresh:
        args.append("--no-cache")
    data, err = _bdp_json(args, 45)
    if data is None:
        log("gshares %s 失败：%s" % (gid, err))
        return 0
    rows = data if isinstance(data, list) else (data.get("files") or data.get("shares") or [])
    now = time.time()
    added = 0
    conn = _db()
    with _LOCK:
        for it in rows or []:
            fs = str(it.get("fsId") or it.get("fs_id") or "")
            if not fs:
                continue
            conn.execute(
                "INSERT OR IGNORE INTO shares (gid, fs_id, name, scanned_at) VALUES (?,?,?,?)",
                (gid, fs, it.get("name") or "", now),
            )
            if it.get("isDir"):
                cur = conn.execute(
                    "INSERT OR IGNORE INTO dirs (gid, fs_id, path, from_uk, msg_id, scanned_at) VALUES (?,?,?,?,?,NULL)",
                    (gid, fs, it.get("name") or "", it.get("fromUk") or "", it.get("msgId") or ""),
                )
                added += cur.rowcount
            else:
                name = (it.get("name") or "").rsplit("/", 1)[-1]
                conn.execute(
                    "INSERT OR REPLACE INTO files (gid, fs_id, name, norm, path, size, category, from_uk, msg_id, ctime, mtime, seen_at)"
                    " VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                    (gid, fs, name, norm_text(name), it.get("name") or "",
                     it.get("size") or 0, it.get("category") or 0, it.get("fromUk") or "",
                     it.get("msgId") or "", it.get("ctime") or "", it.get("mtime") or "", now),
                )
        conn.commit()
    log("gshares %s：分享 %d 条，新增根目录 %d" % (gid, len(rows or []), added))
    return added


def _pending_dirs(conn, gid, limit):
    cutoff = time.time() - STALE_SECONDS
    sql = "SELECT * FROM dirs WHERE (scanned_at IS NULL OR scanned_at < ? OR (error IS NOT NULL AND trim(error) <> ''))"
    args = [cutoff]
    if gid:
        sql += " AND gid = ?"
        args.append(str(gid))
    sql += " ORDER BY (scanned_at IS NOT NULL), scanned_at ASC, path ASC LIMIT ?"
    args.append(limit)
    return [dict(r) for r in conn.execute(sql, args).fetchall()]


def _apply_results(results):
    """把一批 (row, entries, err) 写进库。返回 (扫描目录数, 新增/更新文件数, 新增目录数)。"""
    conn = _db()
    scanned = new_files = new_dirs = 0
    now = time.time()
    with _LOCK:
        for row, entries, err in results:
            scanned += 1
            for it in entries:
                fs = str(it.get("fsId") or it.get("fs_id") or "")
                name = it.get("name") or ""
                path = it.get("path") or (row["path"] or "") + "/" + name
                if not fs:
                    continue
                if it.get("isDir"):
                    cur = conn.execute(
                        "INSERT OR IGNORE INTO dirs (gid, fs_id, path, from_uk, msg_id, scanned_at) VALUES (?,?,?,?,?,NULL)",
                        (row["gid"], fs, path, it.get("fromUk") or row["from_uk"] or "",
                         it.get("msgId") or row["msg_id"] or ""),
                    )
                    new_dirs += max(cur.rowcount, 0)
                else:
                    conn.execute(
                        "INSERT OR REPLACE INTO files (gid, fs_id, name, norm, path, size, category, from_uk, msg_id, ctime, mtime, seen_at)"
                        " VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                        (row["gid"], fs, name, norm_text(name), path, it.get("size") or 0,
                         it.get("category") or 0, it.get("fromUk") or row["from_uk"] or "",
                         it.get("msgId") or row["msg_id"] or "", it.get("ctime") or "",
                         it.get("mtime") or "", now),
                    )
                    new_files += 1
            conn.execute(
                "UPDATE dirs SET scanned_at = ?, files_n = ?, error = ? WHERE gid = ? AND fs_id = ?",
                (now, len(entries), (err or "")[:200], row["gid"], row["fs_id"]),
            )
        conn.commit()
    return scanned, new_files, new_dirs


def crawl_batch(gid=None, dirs=None, workers=None):
    """扫描一批待抓目录，落库。返回 (扫描目录数, 新增文件数, 新增目录数)。"""
    conn = _db()
    with _LOCK:
        rows = _pending_dirs(conn, gid, dirs or WORKERS * 20)
    if not rows:
        return 0, 0, 0
    results = _crawl_worker(rows, workers)
    if results is None:
        # 兜底：逐目录 gls（老办法，慢）
        with ThreadPoolExecutor(max_workers=max(1, min(workers or 8, 8))) as ex:
            results = list(ex.map(_scan_one, rows))
    return _apply_results(results)


def search(words, gid=None, limit=200):
    """本地索引搜索：按拆词做 AND 包含匹配；limit=0 时返回全部匹配，不再截断。"""
    text = str(words or "").strip()
    if not text:
        return []
    ensure_norm()
    tokens = [norm_text(t) for t in _SPLIT_RE.split(text)]
    tokens = [t for t in tokens if t]
    if not tokens:
        tokens = [norm_text(text)]
    if not tokens:
        return []

    def run(toks, limit_n):
        sql = "SELECT * FROM files WHERE 1=1"
        args = []
        if gid:
            sql += " AND gid = ?"
            args.append(str(gid))
        for t in toks:
            sql += " AND norm LIKE ?"
            args.append("%" + t + "%")
        sql += " ORDER BY length(name) ASC, name ASC"
        limit_value = int(limit_n or 0)
        if limit_value > 0:
            sql += " LIMIT ?"
            args.append(limit_value)
        conn = _db()
        with _LOCK:
            return [dict(r) for r in conn.execute(sql, args).fetchall()]

    rows = run(tokens, limit)
    if rows:
        return rows
    # 兜底 1：整句归一化（比如「周 杰 伦」这种被拆开的写法 / 「周杰伦-晴天」）
    whole = norm_text(text)
    if whole and len(tokens) > 1:
        rows = run([whole], limit)
        if rows:
            return rows
    # 兜底 2：语音输入常把「.」说成「点」，例如「03点繁花点dts」→「03.繁花.dts」
    if "点" in text:
        alt = [norm_text(t) for t in _SPLIT_RE.split(text.replace("点", "."))]
        alt = [t for t in alt if t]
        if alt and alt != tokens:
            rows = run(alt, limit)
            if rows:
                return rows
    return []


def snapshot(gid=None):
    """本地诊断用：只读文件名与目录扫描状态，不暴露分享来源参数或登录凭据。"""
    conn = _db()
    with _LOCK:
        args = [str(gid)] if gid else []
        suffix = " WHERE gid=?" if gid else ""
        shares = [dict(r) for r in conn.execute(
            "SELECT gid,name,scanned_at FROM shares" + suffix + " ORDER BY name", args).fetchall()]
        dirs = [dict(r) for r in conn.execute(
            "SELECT gid,path,scanned_at,files_n,error FROM dirs" + suffix + " ORDER BY path", args).fetchall()]
    return {"topShares": shares, "directories": dirs}


def stats(gid=None):
    conn = _db()
    with _LOCK:
        if gid:
            files_n = conn.execute("SELECT COUNT(*) FROM files WHERE gid=?", (str(gid),)).fetchone()[0]
            shares_n = conn.execute("SELECT COUNT(*) FROM shares WHERE gid=?", (str(gid),)).fetchone()[0]
            names = [r[0] for r in conn.execute("SELECT name FROM files WHERE gid=?", (str(gid),)).fetchall()]
            dirs_n = conn.execute("SELECT COUNT(*) FROM dirs WHERE gid=?", (str(gid),)).fetchone()[0]
            done_n = conn.execute("SELECT COUNT(*) FROM dirs WHERE gid=? AND scanned_at IS NOT NULL AND (error IS NULL OR trim(error) = '')", (str(gid),)).fetchone()[0]
            last = conn.execute("SELECT MAX(scanned_at) FROM dirs WHERE gid=?", (str(gid),)).fetchone()[0]
        else:
            files_n = conn.execute("SELECT COUNT(*) FROM files").fetchone()[0]
            shares_n = conn.execute("SELECT COUNT(*) FROM shares").fetchone()[0]
            names = [r[0] for r in conn.execute("SELECT name FROM files").fetchall()]
            dirs_n = conn.execute("SELECT COUNT(*) FROM dirs").fetchone()[0]
            done_n = conn.execute("SELECT COUNT(*) FROM dirs WHERE scanned_at IS NOT NULL AND (error IS NULL OR trim(error) = '')").fetchone()[0]
            last = conn.execute("SELECT MAX(scanned_at) FROM dirs").fetchone()[0]
    audio_ext = (".mp3", ".flac", ".wav", ".m4a", ".aac", ".ogg", ".opus", ".wma",
                 ".mflac", ".mgg", ".ncm", ".kgm", ".kgma", ".kwm", ".dts")
    audio_n = sum(1 for name in names if str(name or "").lower().endswith(audio_ext))
    return {
        "files": files_n, "topShares": shares_n, "audioFiles": audio_n,
        "dirs": dirs_n, "dirsScanned": done_n,
        "pendingDirs": max(dirs_n - done_n, 0),
        "lastScanAt": int(last) if last else 0,
        "db": str(DB_FILE),
    }


def refresh(gid=None):
    """同时刷新顶层分享与已抓目录；不能只把旧目录标过期而漏掉新分享。"""
    conn = _db()
    with _LOCK:
        if gid:
            targets = [str(gid)]
            conn.execute("UPDATE dirs SET scanned_at = NULL WHERE gid=?", (str(gid),))
        else:
            targets = [str(r[0]) for r in conn.execute("SELECT DISTINCT gid FROM shares").fetchall()]
            conn.execute("UPDATE dirs SET scanned_at = NULL")
        conn.commit()
    for target in targets:
        ensure_shares(target, refresh=True)
    _WAKE.set()
    return {"refreshed": targets, "pendingDirs": stats(gid).get("pendingDirs", 0),
            "topShares": stats(gid).get("topShares", 0)}


def refresh_all():
    refresh(None)


def _loop():
    while True:
        try:
            conn = _db()
            with _LOCK:
                gids = [r[0] for r in conn.execute("SELECT DISTINCT gid FROM shares").fetchall()]
            for gid in gids:
                if not _pending_dirs(_db(), gid, 1):
                    ensure_shares(gid)
            scanned, files, dirs = crawl_batch(None, dirs=WORKERS * 20)
            if scanned:
                log("批次完成：目录 %d，新文件 %d，新目录 %d；总计 %s" % (scanned, files, dirs, stats()))
                time.sleep(0.5)
            else:
                _WAKE.wait(300)
                _WAKE.clear()
        except Exception as e:  # noqa: BLE001
            log("后台抓取异常：%r" % (e,))
            time.sleep(30)


def start_background():
    """启动后台增量抓取线程（幂等）。"""
    global _bg_started
    if _bg_started:
        return False
    _bg_started = True
    t = threading.Thread(target=_loop, name="yd-catalog", daemon=True)
    t.start()
    log("后台索引线程已启动，DB=%s" % DB_FILE)
    return True


if __name__ == "__main__":
    # 手动跑：python yd_catalog.py [gid] [批次数]
    target = sys.argv[1] if len(sys.argv) > 1 else ""
    rounds = int(sys.argv[2]) if len(sys.argv) > 2 else 3
    if target:
        ensure_shares(target)
    for i in range(rounds):
        s, f, d = crawl_batch(target or None)
        print("round %d: scanned=%d new_files=%d new_dirs=%d stats=%s" % (i + 1, s, f, d, stats(target or None)), flush=True)
        if not s:
            break