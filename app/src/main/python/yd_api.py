# -*- coding: utf-8 -*-
"""
云碟音乐 · 本地 HTTP 接口服务（供 DeepSeek Harness / DSH 对接）
监听：127.0.0.1:18765
说明：DSH 只调用本接口（云碟音乐），由本服务内部调用 BaiduPCS-Go / bdp 完成搜索与下载。
"""
import json
import os
import re
import sys
import time
import uuid
import shutil
import hashlib
import sqlite3
import threading
import subprocess
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler
from pathlib import Path

try:
    import yd_catalog
except Exception as _e:  # 索引模块缺失时退化为原来的现场遍历搜索，不影响主流程
    yd_catalog = None
    _CATALOG_IMPORT_ERROR = repr(_e)

try:
    import yd_sources  # 通用外部模块注册表；发布包不附带具体音源模块
except Exception as _e:
    yd_sources = None
    _SOURCES_IMPORT_ERROR = repr(_e)

try:
    import yd_sync  # v1.3.2 同步模块：旁路记录元数据 + 18766 对等同步（不阻塞、不改主流程）
except Exception as _e:
    yd_sync = None
    _SYNC_IMPORT_ERROR = repr(_e)

try:
    import yd_player  # 二期：内置播放器的本地/在线/网盘流式读取，不影响既有路由
except Exception as _e:
    yd_player = None
    _PLAYER_IMPORT_ERROR = repr(_e)

APP_NAME = "云碟音乐接口"
HOST = "127.0.0.1"
PORT = int(os.getenv("YD_API_PORT", "18765"))
VERSION = "1.3.1"
AUDIO_EXT = (".mp3", ".flac", ".wav", ".m4a", ".aac", ".ogg", ".opus", ".wma")
# 已识别但当前无法直接播放/发布的音频封装；单列展示，不静默混入可播放曲库。
UNSUPPORTED_AUDIO_EXT = (".mflac", ".mgg", ".ncm", ".kgm", ".kgma", ".kwm")
# 排序优先级：mp3 优先，wav 次之，flac 最后（其余有损格式居中，非音频垫底）
EXT_PRIORITY = {
    ".mp3": 0,
    ".wav": 1,
    ".m4a": 2, ".aac": 2, ".ogg": 2, ".opus": 2, ".wma": 2,
    ".flac": 3,
}
CREATE_NO_WINDOW = 0x08000000

if getattr(sys, "frozen", False):
    BASE_DIR = Path(sys.executable).resolve().parent
else:
    BASE_DIR = Path(__file__).resolve().parent

DATA_DIR = Path(os.getenv("LOCALAPPDATA", str(BASE_DIR))) / "YunDieMusic"
DATA_DIR.mkdir(parents=True, exist_ok=True)
LOG_DIR = DATA_DIR / "logs"
LOG_DIR.mkdir(parents=True, exist_ok=True)
LOG_FILE = LOG_DIR / "api.log"
SETTINGS_FILE = DATA_DIR / "settings.json"
GROUP_CONFIG = DATA_DIR / "bdp_config"
GROUP_CONFIG.mkdir(parents=True, exist_ok=True)

CORE = BASE_DIR / "BaiduPCS-Go.exe"
NODE = BASE_DIR / "runtime" / "node" / "node.exe"
BDP_ROOT = BASE_DIR / "runtime" / "bdp" / "node_modules" / "baiduwangpan-cli"
BDP = BDP_ROOT / "bin" / "bdp.js"
BDP_LIB = BDP_ROOT / "lib"
DEFAULT_SAVE = Path.home() / "Music" / "云碟下载"
LIBRARY_DIR = Path(os.getenv("YD_LIBRARY_DIR", str(Path.home() / "Music" / "CloudDisc")))
CURL = shutil.which("curl") or "curl"

SEARCH_LOCK = threading.Lock()
GROUP_LIST_LOCK = threading.Lock()
GROUP_LIST_CACHE = {"at": 0.0, "items": []}
GROUP_LIST_TTL = 300
JOBS = {}
JOBS_LOCK = threading.Lock()
JOB_TTL = 6 * 3600
RECENT_FILE = DATA_DIR / "recent_library.json"
RECENT_LOCK = threading.Lock()
RECENT_LIMIT = 6
REQUEST_STATS_LOCK = threading.Lock()
REQUEST_STATS = {}
REQUEST_STARTED = time.time()
HTTP_ACCESS_LOG = os.getenv("YD_HTTP_ACCESS_LOG", "1") != "0"


def _record_request(method, raw_path):
    """低开销内存计数，供同设备功耗前后对比；不写请求日志。"""
    path = str(raw_path or "").split("?", 1)[0]
    key = str(method or "UNKNOWN") + " " + path
    with REQUEST_STATS_LOCK:
        REQUEST_STATS[key] = REQUEST_STATS.get(key, 0) + 1


def power_stats():
    with REQUEST_STATS_LOCK:
        counts = dict(REQUEST_STATS)
    with JOBS_LOCK:
        active = sum(1 for job in JOBS.values() if job.get("status") == "running")
    return {"ok": True, "uptimeSec": round(time.time() - REQUEST_STARTED, 3),
            "requests": counts, "requestTotal": sum(counts.values()),
            "pythonThreads": threading.active_count(), "activeJobs": active,
            "threadNames": sorted(t.name for t in threading.enumerate())}


def log(msg):
    try:
        line = time.strftime("%Y-%m-%d %H:%M:%S ") + str(msg) + "\n"
        with open(LOG_FILE, "a", encoding="utf-8") as f:
            f.write(line)
    except Exception:
        pass


def _sync_hook(fn, *args, **kwargs):
    """旁路记录调用：同步模块缺失或异常时静默忽略，绝不影响搜索/下载主流程。"""
    if yd_sync is None:
        return
    try:
        fn(*args, **kwargs)
    except Exception:
        pass


def tail_text(text, n=500):
    s = str(text or "").strip()
    return s[-n:]


def load_settings():
    try:
        return json.loads(SETTINGS_FILE.read_text(encoding="utf-8"))
    except Exception:
        return {}


def current_save_dir():
    value = load_settings().get("save_dir") or str(DEFAULT_SAVE)
    p = Path(value)
    try:
        p.mkdir(parents=True, exist_ok=True)
    except Exception:
        pass
    return p


def pcs_config_dirs():
    """所有可能的 BaiduPCS-Go 配置目录（core 自带优先，其次 %APPDATA%）。

    2026-12-26 修复：core_config 里的 stoken 会被 core 写成空，不能只看第一个存在的文件。
    """
    return [DATA_DIR / "core_config", Path(os.getenv("APPDATA", "")) / "BaiduPCS-Go"]


def pcs_config_dir():
    for c in pcs_config_dirs():
        if (c / "pcs_config.json").exists():
            return c
    return pcs_config_dirs()[0]


def core_env():
    env = os.environ.copy()
    env["BAIDUPCS_GO_CONFIG_DIR"] = str(pcs_config_dir())
    env["PYTHONIOENCODING"] = "utf-8"
    return env


def _decode(data):
    if data is None:
        return ""
    if isinstance(data, bytes):
        return data.decode("utf-8", "replace")
    return str(data)


def run_core(args, timeout=60):
    """执行 BaiduPCS-Go，返回 stdout+stderr 合并文本；异常消息同样带真实输出尾部。"""
    if not CORE.exists():
        raise FileNotFoundError("BaiduPCS-Go.exe 缺失")
    try:
        proc = subprocess.run(
            [str(CORE)] + args,
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=timeout, creationflags=CREATE_NO_WINDOW,
            env=core_env(), cwd=str(BASE_DIR),
        )
        return (proc.stdout or "") + (proc.stderr or "")
    except subprocess.TimeoutExpired as e:
        out = _decode(e.stdout) + _decode(e.stderr)
        raise RuntimeError("个人网盘命令超时（%ss）：%s" % (timeout, tail_text(out, 500)))


def run_bdp(args, timeout=90):
    """执行 bdp，返回 (退出码, stdout+stderr 合并文本)。"""
    if not NODE.exists() or not BDP.exists():
        return 127, "群文件组件缺失：node.exe 或 bdp.js 不存在"
    env = os.environ.copy()
    env["BDP_CONFIG_DIR"] = str(GROUP_CONFIG)
    env["PYTHONIOENCODING"] = "utf-8"
    try:
        proc = subprocess.run(
            [str(NODE), str(BDP)] + args,
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=timeout, creationflags=CREATE_NO_WINDOW,
            env=env, cwd=str(BASE_DIR),
        )
        return proc.returncode, (proc.stdout or "") + (proc.stderr or "")
    except subprocess.TimeoutExpired as e:
        out = _decode(e.stdout) + _decode(e.stderr)
        return 124, out + "\n命令超时（%ss）" % timeout


def parse_last_json(text):
    """从命令输出里提取最后一个 JSON 对象（bdp --json 正常输出纯 JSON）。"""
    s = str(text or "").strip()
    if not s:
        return None
    try:
        return json.loads(s)
    except Exception:
        pass
    start = s.find("{")
    end = s.rfind("}")
    if start >= 0 and end > start:
        try:
            return json.loads(s[start:end + 1])
        except Exception:
            return None
    return None


def valid_stoken(value):
    v = str(value or "").strip()
    if len(v) < 20:
        return False
    if v.startswith("--") or v.startswith("-"):
        return False
    if any(ch.isspace() for ch in v):
        return False
    return True


def read_credentials():
    """从所有 pcs 配置里挑出凭证最完整的一份（有合法 STOKEN 的优先）。"""
    best = None
    for cfg_dir in pcs_config_dirs():
        try:
            config = json.loads((cfg_dir / "pcs_config.json").read_text(encoding="utf-8"))
        except Exception:
            continue
        users = config.get("baidu_user_list") or []
        active = config.get("baidu_active_uid")
        ordered = [u for u in users if u.get("uid") == active] + [u for u in users if u.get("uid") != active]
        for user in ordered:
            creds = {
                "BDUSS": str(user.get("bduss") or "").strip(),
                "STOKEN": str(user.get("stoken") or "").strip(),
            }
            if len(creds["BDUSS"]) < 30:
                continue
            if valid_stoken(creds["STOKEN"]):
                return creds
            if best is None:
                best = creds
    return best


