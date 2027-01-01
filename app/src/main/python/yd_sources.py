# -*- coding: utf-8 -*-
"""CloudDisc 外部音源注册表。

项目只提供通用模块注册与调度框架，不内置具体外部音源、上游地址或模块。
网盘能力独立于本注册表；外部模块及其合规性由使用者自行负责。
"""
import importlib
import json
import os
import re
import threading
from pathlib import Path

SCHEMA = 1
ID_RE = re.compile(r"^[a-z][a-z0-9_-]{1,31}$")
MODULE_RE = re.compile(r"^[a-zA-Z_][a-zA-Z0-9_]{0,63}$")
RESERVED = {
    "netdisk", "personal", "group", "all", "sync", "manual", "dsh",
    "legacy", "ext", "sources", "source", "library",
}

DATA_DIR = Path(os.getenv("LOCALAPPDATA", str(Path(__file__).resolve().parent))) / "YunDieMusic"
SOURCES_FILE = DATA_DIR / "sources.json"
_LOCK = threading.RLock()
_MOD_CACHE = {}


def _default_doc():
    """出厂注册表为空，不自动恢复或注入任何外部音源。"""
    return {"schema": SCHEMA, "sources": []}


def _load_doc():
    try:
        obj = json.loads(SOURCES_FILE.read_text(encoding="utf-8"))
    except Exception:
        return _default_doc()
    if not isinstance(obj, dict) or not isinstance(obj.get("sources"), list):
        return _default_doc()
    return obj


def _save_doc(doc):
    try:
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        tmp = SOURCES_FILE.with_suffix(".tmp")
        tmp.write_text(json.dumps(doc, ensure_ascii=False, indent=2), encoding="utf-8")
        if SOURCES_FILE.exists():
            try:
                SOURCES_FILE.replace(SOURCES_FILE.with_suffix(".json.bak"))
            except Exception:
                pass
        os.replace(str(tmp), str(SOURCES_FILE))
        return True
    except Exception:
        return False


def _clean_entry(raw):
    """规范化一条外部模块配置；不合法时返回 (None, 错误说明)。"""
    if not isinstance(raw, dict):
        return None, "音源配置必须是 JSON 对象"
    sid = str(raw.get("id") or "").strip().lower()
    if not ID_RE.match(sid):
        return None, "id 不合法（小写字母开头，仅含小写字母/数字/_-，2–32 字符）"
    if sid in RESERVED:
        return None, "id 与保留标识冲突：%s" % sid
    name = str(raw.get("name") or "").strip()
    if not name or len(name) > 32:
        return None, "name 必填且不超过 32 字符"
    stype = str(raw.get("type") or "module").strip().lower()
    if stype != "module":
        return None, "type 仅支持 module"
    module = str(raw.get("module") or "").strip()
    if not MODULE_RE.match(module):
        return None, "module 名不合法（标识符，≤64 字符）"
    platforms = raw.get("platforms")
    if platforms is not None:
        if not isinstance(platforms, list) or not all(isinstance(p, str) for p in platforms):
            return None, "platforms 必须是字符串数组"
        platforms = [str(p).strip().lower() for p in platforms if str(p).strip()]
    url_platforms = raw.get("urlPlatforms")
    if url_platforms is not None:
        if not isinstance(url_platforms, list) or not all(isinstance(p, str) for p in url_platforms):
            return None, "urlPlatforms 必须是字符串数组"
        url_platforms = [str(p).strip().lower() for p in url_platforms if str(p).strip()]
    options = raw.get("options")
    if options is not None and not isinstance(options, dict):
        return None, "options 必须是对象"
    return {
        "schema": SCHEMA,
        "id": sid,
        "name": name,
        "type": stype,
        "builtin": False,
        "enabled": bool(raw.get("enabled", True)),
        "module": module,
        "platforms": platforms or [],
        "urlPlatforms": url_platforms or [],
        "options": dict(options or {}),
    }, ""


def _load_module(module_name):
    """加载使用者提供的模块并缓存；失败时不进入调度。"""
    if module_name in _MOD_CACHE:
        return _MOD_CACHE[module_name]["mod"]
    try:
        mod = importlib.import_module(module_name)
        if not callable(getattr(mod, "search", None)):
            raise ImportError("模块缺少 search(keyword, platform, page, size) 函数")
        _MOD_CACHE[module_name] = {"mod": mod, "err": ""}
        return mod
    except Exception as e:
        _MOD_CACHE[module_name] = {"mod": None, "err": str(e)}
        return None


def _module_error(module_name):
    if module_name not in _MOD_CACHE:
        _load_module(module_name)
    return _MOD_CACHE.get(module_name, {}).get("err") or "模块加载失败"