def repair_core_stoken():
    """core_config 里的 stoken 被清空时，用其它 pcs 配置里的合法 stoken 补回去。"""
    core = DATA_DIR / "core_config" / "pcs_config.json"
    try:
        if not core.exists():
            return False
        cfg = json.loads(core.read_text(encoding="utf-8"))
    except Exception:
        return False
    users = cfg.get("baidu_user_list") or []
    if not any(not valid_stoken(u.get("stoken")) for u in users):
        return False
    donor = None
    for cfg_dir in pcs_config_dirs():
        try:
            if (cfg_dir / "pcs_config.json").resolve() == core.resolve():
                continue
            other = json.loads((cfg_dir / "pcs_config.json").read_text(encoding="utf-8"))
        except Exception:
            continue
        for u in other.get("baidu_user_list") or []:
            if valid_stoken(u.get("stoken")):
                donor = u
                break
        if donor:
            break
    if not donor:
        return False
    changed = False
    for u in users:
        if u.get("uid") == donor.get("uid") and not valid_stoken(u.get("stoken")):
            u["stoken"] = donor.get("stoken")
            changed = True
    if not changed:
        return False
    try:
        (core.parent / "pcs_config.json.bak").write_text(core.read_text(encoding="utf-8"), encoding="utf-8")
    except Exception:
        pass
    try:
        core.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")
        log("已把 STOKEN 补回 core_config（来源：另一个 pcs 配置）")
        return True
    except Exception as e:
        log("补写 core_config 失败：" + str(e))
        return False


def group_config_status():
    """本地自检 bdp 配置：stoken 必须存在、长度 >= 20、不能以 -- 开头。"""
    cfg_file = GROUP_CONFIG / "config.json"
    try:
        cfg = json.loads(cfg_file.read_text(encoding="utf-8"))
    except Exception:
        return False, "bdp 配置缺失或无法读取：%s" % cfg_file
    bduss = str(cfg.get("bduss") or "").strip()
    stoken = str(cfg.get("stoken") or "").strip()
    if len(bduss) < 30:
        return False, "bdp 配置里的 bduss 缺失或过短"
    if not valid_stoken(stoken):
        prefix = stoken[:12]
        return False, "bdp 配置里的 stoken 异常（长度 %d，前缀 %r）" % (len(stoken), prefix)
    return True, ""


def sync_group_login(force=False):
    """把 BaiduPCS-Go 的 BDUSS/STOKEN 同步给 bdp。空值/异常值一律拒绝，避免 --json 被当成取值。"""
    creds = read_credentials() or {}
    bduss = str(creds.get("BDUSS") or "").strip()
    stoken = str(creds.get("STOKEN") or "").strip()
    if len(bduss) < 30:
        log("群文件登录跳过：BDUSS 缺失或异常")
        return False
    if not valid_stoken(stoken):
        # 本地找不到合法 stoken 时，只要 bdp 自己那份配置是好的就继续用，别把群搜索整块打死
        ok_now, _why_now = group_config_status()
        if ok_now:
            log("群文件登录跳过：pcs 凭证里没有可用 STOKEN，沿用 bdp 现有有效配置")
            return True
        log("群文件登录跳过：STOKEN 缺失/长度不足 20/以 -- 开头（长度 %d），拒绝写入 bdp 配置" % len(stoken))
        return False
    cfg_file = GROUP_CONFIG / "config.json"
    ok, _ = group_config_status()
    if ok and not force:
        try:
            cfg = json.loads(cfg_file.read_text(encoding="utf-8"))
            if str(cfg.get("bduss") or "").strip() == bduss and str(cfg.get("stoken") or "").strip() == stoken:
                return True
        except Exception:
            pass
    try:
        # 使用等号写法：值不会被当成旗标解析（前提：bdp CLI 支持 --bduss=/--stoken=，已随运行时补丁支持）
        code, out = run_bdp(["login", "--bduss=" + bduss, "--stoken=" + stoken, "--json"], 60)
        if code != 0:
            log("群文件登录失败：" + tail_text(out, 500))
        return code == 0
    except Exception as e:
        log("群文件登录异常：" + str(e))
        return False


def group_health():
    """健康检查用的群文件状态：配置坏了就尝试自动用 pcs 凭证修复一次。"""
    ok, why = group_config_status()
    if ok:
        return True, ""
    if sync_group_login(force=True):
        return group_config_status()
    ok2, why2 = group_config_status()
    return ok2, (why2 or why)


def group_list(force=False):
    """短时复用群列表，避免每次本地索引搜索都等待一次网络请求；失败时可回退旧缓存。"""
    with GROUP_LIST_LOCK:
        now = time.time()
        cached = list(GROUP_LIST_CACHE["items"])
        if not force and cached and now - GROUP_LIST_CACHE["at"] < GROUP_LIST_TTL:
            return cached
        try:
            if not sync_group_login(force=False):
                sync_group_login(force=True)
            code, out = run_bdp(["groups", "--json"], 45)
            if code != 0:
                # 可能是会话过期，强制重登一次再试。
                if sync_group_login(force=True):
                    code, out = run_bdp(["groups", "--json"], 45)
            if code != 0:
                raise RuntimeError("无法读取群列表：" + tail_text(out, 500))
            data = parse_last_json(out)
            if data is None:
                raise RuntimeError("群列表返回无法解析：" + tail_text(out, 500))
            groups = data if isinstance(data, list) else data.get("groups", [])
            GROUP_LIST_CACHE["at"] = time.time()
            GROUP_LIST_CACHE["items"] = list(groups)
            return groups
        except Exception:
            if cached:
                log("群列表刷新失败，本次沿用最近一次成功缓存")
                return cached
            raise


def check_login():
    try:
        out = run_core(["who"], 20)
        ok = (
            "uid: 0" not in out and "未登录" not in out and "错误" not in out
            and "user not exists" not in out and "31045" not in out
            and "error" not in out.lower() and bool(out.strip())
        )
        m = re.search(r"uid:\s*(\d+)", out)
        return ok, (m.group(1) if m else ""), out.strip()[:300]
    except Exception as e:
        return False, "", str(e)


def parse_personal_results(out):
    found = []
    for raw in out.splitlines():
        line = raw.strip()
        if "/" not in line or line.startswith("BaiduPCS"):
            continue
        match = re.search(r"(/[^\r\n]+?\.[A-Za-z0-9]{1,8})\s*$", line)
        if not match:
            continue
        path = match.group(1).strip()
        name = path.rsplit("/", 1)[-1]
        prefix = line[: match.start()].strip()
        size = ""
        size_match = re.search(r"(\d+(?:\.\d+)?\s*(?:B|KB|MB|GB|TB))", prefix, re.I)
        if size_match:
            size = size_match.group(1)
        found.append({
            "source": "personal", "path": path, "name": name, "size": size,
            "folder": path.rsplit("/", 1)[0] or "/",
        })
    return found


def parse_group_results(out, group):
    payload = parse_last_json(out)
    if payload is None:
        raise ValueError("群搜索返回无法解析：" + tail_text(out, 300))
    items = payload.get("results", []) if isinstance(payload, dict) else payload
    found = []
    for entry in items or []:
        if entry.get("isDir"):
            continue
        path = entry.get("path") or entry.get("name") or ""
        name = entry.get("name") or path.rsplit("/", 1)[-1]
        folder = "群文件 · " + group.get("name", "未命名群")
        parent = path.rsplit("/", 1)[0] if "/" in path else ""
        if parent and parent != name:
            folder += " · " + parent
        found.append({
            "source": "group", "path": path, "name": name,
            "size": entry.get("size", 0), "folder": folder,
            "gid": str(group["gid"]),
            "fs_id": str(entry.get("fsId") or entry.get("fs_id") or ""),
            "from_uk": str(entry.get("fromUk") or entry.get("from_uk") or ""),
            "msg_id": str(entry.get("msgId") or entry.get("msg_id") or ""),
        })
    return found


def rank(items):
    def key(it):
        name = str(it.get("name", ""))
        ext = os.path.splitext(name)[1].lower()
        if ext in EXT_PRIORITY:
            pri = EXT_PRIORITY[ext]
        elif ext in AUDIO_EXT:
            pri = 4
        else:
            pri = 5
        return (pri, len(name), name.lower())
    return sorted(items, key=key)


def catalog_items(rows, group):
    """把本地群文件索引的记录转成与 gsearch 结果一致的结构（下载要用 fs_id/from_uk/msg_id）。"""
    out = []
    gname = group.get("name", "未命名群")
    for r in rows or []:
        path = r.get("path") or ""
        name = r.get("name") or (path.rsplit("/", 1)[-1] if path else "")
        parent = path.rsplit("/", 1)[0] if "/" in path else ""
        folder = "群文件 · " + gname
        if parent and parent != name:
            folder += " · " + parent
        out.append({
            "source": "group", "path": path, "name": name,
            "size": r.get("size") or 0, "folder": folder,
            "gid": str(r.get("gid") or group.get("gid") or ""),
            "fs_id": str(r.get("fs_id") or ""), "from_uk": str(r.get("from_uk") or ""),
            "msg_id": str(r.get("msg_id") or ""),
        })
    return out


def catalog_coverage(gid=None):
    if yd_catalog is None:
        return None
    try:
        return yd_catalog.stats(str(gid) if gid else None)
    except Exception as e:
        log("读取索引状态失败：%s" % e)
        return None


def _search_once(words, source, errors, group_id=""):
    items = []
    want_gid = str(group_id or "").strip()
    if source in ("all", "personal") and not want_gid:
        try:
            out = run_core(["search", "-r", "-path=/", words], 60)
            items.extend(parse_personal_results(out))
        except Exception as e:
            errors.append("个人网盘搜索失败：" + str(e))
    if source in ("all", "group"):
        try:
            if not sync_group_login(force=False):
                raise RuntimeError("群文件凭证无效（bdp 配置里的 stoken 缺失/异常），请先修复百度登录凭证")
            groups = group_list()
            if want_gid:
                picked = [g for g in groups if str(g.get("gid")) == want_gid]
                if not picked:
                    raise RuntimeError("找不到群 gid=%s" % want_gid)
                groups = picked
            else:
                music_groups = [g for g in groups if re.search(r"音乐|歌曲|无损|音频|MP3|歌", g.get("name", ""), re.I)]
                if music_groups:
                    groups = music_groups
            for group in groups:
                gid = str(group["gid"])
                # ① 先查本地索引（毫秒级、结果完整）；仅真实群搜索时按需启动后台索引。
                rows = []
                if yd_catalog is not None:
                    try:
                        yd_catalog.ensure_shares(gid)
                        yd_catalog.start_background()
                        rows = yd_catalog.search(words, gid, limit=0)
                    except Exception as e:
                        log("本地索引搜索失败：%s" % e)
                if rows:
                    items.extend(catalog_items(rows, group))
                    continue
                # ② 索引没命中：索引已抓全 => 说明确实没有，直接跳过；还没抓全 => 现场遍历兜底
                cov = catalog_coverage(gid)
                if cov and cov.get("dirs", 0) > 0 and cov.get("pendingDirs", 0) == 0:
                    continue
                if cov and cov.get("pendingDirs", 0) > 0:
                    errors.append("群文件本地索引建立中（已扫描目录 %s/%s），结果可能不全" % (cov.get("dirsScanned"), cov.get("dirs")))
                partial_file = DATA_DIR / ("api_group_search_%s.json" % gid)
                try:
                    partial_file.unlink(missing_ok=True)
                except Exception:
                    pass
                args = [
                    "gsearch", gid, words,
                    "--all", "--all-results", "--depth", "5", "--limit", "80",
                    "--max-requests", "800", "--timeout", "38", "--concurrency", "6",
                    "--json-file", str(partial_file), "--json",
                ]
                code, group_out = run_bdp(args, 70)
                if partial_file.exists():
                    try:
                        group_out = partial_file.read_text(encoding="utf-8")
                    except Exception:
                        pass
                try:
                    items.extend(parse_group_results(group_out, group))
                except Exception:
                    if code != 0:
                        errors.append("%s：%s" % (group.get("name", "群文件"), tail_text(group_out, 300)))
        except Exception as e:
            errors.append("群文件搜索失败：" + str(e))
    return items


def do_search(word, source="all", limit=20, audio_only=False, fmt="", split=False, group_id=""):
    words = (word or "").strip()
    if not words:
        return {"ok": False, "errorCode": "BAD_REQUEST", "error": "缺少参数 q（搜索关键词）"}
    source = (source or "all").strip().lower()
    if source not in ("all", "personal", "group"):
        return {"ok": False, "errorCode": "BAD_REQUEST", "error": "source 只能是 all / personal / group"}
    fmt = str(fmt or "").strip().lower().lstrip(".")
    if fmt and not re.fullmatch(r"[a-z0-9]{1,8}", fmt):
        return {"ok": False, "errorCode": "BAD_REQUEST", "error": "format 参数不合法，例如 format=mp3"}

    queries = [words]
    if split:
        parts = [w for w in re.split(r"\s+", words) if w]
        if len(parts) > 1:
            queries = parts

    items = []
    errors = []
    with SEARCH_LOCK:
        for q in queries:
            items.extend(_search_once(q, source, errors, group_id))

    if audio_only:
        items = [i for i in items if str(i.get("name", "")).lower().endswith(AUDIO_EXT)]
    if fmt:
        items = [i for i in items if str(i.get("name", "")).lower().endswith("." + fmt)]

    seen = set()
    uniq = []
    for it in items:
        key = (it.get("source"), it.get("path"), it.get("name"))
        if key in seen:
            continue
        seen.add(key)
        uniq.append(it)
    uniq = rank(uniq)
    total = len(uniq)
    if limit and limit > 0:
        uniq = uniq[:limit]
    resp = {"ok": True, "query": words, "total": total, "count": len(uniq), "items": uniq, "errors": errors}
    if split:
        resp["queries"] = queries
    if fmt:
        resp["format"] = fmt
    return resp


# ===== 合并搜索：网盘优先，未命中时可调用使用者注册的外部模块 =====

def _external_cfg():
    settings = load_settings()
    try:
        limit = int(settings.get("externalFallbackLimit") or 20)
    except Exception:
        limit = 20
    return {
        "enabled": bool(settings.get("externalFallbackEnabled", True)),
        "limit": max(1, min(50, limit)),
        "platform": str(settings.get("externalPreferredPlatform") or "").strip().lower(),
    }


def _sources_health():
    """/health 里的音源汇总（v1.3.1 增量字段，不影响旧字段）。"""
    if yd_sources is None:
        return {"available": False, "error": "yd_sources 导入失败：" + _SOURCES_IMPORT_ERROR,
                "total": 0, "enabled": 0, "items": []}
    try:
        items = yd_sources.list_sources()
        return {
            "available": True, "error": "",
            "total": len(items),
            "enabled": len([i for i in items if i.get("enabled")]),
            "items": [{"id": i["id"], "name": i["name"], "enabled": i["enabled"], "status": i["status"]}
                      for i in items],
        }
    except Exception as e:
        return {"available": False, "error": str(e), "total": 0, "enabled": 0, "items": []}


def _dedup_key(name, artist=""):
    stem = os.path.splitext(str(name or ""))[0]
    key = re.sub(r"[\s\.\(\)（）\[\]【】!！?？'’“”\"·]+", "", (stem + " " + str(artist or "")).lower())
    return key


# 匹配判定用的品质/场景停用词（不计入命中条件）
_QUALITY_STOP = {
    "mp3", "flac", "wav", "m4a", "aac", "ogg", "ape", "wma", "opus",
    "无损", "高清", "母带", "dts", "hifi", "hires", "hi-res", "伴奏", "原唱",
    "现场", "演唱会", "单曲", "专辑", "音质", "高品", "标准",
}


def _norm_text(text):
    """归一化文本：小写、去扩展名与标点空格，便于子串包含匹配。"""
    t = os.path.splitext(str(text or ""))[0]
    t = t.lower()
    t = re.sub(r"[\s\.\(\)（）\[\]【】!！?？'’“”\"·、,，/\-—_|~]+", "", t)
    return t


def _query_tokens(word):
    """把查询词拆成有效 token（中文整段保留，不拆单字），过滤品质/场景停用词。"""
    parts = re.split(r"[\s·/\-—|,，、&]+", str(word or ""))
    tokens = []
    for p in parts:
        t = _norm_text(p)
        if not t or len(t) < 2:
            continue
        if t in _QUALITY_STOP:
            continue
        tokens.append(t)
    return tokens


def _netdisk_item_text(it):
    """网盘条目参与匹配的文本：文件名 + 所在目录（歌手常写在文件名或目录里）。"""
    return _norm_text(str(it.get("name", "")) + " " + str(it.get("folder", "")))


def _netdisk_matches(it, tokens):
    """单条网盘结果是否命中：每个有效 token 都出现在条目文本里（AND 包含）。"""
    if not tokens:
        return True
    text = _netdisk_item_text(it)
    return all(t in text for t in tokens)


def _has_matching_netdisk(nd_items, word):
    """网盘结果里是否存在匹配目标歌曲的条目；一条都没对上返回 False（才兜底）。"""
    tokens = _query_tokens(word)
    if not tokens:
        return True  # 查询词无效，不触发兜底
    return any(_netdisk_matches(it, tokens) for it in nd_items)


def _tag_netdisk(it):
    it = dict(it)
    it["origin"] = "netdisk"
    it["downloadRoute"] = "netdisk"
    it["platform"] = ""
    return it


def _external_track_to_item(t, platform, mode, src, mod=None):
    """把外部模块曲目归一化为统一条目；src 是使用者注册的模块 id。"""
    item = {
        "origin": src,
        "downloadRoute": src,
        "source": src,
        "platform": t.get("platform") or platform,
        "songid": t.get("id") or "",
        "name": t.get("name") or "",
        "artist": t.get("artist") or "",
        "album": t.get("album") or "",
    }
    if mode == "manual":
        item["albumId"] = t.get("albumId") or ""
        item["pic"] = t.get("pic") or ""
        item["duration"] = t.get("duration") or 0
        item["minfo"] = t.get("minfo") or []
        item["hasSQ"] = bool(t.get("hasSQ"))
        item["hasHQ"] = bool(t.get("hasHQ"))
    else:
        fmt, bitrate = _source_pick_mp3(t, mod)
        item["format"] = fmt
        item["bitrate"] = bitrate
    return item


def _source_pick_mp3(t, mod):
    """dsh 口径选 MP3：320 优先，无 320 取最高码率 MP3；模块自带 pick_quality 则优先用它。"""
    if mod is not None and callable(getattr(mod, "pick_quality", None)):
        return mod.pick_quality(t, "320")
    minfo = (t or {}).get("minfo") or []
    mp3s = [m for m in minfo if m.get("format") == "mp3"]
    if mp3s:
        for m in mp3s:
            if str(m.get("bitrate")) == "320":
                return m["format"], m["bitrate"]

        def _br(m):
            b = str(m.get("bitrate") or "")
            return int(b) if b.isdigit() else 0

        best = max(mp3s, key=_br)
        return best["format"], best["bitrate"]
    return "mp3", "128"


def search_consolidated(word, mode="manual", source="all", limit=20, group_id="", split=False, scope="mixed"):
    """统一搜索网盘与使用者注册的外部模块。

    mixed：网盘优先，未命中时按注册顺序调用外部模块；
    netdisk：仅网盘；external：仅外部模块。dsh 只保留 MP3，manual 保留全音质。
    """
    cfg = _external_cfg()
    dsh = (mode == "dsh")
    scope = str(scope or "mixed").strip().lower()
    if scope not in ("netdisk", "external", "mixed"):
        scope = "mixed"

    nd_items = []
    errors = []
    netdisk_hit = False
    if scope in ("mixed", "netdisk"):
        nd = do_search(word, source=source, limit=limit, audio_only=True,
                       fmt=(".mp3" if dsh else ""), split=split, group_id=group_id)
        if not nd.get("ok"):
            return nd
        errors = list(nd.get("errors") or [])
        nd_items = [_tag_netdisk(it) for it in nd["items"]]
        netdisk_hit = _has_matching_netdisk(nd_items, word)

    need_ext = (scope == "external") or (scope == "mixed" and not netdisk_hit)
    external_items = []
    fb = {"triggered": False, "reason": "", "platform": cfg["platform"], "errors": []}
    if need_ext and cfg["enabled"] and yd_sources is not None:
        fb["tried"] = []
        fb["used"] = []
        for entry in yd_sources.snapshot():
            sid = entry["id"]
            fb["tried"].append(sid)
            opts = entry.get("options") or {}
            platform = str(opts.get("platform") or cfg["platform"]).strip().lower()
            size = int(opts.get("limit") or cfg["limit"])
            try:
                res = entry["module"].search(word, platform=platform, page=1, size=size)
                tracks = res.get("list") or []
                if dsh:
                    tracks = [t for t in tracks if any(m.get("format") == "mp3" for m in (t.get("minfo") or []))]
                fb["triggered"] = True
                fb["reason"] = "netdisk_no_match" if scope == "mixed" else "external_only"
                if not tracks:
                    continue
                got_platform = res.get("platform") or platform
                fb["platform"] = got_platform
                items = [_external_track_to_item(t, got_platform, mode, sid, entry["module"]) for t in tracks]
                fb["used"].append(sid)
                external_items.extend(items)
                if scope == "mixed":
                    break
                if limit and limit > 0 and len(external_items) >= limit:
                    break
            except Exception as e:
                fb["errors"].append(str(e))
                errors.append("外部音源调用失败（%s）：%s" % (entry.get("name") or sid, e))
                log("%s 外部音源搜索失败：%s" % (sid, e))

    seen = set()
    out = []
    for it in nd_items + external_items:
        k = _dedup_key(it.get("name"), it.get("artist"))
        if k and k in seen:
            continue
        if k:
            seen.add(k)
        out.append(it)
    out = rank(out)
    total = len(out)
    if limit and limit > 0:
        out = out[:limit]
    src_counts = {}
    for it in external_items:
        src = str(it.get("source") or "external")
        src_counts[src] = src_counts.get(src, 0) + 1
    return {
        "ok": True, "query": word, "mode": mode, "scope": scope,
        "total": total, "count": len(out),
        "stats": {"netdiskTotal": len(nd_items), "externalTotal": len(external_items),
                  "netdiskHit": netdisk_hit, "sources": src_counts},
        "fallback": fb, "items": out, "errors": errors,
    }