def _public(entry):
    mod = _load_module(entry.get("module") or "")
    load_error = _module_error(entry["module"]) if mod is None else ""
    status = "disabled" if not entry.get("enabled") else ("ok" if mod is not None else "error")
    return {
        "id": entry["id"], "name": entry["name"], "type": entry["type"],
        "builtin": False, "enabled": bool(entry.get("enabled")),
        "status": status, "loadError": load_error,
        "platforms": list(entry.get("platforms") or []),
        "urlPlatforms": list(entry.get("urlPlatforms") or []),
        "module": entry.get("module") or "",
    }


def list_sources():
    """返回全部已注册外部模块，不包含网盘。"""
    with _LOCK:
        return [_public(e) for e in _load_doc().get("sources", [])]


def get(sid):
    with _LOCK:
        for entry in _load_doc().get("sources", []):
            if entry.get("id") == sid:
                pub = _public(entry)
                pub["options"] = dict(entry.get("options") or {})
                return pub
    return None


def netdisk_info():
    return {
        "id": "netdisk", "name": "网盘（个人文件 + 群文件）", "type": "builtin",
        "builtin": True, "enabled": True, "status": "ok", "loadError": "",
        "deletable": False, "toggleable": False,
    }


def snapshot():
    """返回已启用且加载成功的模块，保持注册顺序。"""
    out = []
    with _LOCK:
        for entry in _load_doc().get("sources", []):
            if not entry.get("enabled"):
                continue
            mod = _load_module(entry.get("module") or "")
            if mod is None:
                continue
            out.append({
                "id": entry["id"], "name": entry["name"], "module": mod,
                "platforms": list(entry.get("platforms") or []),
                "urlPlatforms": list(entry.get("urlPlatforms") or []),
                "options": dict(entry.get("options") or {}),
            })
    return out


def import_source(obj, force=False):
    """导入或更新一条模块配置；配置只登记模块名，不包含代码或上游地址。"""
    entry, why = _clean_entry(obj)
    if entry is None:
        return {"ok": False, "errorCode": "SOURCE_BAD_CONFIG", "error": "音源配置不合法", "errorDetail": why}
    mod = _load_module(entry["module"])
    if mod is None:
        return {
            "ok": False, "errorCode": "SOURCE_MODULE_MISSING", "error": "模块加载失败",
            "errorDetail": "模块 %s 无法加载：%s（请先安装使用者自行准备的 .py 模块）"
            % (entry["module"], _module_error(entry["module"])),
        }
    with _LOCK:
        doc = _load_doc()
        sources = doc.get("sources", [])
        for index, old in enumerate(sources):
            if old.get("id") == entry["id"]:
                if not force:
                    return {
                        "ok": False, "errorCode": "SOURCE_DUPLICATE", "error": "音源已存在：%s" % entry["id"],
                        "errorDetail": "同 id 音源已注册，带 force=1 可覆盖导入",
                    }
                sources[index] = entry
                if not _save_doc(doc):
                    return {"ok": False, "errorCode": "SOURCE_SAVE_FAILED", "error": "配置写入失败", "errorDetail": ""}
                return {"ok": True, "source": _public(entry)}
        sources.append(entry)
        if not _save_doc(doc):
            return {"ok": False, "errorCode": "SOURCE_SAVE_FAILED", "error": "配置写入失败", "errorDetail": ""}
    return {"ok": True, "source": _public(entry)}


def delete_source(sid):
    sid = str(sid or "").strip().lower()
    if sid == "netdisk":
        return {"ok": False, "errorCode": "NETDISK_PROTECTED", "error": "网盘是基础能力，不可删除", "errorDetail": ""}
    with _LOCK:
        doc = _load_doc()
        sources = doc.get("sources", [])
        for index, entry in enumerate(sources):
            if entry.get("id") == sid:
                del sources[index]
                if not _save_doc(doc):
                    return {"ok": False, "errorCode": "SOURCE_SAVE_FAILED", "error": "配置写入失败", "errorDetail": ""}
                return {"ok": True, "id": sid}
    return {"ok": False, "errorCode": "SOURCE_NOT_FOUND", "error": "音源不存在：%s" % sid, "errorDetail": ""}


def set_enabled(sid, enabled):
    sid = str(sid or "").strip().lower()
    if sid == "netdisk":
        return {"ok": False, "errorCode": "NETDISK_PROTECTED", "error": "网盘是基础能力，不可禁用", "errorDetail": ""}
    with _LOCK:
        doc = _load_doc()
        for entry in doc.get("sources", []):
            if entry.get("id") == sid:
                entry["enabled"] = bool(enabled)
                if not _save_doc(doc):
                    return {"ok": False, "errorCode": "SOURCE_SAVE_FAILED", "error": "配置写入失败", "errorDetail": ""}
                return {"ok": True, "source": _public(entry)}
    return {"ok": False, "errorCode": "SOURCE_NOT_FOUND", "error": "音源不存在：%s" % sid, "errorDetail": ""}