def list_library():
    files, unsupported = [], []
    if LIBRARY_DIR.exists():
        for p in LIBRARY_DIR.rglob("*"):
            try:
                if not p.is_file():
                    continue
                suffix = p.suffix.lower()
                if suffix not in AUDIO_EXT and suffix not in UNSUPPORTED_AUDIO_EXT:
                    continue
                st = p.stat()
                item = {"name": p.name, "path": str(p), "size": st.st_size, "mtime": int(st.st_mtime)}
                if suffix in AUDIO_EXT:
                    files.append(item)
                else:
                    item["reason"] = "暂不支持 %s 格式，未计入可播放曲库" % suffix
                    unsupported.append(item)
            except Exception:
                pass
    return {"ok": True, "directory": str(LIBRARY_DIR), "count": len(files), "items": files,
            "unsupportedCount": len(unsupported), "unsupportedItems": unsupported}


def _recent_item(path, added_at=0):
    """最近入库是独立历史；条目只保存播放所需快照，不作为曲库记录。"""
    p = Path(path).resolve()
    st = p.stat()
    if not p.is_file() or st.st_size <= 0 or p.suffix.lower() not in AUDIO_EXT:
        raise ValueError("不是可播放的曲库音频")
    root = LIBRARY_DIR.resolve()
    if p != root and root not in p.parents:
        raise ValueError("最近入库仅接受当前曲库目录内的音频")
    identity = hashlib.sha1(str(p).encode("utf-8")).hexdigest()[:16]
    return {"id": identity, "name": p.name, "path": str(p), "size": st.st_size,
            "mtime": int(st.st_mtime), "addedAt": int(added_at or time.time())}


def _read_recent_unlocked():
    try:
        data = json.loads(RECENT_FILE.read_text(encoding="utf-8"))
        return [dict(x) for x in (data.get("items") or []) if isinstance(x, dict)]
    except Exception:
        return []


def _write_recent_unlocked(items):
    RECENT_FILE.parent.mkdir(parents=True, exist_ok=True)
    temp = RECENT_FILE.with_suffix(".tmp")
    temp.write_text(json.dumps({"version": 1, "items": items[:RECENT_LIMIT]}, ensure_ascii=False, indent=2),
                    encoding="utf-8")
    os.replace(temp, RECENT_FILE)


def list_recent():
    with RECENT_LOCK:
        initialized = RECENT_FILE.exists()
        items = _read_recent_unlocked()
        # 首次升级从现有曲库建立 6 条历史；之后新增/删除只操作这份独立记录。
        if not initialized:
            files = sorted(list_library().get("items") or [],
                           key=lambda x: int(x.get("mtime") or 0), reverse=True)[:RECENT_LIMIT]
            items = []
            for item in files:
                try:
                    items.append(_recent_item(item.get("path"), item.get("mtime") or 0))
                except Exception:
                    pass
        # 曲库彻底删除或用户从外部移除文件后，历史不保留失效播放入口。
        alive = []
        for item in items:
            try:
                alive.append(_recent_item(item.get("path"), item.get("addedAt") or item.get("mtime") or 0))
            except Exception:
                pass
        alive.sort(key=lambda x: (int(x.get("addedAt") or 0), int(x.get("mtime") or 0)), reverse=True)
        alive = alive[:RECENT_LIMIT]
        if alive != items or not initialized:
            _write_recent_unlocked(alive)
        return {"ok": True, "items": alive, "count": len(alive), "limit": RECENT_LIMIT}


def record_recent(path):
    """下载入库成功时置顶；同一文件重复入库只更新一次，始终淘汰第 7 条。"""
    item = _recent_item(path)
    with RECENT_LOCK:
        items = [x for x in _read_recent_unlocked() if str(x.get("id") or "") != item["id"]]
        items.insert(0, item)
        _write_recent_unlocked(items)
    return item


def _record_recent_safely(path):
    try:
        record_recent(path)
    except Exception as exc:
        log("最近入库记录失败：" + str(exc))


def delete_recent(identity):
    with RECENT_LOCK:
        items = _read_recent_unlocked()
        kept = [x for x in items if str(x.get("id") or "") != str(identity or "")]
        if len(kept) == len(items):
            return {"ok": False, "errorCode": "RECENT_NOT_FOUND", "error": "最近入库记录不存在"}
        _write_recent_unlocked(kept)
        return {"ok": True, "deleted": len(items) - len(kept), "count": len(kept), "limit": RECENT_LIMIT}


def safe_filename(name):
    n = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", str(name or "")).rstrip(" .")
    return n or ("file_" + uuid.uuid4().hex[:8])


GDL_HELPER = r"""
const path = require("path");
const lib = process.argv[2];
const group = require(path.join(lib, "group.js"));
const p = JSON.parse(process.argv[3]);
group.getShareDlink(p.gid, p.fsId, { fromUk: p.fromUk || undefined, msgId: p.msgId || undefined })
  .then(info => console.log(JSON.stringify({ dlink: info.dlink, name: info.name, size: info.size, md5: info.md5 })))
  .catch(e => { console.error(e && e.message ? e.message : String(e)); process.exit(1); });
"""


def _group_dlink_fallback(payload, save_dir, name):
    """群文件直下兜底：不走 bdp 的 curl，自己取 dlink 并用 pan.baidu.com UA 下载。
    返回 (ok, detail, target_path_or_none)。
    """
    helper = DATA_DIR / "yd_gdl_helper.js"
    try:
        helper.write_text(GDL_HELPER, encoding="utf-8")
    except Exception as e:
        return False, "写入兜底脚本失败：" + str(e), None
    if not NODE.exists() or not (BDP_LIB / "group.js").exists():
        return False, "兜底下载组件缺失（node 或 group.js）", None
    env = os.environ.copy()
    env["BDP_CONFIG_DIR"] = str(GROUP_CONFIG)
    req = {
        "gid": str(payload.get("gid")),
        "fsId": str(payload.get("fs_id")),
        "fromUk": str(payload.get("from_uk") or ""),
        "msgId": str(payload.get("msg_id") or ""),
    }
    try:
        proc = subprocess.run(
            [str(NODE), str(helper), str(BDP_LIB), json.dumps(req, ensure_ascii=False)],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=60, creationflags=CREATE_NO_WINDOW, env=env, cwd=str(BASE_DIR),
        )
    except Exception as e:
        return False, "兜底获取直链异常：" + str(e), None
    if proc.returncode != 0:
        return False, "兜底获取直链失败：" + tail_text((proc.stdout or "") + (proc.stderr or ""), 500), None
    info = parse_last_json((proc.stdout or "") + (proc.stderr or ""))
    if not info or not info.get("dlink"):
        return False, "兜底未拿到 dlink：" + tail_text((proc.stdout or "") + (proc.stderr or ""), 500), None
    fname = safe_filename(info.get("name") or name)
    target = save_dir / fname
    part = save_dir / (fname + ".part")
    expect = int(info.get("size") or 0)
    args = [
        CURL, "-sS", "-L", "--fail",
        "--connect-timeout", "30", "--max-time", "3600",
        "-H", "User-Agent: pan.baidu.com",
        "-H", "Referer: https://pan.baidu.com/",
        "-o", str(part), str(info["dlink"]),
    ]
    try:
        if part.exists():
            part.unlink()
        proc = subprocess.run(
            args, capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=3650, creationflags=CREATE_NO_WINDOW, cwd=str(BASE_DIR),
        )
        detail = tail_text((proc.stdout or "") + (proc.stderr or ""), 500)
        if proc.returncode != 0 or not part.exists():
            try:
                part.unlink(missing_ok=True)
            except Exception:
                pass
            return False, "兜底 curl 下载失败（退出码 %s）：%s" % (proc.returncode, detail or "无输出"), None
        size = part.stat().st_size
        if size <= 0:
            part.unlink(missing_ok=True)
            return False, "兜底下载得到 0 字节文件", None
        if expect > 0 and size != expect:
            part.unlink(missing_ok=True)
            return False, "兜底下载大小不匹配：实际 %d 字节，预期 %d 字节" % (size, expect), None
        if target.exists():
            target.unlink()
        os.replace(str(part), str(target))
        return True, "直链兜底下载成功（%d 字节）" % size, target
    except Exception as e:
        try:
            part.unlink(missing_ok=True)
        except Exception:
            pass
        return False, "兜底下载异常：" + str(e), None


def start_download(payload):
    name = payload.get("name") or (str(payload.get("path", "")).rsplit("/", 1)[-1])
    if not name:
        return {"ok": False, "errorCode": "BAD_REQUEST", "error": "缺少要下载的文件信息", "errorDetail": "payload 里既没有 name 也没有 path"}
    source = payload.get("source") or ("group" if payload.get("gid") else "personal")
    if source == "group" and (not payload.get("gid") or not payload.get("fs_id")):
        return {"ok": False, "errorCode": "BAD_REQUEST", "error": "群文件下载缺少 gid 或 fs_id", "errorDetail": "群文件条目需包含 gid、fs_id（可选 from_uk、msg_id）"}
    if source != "group" and not payload.get("path"):
        return {"ok": False, "errorCode": "BAD_REQUEST", "error": "个人网盘文件缺少 path", "errorDetail": "个人网盘条目需包含 path"}
    save_dir = Path(payload.get("saveDir") or str(current_save_dir()))
    try:
        save_dir.mkdir(parents=True, exist_ok=True)
    except Exception:
        pass
    to_library = bool(payload.get("toLibrary"))
    job_id = uuid.uuid4().hex[:12]
    with JOBS_LOCK:
        JOBS[job_id] = {
            "id": job_id, "name": name, "status": "running", "file": "",
            "libraryFile": "", "error": "", "errorCode": "", "errorDetail": "",
            "startedAt": time.time(), "finishedAt": 0,
        }
        # 顺手清理过期任务，避免 JOBS 无限增长
        cutoff = time.time() - JOB_TTL
        for k in [k for k, v in JOBS.items() if v.get("finishedAt") and v["finishedAt"] < cutoff]:
            JOBS.pop(k, None)
    _sync_hook(yd_sync.hook_task_start, job_id, name, "", source, "")

    def worker():
        job = JOBS[job_id]
        detail = ""
        try:
            target = None
            ok = False
            if source == "group":
                args = ["gdownload", str(payload["gid"]), str(payload["fs_id"]), "-o", str(save_dir)]
                if payload.get("from_uk"):
                    args += ["--from-uk", str(payload["from_uk"])]
                if payload.get("msg_id"):
                    args += ["--msg-id", str(payload["msg_id"])]
                args.append("--json")
                code, out = run_bdp(args, 3600)
                detail = tail_text(out, 500)
                data = parse_last_json(out)
                real_name = ""
                if isinstance(data, dict):
                    real_name = str(data.get("name") or "")
                candidates = [save_dir / n for n in (real_name, name, safe_filename(name)) if n]
                target = next((p for p in candidates if p.exists() and p.is_file() and p.stat().st_size > 0), None)
                ok = code == 0 and target is not None and bool(data.get("ok", True))
                if not ok:
                    # 回退：不依赖 bdp 的下载器，改用 dlink + 正确 UA 直接下载（bdp 内置 curl 使用浏览器 UA，大文件会被防盗链 31326 拒绝）
                    fok, fdetail, ftarget = _group_dlink_fallback(payload, save_dir, name)
                    detail = (detail + "\n[兜底] " + fdetail).strip()[-500:]
                    if fok and ftarget is not None:
                        ok = True
                        target = ftarget
                if not ok:
                    job["errorCode"] = "GROUP_DOWNLOAD_FAILED"
                    job["error"] = detail or "群文件下载失败"
                    job["errorDetail"] = detail or "群文件下载失败（无命令输出）"
            else:
                path = payload.get("path")
                out = run_core(["download", "--saveto", str(save_dir), "--retry", "2", path], 3600)
                detail = tail_text(out, 500)
                target = save_dir / name
                ok = ("下载完成" in out or "成功" in out or "已存在" in out or "skip" in out.lower()) and target.exists()
                if not ok:
                    job["errorCode"] = "PERSONAL_DOWNLOAD_FAILED"
                    job["error"] = detail or "个人网盘下载失败"
                    job["errorDetail"] = detail or "个人网盘下载失败（无命令输出）"

            if ok and target is not None and target.suffix.lower() not in AUDIO_EXT:
                ok = False
                job["errorCode"] = "UNSUPPORTED_AUDIO_FORMAT"
                job["error"] = "暂不支持 %s 音频格式，未标记为可用下载" % target.suffix.lower()
                job["errorDetail"] = "文件已保留在下载目录；请转换为支持的音频格式后再导入曲库"
            if ok and target is not None:
                job["file"] = str(target)
                job["status"] = "done"
                if to_library:
                    try:
                        LIBRARY_DIR.mkdir(parents=True, exist_ok=True)
                        dest = LIBRARY_DIR / target.name
                        if not dest.exists() or dest.stat().st_size != target.stat().st_size:
                            shutil.copy2(target, dest)
                        job["libraryFile"] = str(dest)
                    except Exception as e:
                        job["errorCode"] = "LIBRARY_COPY_FAILED"
                        job["error"] = "已下载但复制到曲库失败：" + str(e)
                        job["errorDetail"] = str(e)
            elif job["status"] == "running":
                job["status"] = "failed"
                if not job["errorCode"]:
                    job["errorCode"] = "DOWNLOAD_FAILED"
                if not job["errorDetail"]:
                    job["errorDetail"] = job["error"] or "下载未成功"
                if not job["error"]:
                    job["error"] = job["errorDetail"]
        except Exception as e:
            job["status"] = "failed"
            job["errorCode"] = job.get("errorCode") or "DOWNLOAD_FAILED"
            job["error"] = str(e)
            job["errorDetail"] = (detail + "\n" + str(e)).strip()[-500:]
        finally:
            job["finishedAt"] = time.time()
            log("download %s -> %s (%s)" % (name, job["status"], job["error"] or job["file"]))
            st = job.get("status")
            if st == "done":
                _sync_hook(yd_sync.hook_task_end, job_id, "succeeded", "")
                if job.get("libraryFile"):
                    _record_recent_safely(job["libraryFile"])
                    _sync_hook(yd_sync.hook_library_mark, name, "", source, "")
            elif st == "failed":
                _sync_hook(yd_sync.hook_task_end, job_id, "failed", job.get("errorCode") or "")

    threading.Thread(target=worker, daemon=True).start()
    return {"ok": True, "jobId": job_id, "status": "running"}


def _download_remote_file(url, part, timeout=1800):
    """把外部模块返回的直链流式下载到 .part 文件，返回字节数。"""
    req = urllib.request.Request(url, headers={
        "User-Agent": "CloudDisc-Android/2.6.2", "Accept": "*/*",
    })
    total = 0
    with urllib.request.urlopen(req, timeout=60) as resp, open(part, "wb") as f:
        while True:
            chunk = resp.read(256 * 1024)
            if not chunk:
                break
            f.write(chunk)
            total += len(chunk)
    return total


def start_external_download_job(payload, mod, src_id, src_name):
    """外部模块直链下载：取链、流式落盘，并可复制到曲库。"""
    if mod is None:
        return {"ok": False, "errorCode": "SOURCE_LOAD_FAILED", "error": "音源不可用：%s" % src_name,
                "errorDetail": "音源 %s 未启用或模块加载失败" % src_name}
    songid = str(payload.get("songid") or payload.get("id") or "").strip()
    if not songid:
        return {"ok": False, "errorCode": "BAD_REQUEST", "error": "缺少 songid",
                "errorDetail": "外部音源下载需要 songid（即搜索结果里的 id）"}
    name = str(payload.get("name") or "").strip()
    artist = str(payload.get("artist") or "").strip()
    platform = str(payload.get("platform") or "").strip().lower()
    fmt = str(payload.get("format") or "").strip().lower()
    bitrate = str(payload.get("bitrate") or "").strip()
    if not fmt:
        fmt, bitrate = ("flac", "2000")  # 默认最高音质，后端无无损时会自动降档
    save_dir = Path(payload.get("saveDir") or str(current_save_dir()))
    try:
        save_dir.mkdir(parents=True, exist_ok=True)
    except Exception:
        pass
    to_library = bool(payload.get("toLibrary"))
    job_name = ("%s - %s" % (artist, name)).strip(" -") or name or songid
    job_id = uuid.uuid4().hex[:12]
    with JOBS_LOCK:
        JOBS[job_id] = {
            "id": job_id, "name": job_name, "status": "running", "file": "",
            "libraryFile": "", "error": "", "errorCode": "", "errorDetail": "",
            "startedAt": time.time(), "finishedAt": 0,
        }
        cutoff = time.time() - JOB_TTL
        for k in [k for k, v in JOBS.items() if v.get("finishedAt") and v["finishedAt"] < cutoff]:
            JOBS.pop(k, None)
    _sync_hook(yd_sync.hook_task_start, job_id, name, artist, src_id, fmt)

    def worker():
        job = JOBS[job_id]
        detail = ""
        try:
            ok = False
            target = None
            last_err = ""
            for attempt in range(3):
                part = None
                try:
                    info = mod.get_url(songid, fmt, bitrate, name=name, artist=artist, platform=platform)
                    ext = (info.get("format") or "mp3").lower()
                    base = job_name
                    fname = safe_filename(base) + "." + ext
                    target = save_dir / fname
                    part = save_dir / (fname + ".part")
                    if part.exists():
                        part.unlink()
                    size = _download_remote_file(info["url"], part)
                    if size <= 0:
                        raise RuntimeError("下载得到 0 字节文件")
                    if target.exists():
                        target.unlink()
                    os.replace(str(part), str(target))
                    ok = True
                    detail = "「%s」下载成功（%d 字节，%s %sk）" % (src_name, size, ext, info.get("bitrate") or "")
                    break
                except Exception as e:
                    last_err = str(e)
                    try:
                        if part is not None:
                            part.unlink(missing_ok=True)
                    except Exception:
                        pass
                    time.sleep(1.5 * (attempt + 1))
            if ok and target is not None and target.suffix.lower() not in AUDIO_EXT:
                ok = False
                job["errorCode"] = "UNSUPPORTED_AUDIO_FORMAT"
                job["error"] = "暂不支持 %s 音频格式，未标记为可用下载" % target.suffix.lower()
                job["errorDetail"] = "文件已保留在下载目录；请转换为支持的音频格式后再导入曲库"
            if ok and target is not None:
                job["file"] = str(target)
                job["status"] = "done"
                if to_library:
                    try:
                        LIBRARY_DIR.mkdir(parents=True, exist_ok=True)
                        dest = LIBRARY_DIR / target.name
                        if not dest.exists() or dest.stat().st_size != target.stat().st_size:
                            shutil.copy2(target, dest)
                        job["libraryFile"] = str(dest)
                    except Exception as e:
                        job["errorCode"] = "LIBRARY_COPY_FAILED"
                        job["error"] = "已下载但复制到曲库失败：" + str(e)
                        job["errorDetail"] = str(e)
            elif job["status"] == "running":
                job["status"] = "failed"
                job["errorCode"] = "EXT_DOWNLOAD_FAILED"
                job["error"] = "「%s」下载失败：%s" % (src_name, last_err or "未知错误")
                job["errorDetail"] = (detail + "\n" + last_err).strip()[-500:] or "下载未成功"
        except Exception as e:
            job["status"] = "failed"
            job["errorCode"] = job.get("errorCode") or "EXT_DOWNLOAD_FAILED"
            job["error"] = str(e)
            job["errorDetail"] = (detail + "\n" + str(e)).strip()[-500:]
        finally:
            job["finishedAt"] = time.time()
            log("ext-download %s %s -> %s (%s)" % (src_id, job_name, job["status"],
                                                    job["error"] or job["file"]))
            st = job.get("status")
            if st == "done":
                _sync_hook(yd_sync.hook_task_end, job_id, "succeeded", "")
                if job.get("libraryFile"):
                    _record_recent_safely(job["libraryFile"])
                    _sync_hook(yd_sync.hook_library_mark, name, artist, src_id, "")
            elif st == "failed":
                _sync_hook(yd_sync.hook_task_end, job_id, "failed", job.get("errorCode") or "")

    threading.Thread(target=worker, daemon=True).start()
    return {"ok": True, "jobId": job_id, "status": "running"}


def start_external_download(payload):
    """外部音源通用下载（v1.3.1 增量）：downloadRoute=音源 id 时按注册表取模块，复用直链下载链路。"""
    route = str(payload.get("downloadRoute") or "").strip().lower()
    if not route:
        return {"ok": False, "errorCode": "BAD_REQUEST", "error": "缺少 downloadRoute",
                "errorDetail": "外部音源下载需要 downloadRoute=音源 id"}
    if yd_sources is None:
        return {"ok": False, "errorCode": "SOURCE_NOT_FOUND", "error": "音源注册表不可用",
                "errorDetail": "yd_sources 导入失败：" + _SOURCES_IMPORT_ERROR}
    ent = yd_sources.get(route)
    if ent is None:
        return {"ok": False, "errorCode": "SOURCE_NOT_FOUND", "error": "音源未注册：%s" % route,
                "errorDetail": "downloadRoute=%s 在注册表中不存在" % route}
    if not ent.get("enabled"):
        return {"ok": False, "errorCode": "SOURCE_DISABLED", "error": "音源已禁用：%s" % route,
                "errorDetail": "先在音源管理里启用该音源再下载"}
    if ent.get("status") == "error":
        return {"ok": False, "errorCode": "SOURCE_LOAD_FAILED", "error": "音源加载失败：%s" % route,
                "errorDetail": ent.get("loadError") or "模块加载失败"}
    mod = None
    for s in yd_sources.snapshot():
        if s["id"] == route:
            mod = s["module"]
            break
    if mod is None:
        return {"ok": False, "errorCode": "SOURCE_LOAD_FAILED", "error": "音源模块不可用：%s" % route,
                "errorDetail": ent.get("loadError") or "模块加载失败"}
    if not callable(getattr(mod, "get_url", None)) or not ent.get("urlPlatforms"):
        return {"ok": False, "errorCode": "SOURCE_NO_URL", "error": "音源不支持下载：%s" % route,
                "errorDetail": "该音源未实现 get_url 或 urlPlatforms 为空"}
    return start_external_download_job(payload, mod=mod, src_id=route, src_name=ent.get("name") or route)


def job_error_payload(job):
    return {
        "ok": False,
        "errorCode": job.get("errorCode") or "DOWNLOAD_FAILED",
        "error": job.get("error") or "下载失败",
        "errorDetail": job.get("errorDetail") or job.get("error") or "",
        "job": job,
    }


def _parse_multipart(content_type, raw):
    """极简 multipart/form-data 解析：返回 {字段名: bytes}（v1.3.1 增量，仅用于音源配置导入）。"""
    m = re.search(r'boundary="?([^";]+)"?', content_type or "")
    if not m:
        return None
    boundary = m.group(1).strip().encode("utf-8")
    out = {}
    for part in raw.split(b"--" + boundary):
        if not part or part.strip() in (b"--", b""):
            continue
        seg = part.split(b"\r\n\r\n", 1)
        if len(seg) != 2:
            continue
        head, body = seg
        name_m = re.search(rb'name="([^"]+)"', head)
        if not name_m:
            continue
        name = name_m.group(1).decode("utf-8", "replace")
        if body.endswith(b"\r\n"):
            body = body[:-2]
        out[name] = body
    return out


# ===== v1.3.1 增量：UI 直出模式（YD_UI=1 才生效，默认关闭；仅新增路由，不改任何旧接口） =====
# 用途：安卓 APK / 本地浏览器直接打开 http://127.0.0.1:18765 即得看板界面，
#       /api/* 内部路由回本服务，/sync/* 转发 18766（注入密钥头），无需再起 18768 看板。
UI_ENABLED = os.getenv("YD_UI", "") in ("1", "true", "yes", "on")
UI_FILE = Path(os.getenv("YD_UI_FILE", str(BASE_DIR / "yd_ui.html")))
UI_SYNC_BASE = os.getenv("YD_SYNC_BASE", "http://127.0.0.1:18766").rstrip("/")


def _ui_sync_db():
    return DATA_DIR / "sync.db"


def _ui_identity():
    db = _ui_sync_db()
    if not db.exists():
        return None
    try:
        conn = sqlite3.connect(str(db), timeout=5)
        rows = dict(conn.execute(
            "SELECT key, value FROM meta WHERE key IN ('sync_secret','node_id','node_name')").fetchall())
        conn.close()
        if rows.get("sync_secret") and rows.get("node_id"):
            return {"secret": rows["sync_secret"], "node_id": rows["node_id"],
                    "node_name": rows.get("node_name") or rows["node_id"]}
    except sqlite3.Error:
        return None
    return None


def _ui_sync_call(method, sub, body, ident, timeout=15):
    """转发到 18766 同步服务，注入密钥头；返回 (code, bytes)。"""
    req = urllib.request.Request(UI_SYNC_BASE + sub, data=body, method=method)
    req.add_header("Content-Type", "application/json; charset=utf-8")
    req.add_header("X-Sync-Secret", ident["secret"])
    req.add_header("X-Node-Id", ident["node_id"])
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, resp.read()
    except urllib.error.HTTPError as e:
        return e.code, e.read()
    except Exception as e:
        return 502, json.dumps({"ok": False, "error": "同步服务不可达：" + str(e)},
                               ensure_ascii=False).encode("utf-8")


def _ui_config():
    ident = _ui_identity()
    return {"ok": True, "node_id": ident["node_id"] if ident else "",
            "node_name": ident["node_name"] if ident else "",
            "api_base": "http://127.0.0.1:%s" % PORT, "sync_base": UI_SYNC_BASE,
            "sync_db": str(_ui_sync_db()), "sync_db_found": bool(ident)}


def _ui_norm_part(value):
    s = unicodedata.normalize("NFKC", str(value or "")).strip()
    s = re.sub(r"\s+", " ", s)
    return s.casefold()


def _ui_track_key(title, artist=""):
    joined = _ui_norm_part(title) + "\x1f" + _ui_norm_part(artist)
    return "track:v1:" + hashlib.sha256(joined.encode("utf-8")).hexdigest()[:32]


def _ui_mark(payload):
    """曲库标记：构造 library_mark 变更走同步协议 /v1/apply（与看板 yd_dashboard 口径一致）。"""
    ident = _ui_identity()
    if not ident:
        return {"ok": False, "error": "同步库不可用（sync.db 不存在或未初始化）"}
    title = str(payload.get("title") or "").strip()
    if not title:
        return {"ok": False, "error": "缺少 title"}
    artist = str(payload.get("artist") or "").strip()
    tk = _ui_track_key(title, artist)
    now_ms = int(time.time() * 1000)
    ver = [now_ms, 0, ident["node_id"]]
    change = {
        "change_id": ident["node_id"] + ":ui-" + uuid.uuid4().hex,
        "entity_type": "library_mark", "entity_id": tk, "op": "upsert",
        "origin_node": ident["node_id"], "origin_seq": now_ms,
        "version": ver, "field_versions": {"marks:in_library": ver},
        "payload": {"track_key": tk, "title": title, "artist": artist,
                    "album": "", "marks": {"in_library": bool(payload.get("in_library"))}},
    }
    code, raw = _ui_sync_call("POST", "/v1/apply",
                              json.dumps({"changes": [change]}, ensure_ascii=False).encode("utf-8"), ident, timeout=15)
    try:
        stats = json.loads(raw.decode("utf-8"))
    except ValueError:
        stats = {"ok": False, "error": "同步服务响应异常"}
    if code == 403:  # 密钥可能已轮换，重读一次
        ident2 = _ui_identity()
        if ident2:
            ident = ident2
            code, raw = _ui_sync_call("POST", "/v1/apply",
                                      json.dumps({"changes": [change]}, ensure_ascii=False).encode("utf-8"), ident, timeout=15)
            try:
                stats = json.loads(raw.decode("utf-8"))
            except ValueError:
                stats = {"ok": False, "error": "同步服务响应异常"}
    try:  # 通知对端（尽力而为）
        _ui_sync_call("POST", "/v1/notify", b"{}", ident, timeout=5)
    except Exception:
        pass
    ok = code == 200 and stats.get("ok") and not stats.get("quarantined")
    return {"ok": bool(ok), "track_key": tk, "stats": stats}


class Handler(BaseHTTPRequestHandler):
    server_version = "YunDieMusicAPI/" + VERSION

    def log_message(self, fmt, *args):
        _record_request(getattr(self, "command", "UNKNOWN"), getattr(self, "path", ""))
        if HTTP_ACCESS_LOG:
            log("%s %s" % (self.address_string(), fmt % args))

    def send_json(self, obj, code=200):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    # ===== v1.3.1 增量：UI 直出模式辅助（仅 UI_ENABLED 时被调用） =====
    def _serve_ui_page(self):
        try:
            body = UI_FILE.read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)
        except Exception as e:
            self.send_json({"ok": False, "error": "界面文件读取失败", "errorDetail": str(e)}, 500)

    def _ui_forward_sync(self, method, sub, body):
        if not sub.startswith("/v1/"):
            self.send_json({"ok": False, "error": "仅允许 /sync/v1/*"}, 403)
            return
        ident = _ui_identity()
        if not ident:
            self.send_json({"ok": False, "error": "同步库不可用（sync.db 不存在或未初始化）"}, 503)
            return
        code, resp = _ui_sync_call(method, sub, body, ident, timeout=60)
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(resp)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(resp)

    def _serve_playback(self, qs, head_only=False):
        """为应用内 audio 元素提供本地/上游音频流，支持单段 Range 与进度拖拽。"""
        if yd_player is None:
            self.send_json({"ok": False, "error": "播放模块不可用", "errorDetail": _PLAYER_IMPORT_ERROR}, 500)
            return
        session = yd_player.get_session((qs.get("token") or [""])[0])
        if not session:
            self.send_json({"ok": False, "errorCode": "PLAYBACK_SESSION_EXPIRED", "error": "播放会话不存在或已过期，请重新播放"}, 404)
            return
        range_header = self.headers.get("Range") or ""
        item = session.get("item") or {}
        try:
            if session.get("kind") == "local":
                path = Path(session["path"])
                size = path.stat().st_size
                start, end = 0, size - 1
                code = 200
                if range_header:
                    selected = yd_player.parse_range(range_header, size)
                    if selected is None:
                        self.send_response(416)
                        self.send_header("Content-Range", "bytes */%d" % size)
                        self.send_header("Content-Length", "0")
                        self.end_headers()
                        return
                    start, end = selected
                    code = 206
                length = max(0, end - start + 1)
                self.send_response(code)
                self.send_header("Content-Type", yd_player.audio_mime(path.name))
                self.send_header("Content-Length", str(length))
                self.send_header("Accept-Ranges", "bytes")
                self.send_header("Cache-Control", "no-store")
                if code == 206:
                    self.send_header("Content-Range", "bytes %d-%d/%d" % (start, end, size))
                self.end_headers()
                if not head_only:
                    with path.open("rb") as source:
                        source.seek(start)
                        remaining = length
                        while remaining > 0:
                            chunk = source.read(min(256 * 1024, remaining))
                            if not chunk:
                                break
                            self.wfile.write(chunk)
                            remaining -= len(chunk)
                return

            try:
                response = yd_player.open_remote(session, range_header, "HEAD" if head_only else "GET")
            except urllib.error.HTTPError:
                if not head_only:
                    raise
                response = yd_player.open_remote(session, range_header, "GET")
            with response:
                code = int(getattr(response, "status", 200) or 200)
                upstream_length = int(response.headers.get("Content-Length") or 0)
                start = 0
                # 某些上游忽略 Range：本地跳过已请求偏移，避免进度拖拽总是回到开头。
                if range_header and code == 200:
                    match = re.fullmatch(r"bytes=(\d+)-(\d*)", range_header.strip())
                    if match and int(match.group(1)) > 0:
                        start = int(match.group(1))
                        remaining_skip = start
                        while remaining_skip > 0:
                            chunk = response.read(min(256 * 1024, remaining_skip))
                            if not chunk:
                                raise RuntimeError("上游音频短于请求进度")
                            remaining_skip -= len(chunk)
                        total = start + upstream_length if upstream_length else 0
                        requested_end = int(match.group(2)) if match.group(2) else (total - 1 if total else start + upstream_length - 1)
                        end = min(requested_end, total - 1) if total else requested_end
                        length = max(0, min(upstream_length, end - start + 1))
                        code = 206
                    else:
                        length = upstream_length
                else:
                    length = upstream_length
                content_type = response.headers.get("Content-Type") or ""
                if not content_type.startswith("audio/"):
                    content_type = yd_player.audio_mime(str(item.get("name") or "") + "." + str(session.get("format") or ""))
                self.send_response(code)
                self.send_header("Content-Type", content_type.split(";", 1)[0])
                self.send_header("Accept-Ranges", "bytes")
                self.send_header("Cache-Control", "no-store")
                if code == 206:
                    content_range = response.headers.get("Content-Range")
                    if not content_range:
                        total = start + upstream_length if upstream_length else "*"
                        content_range = "bytes %d-%d/%s" % (start, start + length - 1, total)
                    self.send_header("Content-Range", content_range)
                if length > 0:
                    self.send_header("Content-Length", str(length))
                self.end_headers()
                if not head_only:
                    remaining = length
                    while True:
                        read_size = 256 * 1024 if remaining <= 0 else min(256 * 1024, remaining)
                        chunk = response.read(read_size)
                        if not chunk:
                            break
                        self.wfile.write(chunk)
                        if remaining > 0:
                            remaining -= len(chunk)
                            if remaining <= 0:
                                break
                return
        except (BrokenPipeError, ConnectionResetError):
            return
        except urllib.error.HTTPError as exc:
            self.send_json({"ok": False, "errorCode": "PLAYBACK_UPSTREAM_ERROR", "error": "上游音频请求失败：HTTP %s" % exc.code}, exc.code)
        except Exception as exc:
            self.send_json({"ok": False, "errorCode": "PLAYBACK_STREAM_ERROR", "error": str(exc)}, 502)

    def do_HEAD(self):
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path.rstrip("/") or "/"
        if UI_ENABLED and path.startswith("/api/"):
            path = path[4:].rstrip("/") or "/"
        if path == "/play/stream":
            self._serve_playback(urllib.parse.parse_qs(parsed.query), head_only=True)
        else:
            self.send_response(404)
            self.send_header("Content-Length", "0")
            self.end_headers()

    def do_GET(self):
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path.rstrip("/") or "/"
        qs = urllib.parse.parse_qs(parsed.query)
        if UI_ENABLED:
            if path in ("/", "/index.html"):
                if UI_FILE.exists():
                    self._serve_ui_page()
                else:
                    self.send_json({"ok": False, "error": "界面文件不存在", "errorDetail": str(UI_FILE)}, 404)
                return
            if path == "/favicon.ico":
                self.send_response(204)
                self.end_headers()
                return
            if path == "/ui/config":
                self.send_json(_ui_config())
                return
            if path.startswith("/api/"):
                path = path[4:].rstrip("/") or "/"
            elif path.startswith("/sync/"):
                self._ui_forward_sync("GET", path[5:], b"")
                return
        try:
            if path == "/power-stats":
                self.send_json(power_stats())
                return
            if path == "/play/stream":
                self._serve_playback(qs)
                return
            if path in ("/", "/health"):
                ok, uid, _info = check_login()
                gok, gwhy = group_health()
                self.send_json({
                    "ok": True, "service": APP_NAME, "version": VERSION,
                    "loggedIn": ok, "uid": uid,
                    "groupReady": gok, "groupError": ("" if gok else gwhy),
                    "groupCatalog": (catalog_coverage(None) or {}),
                    "sources": _sources_health(),
                    "saveDir": str(current_save_dir()), "libraryDir": str(LIBRARY_DIR), "port": PORT,
                })
                return
            if path == "/index":
                if yd_catalog is None:
                    self.send_json({"ok": False, "errorCode": "INDEX_UNAVAILABLE",
                                    "error": "本地索引模块未加载", "errorDetail": "yd_catalog 导入失败"}, 500)
                    return
                if (qs.get("refresh") or ["0"])[0].lower() in ("1", "true", "yes"):
                    gid = (qs.get("gid") or [""])[0]
                    yd_catalog.refresh(gid or None)
                    log("收到索引刷新请求 gid=%s" % (gid or "全部"))
                details = None
                if (qs.get("details") or ["0"])[0].lower() in ("1", "true", "yes"):
                    details = []
                    try:
                        for group in group_list():
                            gid = str(group.get("gid") or "")
                            details.append({"gid": gid, "name": group.get("name") or "",
                                            "coverage": catalog_coverage(gid),
                                            "snapshot": yd_catalog.snapshot(gid)})
                    except Exception as error:  # noqa: BLE001
                        details = {"error": str(error)}
                self.send_json({"ok": True, "index": catalog_coverage(None),
                                "refresh": (qs.get("refresh") or ["0"])[0], "groups": details})
                return
            if path == "/search":
                word = (qs.get("q") or qs.get("keyword") or [""])[0]
                source = (qs.get("source") or ["all"])[0]
                try:
                    limit = int((qs.get("limit") or ["20"])[0])
                except Exception:
                    limit = 20
                audio = (qs.get("audio") or ["0"])[0].lower() in ("1", "true", "yes")
                fmt = (qs.get("format") or [""])[0]
                split = (qs.get("split") or ["0"])[0].lower() in ("1", "true", "yes")
                group_id = (qs.get("gid") or qs.get("group_id") or [""])[0]
                res = do_search(word, source, limit, audio, fmt, split, group_id)
                if not res.get("ok"):
                    self.send_json({"ok": False, "errorCode": res.get("errorCode") or "BAD_REQUEST",
                                    "error": res.get("error") or "请求参数错误", "errorDetail": res.get("error") or ""}, 400)
                else:
                    self.send_json(res)
                    _sync_hook(yd_sync.hook_search, word, source, "legacy", res.get("count") or 0)
                return
            # ===== v1.3.1 新增：双口径合并搜索（网盘优先，空结果兜底线上） =====
            if path in ("/search/dsh", "/search/manual"):
                mode = "dsh" if path.endswith("dsh") else "manual"
                word = (qs.get("q") or qs.get("keyword") or [""])[0]
                source = (qs.get("source") or ["all"])[0]
                try:
                    # limit=0 明确表示取全部匹配；保持默认 20，兼容旧调用方。
                    limit = max(0, int((qs.get("limit") or ["20"])[0]))
                except Exception:
                    limit = 20
                split = (qs.get("split") or ["0"])[0].lower() in ("1", "true", "yes")
                group_id = (qs.get("gid") or qs.get("group_id") or [""])[0]
                scope = (qs.get("scope") or ["mixed"])[0]  # v1.3.1 增量：netdisk/external/mixed，缺省 mixed 与旧行为一致
                try:
                    res = search_consolidated(word, mode=mode, source=source, limit=limit,
                                              group_id=group_id, split=split, scope=scope)
                    if not res.get("ok"):
                        self.send_json({"ok": False, "errorCode": res.get("errorCode") or "BAD_REQUEST",
                                        "error": res.get("error") or "请求参数错误",
                                        "errorDetail": res.get("error") or ""}, 400)
                    else:
                        self.send_json(res)
                        _sync_hook(yd_sync.hook_search, word, source, mode, res.get("count") or 0)
                except Exception as e:
                    log("GET %s error: %s" % (self.path, e))
                    self.send_json({"ok": False, "errorCode": "INTERNAL_ERROR", "error": str(e), "errorDetail": str(e)}, 500)
                return
            if path == "/job":
                jid = (qs.get("id") or [""])[0]
                with JOBS_LOCK:
                    job = dict(JOBS.get(jid) or {})
                if not job:
                    self.send_json({"ok": False, "errorCode": "JOB_NOT_FOUND", "error": "任务不存在", "errorDetail": "jobId 不存在或已过期"}, 404)
                else:
                    resp = {"ok": True, "job": job}
                    if job.get("status") == "failed":
                        resp["errorCode"] = job.get("errorCode") or "DOWNLOAD_FAILED"
                        resp["error"] = job.get("error") or "下载失败"
                        resp["errorDetail"] = job.get("errorDetail") or job.get("error") or ""
                    self.send_json(resp)
                return
            if path == "/jobs":
                with JOBS_LOCK:
                    jobs = [dict(job) for job in JOBS.values()]
                jobs.sort(key=lambda x: float(x.get("startedAt") or 0), reverse=True)
                self.send_json({"ok": True, "items": jobs, "count": len(jobs)})
                return
            if path == "/library":
                self.send_json(list_library())
                return
            if path == "/recent":
                self.send_json(list_recent())
                return
            # ===== 通用外部模块管理接口 =====
            if path == "/sources":
                items = (yd_sources.list_sources() if yd_sources is not None else [])
                self.send_json({"ok": True, "items": items, "netdisk": yd_sources.netdisk_info() if yd_sources is not None else None})
                return
            if path.startswith("/sources/"):
                sid = path[len("/sources/"):].strip().lower()
                if sid == "netdisk":
                    self.send_json({"ok": True,
                                    "source": (yd_sources.netdisk_info() if yd_sources is not None else None)})
                    return
                if yd_sources is None:
                    self.send_json({"ok": False, "errorCode": "SOURCE_NOT_FOUND", "error": "音源不存在：%s" % sid,
                                    "errorDetail": "yd_sources 导入失败"}, 404)
                    return
                ent = yd_sources.get(sid)
                if ent is None:
                    self.send_json({"ok": False, "errorCode": "SOURCE_NOT_FOUND", "error": "音源不存在：%s" % sid,
                                    "errorDetail": ""}, 404)
                else:
                    self.send_json({"ok": True, "source": ent})
                return
            self.send_json({"ok": False, "errorCode": "NOT_FOUND", "error": "未知接口：" + path, "errorDetail": "可用端点：/health /search /search/dsh /search/manual /job /library /recent /sources"}, 404)
        except Exception as e:
            log("GET %s error: %s" % (self.path, e))
            self.send_json({"ok": False, "errorCode": "INTERNAL_ERROR", "error": str(e), "errorDetail": str(e)}, 500)

    def do_POST(self):
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path.rstrip("/") or "/"
        try:
            length = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(length) if length else b"{}"
            ctype = (self.headers.get("Content-Type") or "").strip().lower()
            if UI_ENABLED:
                if path == "/ui/mark":
                    try:
                        req = json.loads(raw.decode("utf-8") or "{}")
                    except ValueError:
                        self.send_json({"ok": False, "error": "请求体不是合法 JSON"}, 400)
                        return
                    res = _ui_mark(req)
                    self.send_json(res, 200 if res.get("ok") else 400)
                    return
                if path.startswith("/api/"):
                    path = path[4:].rstrip("/") or "/"
                elif path.startswith("/sync/"):
                    self._ui_forward_sync("POST", path[5:], raw)
                    return
            if path == "/sources/import" and ctype.startswith("multipart/form-data"):
                self._handle_sources_import_multipart(raw, self.headers.get("Content-Type") or "")
                return
            payload = json.loads(raw.decode("utf-8") or "{}")
            if not isinstance(payload, dict):
                raise ValueError("JSON body 必须是对象")
            if path == "/search/history/clear":
                if yd_sync is None:
                    self.send_json({"ok": False, "errorCode": "SYNC_UNAVAILABLE", "error": "搜索历史模块不可用"}, 503)
                else:
                    result = yd_sync.clear_search_history()
                    self.send_json(result, 200 if result.get("ok") else 500)
                return
            if path == "/play/prepare":
                if yd_player is None:
                    self.send_json({"ok": False, "error": "播放模块不可用", "errorDetail": _PLAYER_IMPORT_ERROR}, 500)
                else:
                    result = yd_player.prepare(sys.modules[__name__], payload)
                    self.send_json(result, 200 if result.get("ok") else 400)
                return
            if path == "/download":
                item = payload.get("item") if isinstance(payload.get("item"), dict) else None
                if item:
                    merged = dict(item)
                    for k in ("saveDir", "toLibrary", "wait", "waitTimeout"):
                        if k in payload:
                            merged[k] = payload[k]
                    payload = merged
                # 网盘使用内置链路；其他 downloadRoute 必须是使用者注册的外部模块 id。
                route = str(payload.get("downloadRoute") or "netdisk").strip().lower()
                if route == "netdisk":
                    res = start_download(payload)
                    if not res.get("ok"):
                        self.send_json(res, 400)
                        return
                else:
                    res = start_external_download(payload)
                    if not res.get("ok"):
                        code = {"SOURCE_NOT_FOUND": 404, "SOURCE_DISABLED": 403, "SOURCE_NO_URL": 400,
                                "SOURCE_LOAD_FAILED": 422}.get(res.get("errorCode"), 400)
                        self.send_json(res, code)
                        return
                wait = payload.get("wait", True)
                if wait:
                    jid = res["jobId"]
                    deadline = time.time() + float(payload.get("waitTimeout") or 240)
                    while time.time() < deadline:
                        with JOBS_LOCK:
                            job = dict(JOBS.get(jid) or {})
                        if job.get("status") != "running":
                            if job.get("status") == "done":
                                self.send_json({"ok": True, "job": job})
                            else:
                                self.send_json(job_error_payload(job), 502)
                            return
                        time.sleep(1)
                    with JOBS_LOCK:
                        job = dict(JOBS.get(jid) or {})
                    self.send_json({"ok": True, "status": "running", "jobId": jid, "job": job})
                    return
                self.send_json(res)
                return
            # ===== 通用外部模块管理接口 =====
            if path == "/sources/import":
                cfg_obj = payload.get("config") if isinstance(payload.get("config"), dict) else payload
                res = yd_sources.import_source(cfg_obj, force=(payload.get("force") in (True, 1, "1"))) if yd_sources is not None else None
                if res is None:
                    self.send_json({"ok": False, "errorCode": "SOURCE_UNAVAILABLE", "error": "音源注册表不可用",
                                    "errorDetail": "yd_sources 导入失败"}, 500)
                    return
                if not res.get("ok"):
                    code = {"SOURCE_DUPLICATE": 409, "SOURCE_MODULE_MISSING": 422,
                            "SOURCE_SAVE_FAILED": 500}.get(res.get("errorCode"), 400)
                    self.send_json(res, code)
                    return
                self.send_json(res)
                return
            if path.startswith("/sources/") and path.endswith("/toggle"):
                sid = path[len("/sources/"):-len("/toggle")].strip().lower()
                enabled = bool(payload.get("enabled"))
                res = yd_sources.set_enabled(sid, enabled) if yd_sources is not None else None
                if res is None:
                    self.send_json({"ok": False, "errorCode": "SOURCE_UNAVAILABLE", "error": "音源注册表不可用",
                                    "errorDetail": "yd_sources 导入失败"}, 500)
                    return
                if not res.get("ok"):
                    code = 404 if res.get("errorCode") == "SOURCE_NOT_FOUND" else 403
                    self.send_json(res, code)
                    return
                self.send_json(res)
                return
            if path.startswith("/sources/"):
                self.send_json({"ok": False, "errorCode": "NOT_FOUND", "error": "未知接口：" + path,
                                "errorDetail": "音源管理端点：GET /sources、POST /sources/import、POST /sources/<id>/toggle、DELETE /sources/<id>"}, 404)
                return
            self.send_json({"ok": False, "errorCode": "NOT_FOUND", "error": "未知接口：" + path, "errorDetail": "可用端点：POST /download /play/prepare /sources/import /sources/<id>/toggle；DELETE /sources/<id>"}, 404)
        except json.JSONDecodeError as e:
            self.send_json({"ok": False, "errorCode": "BAD_REQUEST", "error": "请求体不是合法 JSON", "errorDetail": str(e)}, 400)
        except Exception as e:
            log("POST %s error: %s" % (self.path, e))
            self.send_json({"ok": False, "errorCode": "INTERNAL_ERROR", "error": str(e), "errorDetail": str(e)}, 500)

    def do_DELETE(self):
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path.rstrip("/") or "/"
        qs = urllib.parse.parse_qs(parsed.query)
        if UI_ENABLED and path.startswith("/api/"):
            path = path[4:].rstrip("/") or "/"
        try:
            if path == "/recent":
                identity = (qs.get("id") or [""])[0]
                result = delete_recent(identity)
                self.send_json(result, 200 if result.get("ok") else 404)
                return
            if path == "/job":
                jid = (qs.get("id") or [""])[0]
                with JOBS_LOCK:
                    job = dict(JOBS.get(jid) or {})
                    if job and job.get("status") != "running":
                        JOBS.pop(jid, None)
                if not job:
                    self.send_json({"ok": False, "errorCode": "JOB_NOT_FOUND", "error": "下载记录不存在"}, 404)
                elif job.get("status") == "running":
                    self.send_json({"ok": False, "errorCode": "JOB_RUNNING", "error": "下载完成后才能删除该记录"}, 409)
                else:
                    # 仅移除队列内存记录；job.file/libraryFile 指向的音频绝不在这里删除。
                    self.send_json({"ok": True, "deleted": 1, "filesDeleted": 0})
                return
            if path.startswith("/sources/"):
                sid = path[len("/sources/"):].strip().lower()
                res = yd_sources.delete_source(sid) if yd_sources is not None else None
                if res is None:
                    self.send_json({"ok": False, "errorCode": "SOURCE_UNAVAILABLE", "error": "音源注册表不可用",
                                    "errorDetail": "yd_sources 导入失败"}, 500)
                    return
                if not res.get("ok"):
                    code = 403 if res.get("errorCode") == "NETDISK_PROTECTED" else 404
                    self.send_json(res, code)
                    return
                self.send_json(res)
                return
            self.send_json({"ok": False, "errorCode": "NOT_FOUND", "error": "未知接口：" + path,
                            "errorDetail": "DELETE 仅支持 /sources/<id>"}, 404)
        except Exception as e:
            log("DELETE %s error: %s" % (self.path, e))
            self.send_json({"ok": False, "errorCode": "INTERNAL_ERROR", "error": str(e), "errorDetail": str(e)}, 500)

    def _handle_sources_import_multipart(self, raw, content_type):
        """POST /sources/import（multipart/form-data，file=音源配置 JSON 文件）。"""
        try:
            fields = _parse_multipart(content_type, raw)
            if not fields:
                self.send_json({"ok": False, "errorCode": "SOURCE_BAD_CONFIG", "error": "multipart 解析失败",
                                "errorDetail": "无法识别 boundary 或缺少字段"}, 400)
                return
            data = fields.get("file") or fields.get("config")
            if data is None:
                self.send_json({"ok": False, "errorCode": "SOURCE_BAD_CONFIG", "error": "缺少 file 字段",
                                "errorDetail": "multipart 需要 file=音源配置 JSON 文件"}, 400)
                return
            if len(data) > 64 * 1024:
                self.send_json({"ok": False, "errorCode": "SOURCE_BAD_CONFIG", "error": "配置文件过大",
                                "errorDetail": "配置 JSON 不能超过 64KB"}, 400)
                return
            cfg_obj = json.loads(data.decode("utf-8"))
            if not isinstance(cfg_obj, dict):
                raise ValueError("配置必须是 JSON 对象")
            if yd_sources is None:
                self.send_json({"ok": False, "errorCode": "SOURCE_UNAVAILABLE", "error": "音源注册表不可用",
                                "errorDetail": "yd_sources 导入失败"}, 500)
                return
            res = yd_sources.import_source(cfg_obj)
            if not res.get("ok"):
                code = {"SOURCE_DUPLICATE": 409, "SOURCE_MODULE_MISSING": 422,
                        "SOURCE_SAVE_FAILED": 500}.get(res.get("errorCode"), 400)
                self.send_json(res, code)
                return
            self.send_json(res)
        except json.JSONDecodeError as e:
            self.send_json({"ok": False, "errorCode": "SOURCE_BAD_CONFIG", "error": "配置文件不是合法 JSON",
                            "errorDetail": str(e)}, 400)
        except Exception as e:
            self.send_json({"ok": False, "errorCode": "SOURCE_BAD_CONFIG", "error": "导入失败：" + str(e),
                            "errorDetail": str(e)}, 400)


def main():
    log("===== %s 启动 v%s port=%s base=%s =====" % (APP_NAME, VERSION, PORT, BASE_DIR))
    try:
        repair_core_stoken()
    except Exception as e:
        log("修复 core stoken 异常：" + str(e))
    try:
        gok, gwhy = group_health()
        log("启动自检：群文件功能 %s%s" % ("可用" if gok else "不可用", ("" if gok else "（" + gwhy + "）")))
    except Exception as e:
        log("启动自检异常：" + str(e))
    if yd_catalog is not None:
        try:
            yd_catalog.ensure_shares  # noqa: B018
            for g in (group_list() or []):
                if re.search(r"音乐|歌曲|无损|音频|MP3|歌", g.get("name", ""), re.I):
                    try:
                        yd_catalog.ensure_shares(str(g["gid"]))
                    except Exception as e:
                        log("索引初始化群 %s 失败：%s" % (g.get("gid"), e))
            yd_catalog.start_background()
            log("群文件本地索引：" + json.dumps(yd_catalog.stats(), ensure_ascii=False))
        except Exception as e:
            log("启动索引线程异常：" + str(e))
    else:
        log("本地索引模块不可用，群搜索仍走现场遍历")
    try:
        if yd_sync is not None:
            yd_sync.ensure_started()
    except Exception as e:
        log("启动同步模块异常：" + str(e))
    try:
        server = ThreadingHTTPServer((HOST, PORT), Handler)
    except OSError as e:
        log("端口 %s 被占用或无法监听：%s" % (PORT, e))
        return
    log("listening on http://%s:%s" % (HOST, PORT))
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    main()