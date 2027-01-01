# -*- coding: utf-8 -*-
"""CloudDisc Android 群文件协议适配层。

只替代原 Windows bdp/Node 进程边界，保留本项目实际使用的 groups/gshares/
gls/gsearch/gdownload 数据结构和参数语义。HTTP、Cookie、分页、限流退避、
磁盘缓存和下载校验均在应用进程内完成；凭据不进入命令行或日志。
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

PAN_BASE = "https://pan.baidu.com"
APP_ID = "250528"
MAX_PAGE_SIZE = 100
MAX_LIST_SHARE_PAGES = 10
DIR_CACHE_TTL_MS = 30 * 60 * 1000
EMPTY_DIR_CACHE_TTL_MS = 60 * 1000
SHARE_CACHE_TTL_MS = 5 * 60 * 1000
DEFAULT_MAX_REQUESTS = 400
SAFE_TOKEN_RE = re.compile(r"^[A-Za-z0-9._~-]+$")
WINDOWS_RESERVED_RE = re.compile(r"^(CON|PRN|AUX|NUL|COM\d|LPT\d)(\..*)?$", re.I)
DEFAULT_UA = "Mozilla/5.0 (Linux; Android 13) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0 Mobile Safari/537.36"


def _now_ms():
    return int(time.time() * 1000)


def _s(value):
    return "" if value is None else str(value)


def _int(value, default=0):
    try:
        return int(value)
    except Exception:
        return default


def safe_decode(value):
    """与 decodeURIComponent 的安全版本一致；裸 % 不应让整目录失败。"""
    return urllib.parse.unquote(_s(value), encoding="utf-8", errors="replace")


def safe_token(value, name, max_len=64):
    value = _s(value)
    if not value:
        raise ValueError("%s 不能为空" % name)
    if len(value) > max_len:
        raise ValueError("%s 过长（上限 %d）" % (name, max_len))
    if not SAFE_TOKEN_RE.fullmatch(value):
        raise ValueError("%s 含非法字符（只允许字母/数字/._~-）" % name)
    return value


def safe_download_name(name, fallback):
    leaf = [p for p in _s(name).replace("\\", "/").split("/") if p and p not in (".", "..")]
    leaf = leaf[-1] if leaf else ""
    if not leaf or re.search(r"[\x00-\x1f\x7f]", leaf):
        return fallback
    stem = leaf.split(".", 1)[0]
    if WINDOWS_RESERVED_RE.fullmatch(leaf) or WINDOWS_RESERVED_RE.fullmatch(stem):
        return fallback
    if ":" in leaf or len(leaf) > 255:
        return fallback
    return leaf


def matches_name(pattern, name, mode="all"):
    key = _s(pattern).lower()
    text = _s(name).lower()
    if mode == "exact":
        return text.rsplit("/", 1)[-1] == key
    words = [w for w in re.split(r"\s+", key.strip()) if w]
    if not words:
        return True
    if len(words) == 1:
        return words[0] in text
    if mode == "any":
        return any(w in text for w in words)
    return all(w in text for w in words)


class BdpError(RuntimeError):
    def __init__(self, message, errno=None, throttled=False):
        super().__init__(message)
        self.errno = errno
        self.throttled = throttled


class BdpClient:
    def __init__(self, config_dir, request_func=None):
        self.config_dir = Path(config_dir)
        self.config_dir.mkdir(parents=True, exist_ok=True)
        self.cache_dir = self.config_dir / "cache"
        self._cache = {}
        self._cache_lock = threading.RLock()
        self._bdstoken = ""
        self._bdstoken_expiry = 0
        self._request_func = request_func or self._urllib_json

    @property
    def config_file(self):
        return self.config_dir / "config.json"

    def config(self):
        try:
            obj = json.loads(self.config_file.read_text(encoding="utf-8"))
            return obj if isinstance(obj, dict) else {}
        except Exception:
            return {}

    def login(self, bduss, stoken):
        bduss, stoken = _s(bduss).strip(), _s(stoken).strip()
        if len(bduss) < 30:
            raise ValueError("BDUSS 缺失或过短")
        if len(stoken) < 20 or stoken.startswith("-") or any(c.isspace() for c in stoken):
            raise ValueError("STOKEN 缺失或格式异常")
        cfg = self.config()
        cfg.update({"bduss": bduss, "stoken": stoken, "ua": cfg.get("ua") or DEFAULT_UA})
        temp = self.config_file.with_suffix(".tmp")
        temp.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")
        try:
            os.chmod(temp, 0o600)
        except Exception:
            pass
        os.replace(temp, self.config_file)
        self._bdstoken = ""
        self._bdstoken_expiry = 0
        with self._cache_lock:
            self._cache.clear()
        return {"ok": True}

    def _headers(self, ua=None, include_cookie=True):
        cfg = self.config()
        headers = {
            "User-Agent": ua or cfg.get("ua") or DEFAULT_UA,
            "Referer": "https://pan.baidu.com/disk/main",
            "Accept": "application/json, text/plain, */*",
        }
        if include_cookie:
            bduss, stoken = _s(cfg.get("bduss")).strip(), _s(cfg.get("stoken")).strip()
            if len(bduss) < 30 or len(stoken) < 20:
                raise BdpError("群文件登录配置缺失，请先导入百度网盘凭据")
            headers["Cookie"] = "BDUSS=%s; STOKEN=%s" % (bduss, stoken)
        return headers

    def _urllib_json(self, url, method="GET", body=None, headers=None, timeout=30):
        data = None
        if body is not None:
            data = body if isinstance(body, bytes) else _s(body).encode("utf-8")
        req = urllib.request.Request(url, data=data, method=method, headers=headers or {})
        try:
            with urllib.request.urlopen(req, timeout=timeout) as response:
                raw = response.read()
        except urllib.error.HTTPError as e:
            detail = e.read(300).decode("utf-8", "replace")
            raise BdpError("HTTP %s：%s" % (e.code, detail)) from e
        except Exception as e:
            raise BdpError("网络请求失败：%s" % e) from e
        try:
            obj = json.loads(raw.decode("utf-8"))
        except Exception as e:
            raise BdpError("网盘返回不是合法 JSON") from e
        if not isinstance(obj, dict):
            raise BdpError("网盘返回结构异常")
        return obj

    def _json(self, url, method="GET", form=None):
        body = None if form is None else urllib.parse.urlencode(form)
        return self._request_func(url, method=method, body=body, headers=self._headers(), timeout=30)

    def get_bdstoken(self, force=False):
        if not force and self._bdstoken and _now_ms() < self._bdstoken_expiry:
            return self._bdstoken
        fields = urllib.parse.quote(json.dumps(["bdstoken", "token", "uk", "isdocuser", "servertime"], separators=(",", ":")))
        data = self._json(PAN_BASE + "/api/gettemplatevariable?clienttype=0&app_id=%s&web=1&fields=%s" % (APP_ID, fields))
        token = _s((data.get("result") or {}).get("bdstoken"))
        if not token:
            raise BdpError("无法获取 bdstoken：Web 会话未认证，请检查 BDUSS/STOKEN")
        self._bdstoken = token
        self._bdstoken_expiry = _now_ms() + 10 * 60 * 1000
        return token

    def _cache_path(self, key):
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        return self.cache_dir / ("group-cache-%s.json" % hashlib.sha1(key.encode("utf-8")).hexdigest())

    def _cache_get(self, key):
        with self._cache_lock:
            entry = self._cache.get(key)
            if entry and _now_ms() - entry["at"] <= entry["ttl"]:
                return entry["value"]
            self._cache.pop(key, None)
        try:
            entry = json.loads(self._cache_path(key).read_text(encoding="utf-8"))
            if _now_ms() - int(entry["at"]) <= int(entry["ttl"]):
                with self._cache_lock:
                    self._cache[key] = entry
                return entry["value"]
            self._cache_path(key).unlink(missing_ok=True)
        except Exception:
            pass
        return None

    def _cache_set(self, key, value, ttl):
        entry = {"at": _now_ms(), "ttl": int(ttl), "value": value}
        with self._cache_lock:
            self._cache[key] = entry
        try:
            path = self._cache_path(key)
            temp = path.with_suffix(".tmp")
            temp.write_text(json.dumps(entry, ensure_ascii=False), encoding="utf-8")
            os.replace(temp, path)
        except Exception:
            pass

    def list_groups(self):
        token = self.get_bdstoken()
        data = self._json(PAN_BASE + "/mbox/group/list?clienttype=0&app_id=%s&web=1&bdstoken=%s" % (APP_ID, urllib.parse.quote(token)))
        if data.get("errno") != 0:
            raise BdpError("API 返回错误: errno=%s" % data.get("errno"), data.get("errno"))
        return [{"gid": _s(g.get("gid")), "name": g.get("name") or "", "gnum": _s(g.get("gnum")),
                 "description": g.get("gdesc") or "", "type": _s(g.get("type")), "created": g.get("ctime")}
                for g in (data.get("records") or [])]

    def list_shares(self, gid, cache=True):
        gid = safe_token(gid, "gid")
        key = "shares:" + gid
        if cache:
            hit = self._cache_get(key)
            if hit is not None:
                return hit
        token = self.get_bdstoken()
        shares, seen_msg, cursor = [], set(), ""
        for _page in range(MAX_LIST_SHARE_PAGES):
            url = (PAN_BASE + "/mbox/group/listshare?clienttype=0&app_id=%s&web=1&type=2&gid=%s&limit=50&desc=1%s&bdstoken=%s" %
                   (APP_ID, urllib.parse.quote(gid), ("&last_msg_time=" + urllib.parse.quote(cursor)) if cursor else "", urllib.parse.quote(token)))
            data = self._json(url, method="POST", form={})
            if data.get("errno") != 0:
                raise BdpError("API 返回错误: errno=%s" % data.get("errno"), data.get("errno"))
            added = 0
            for msg in ((data.get("records") or {}).get("msg_list") or []):
                mid = _s(msg.get("msg_id"))
                if mid in seen_msg:
                    continue
                seen_msg.add(mid)
                added += 1
                for f in msg.get("file_list") or []:
                    shares.append({"msgId": mid, "fromUk": _s(msg.get("uk")), "fromUser": msg.get("uname") or "",
                                   "name": safe_decode(f.get("path") or f.get("server_filename") or ""),
                                   "fsId": _s(f.get("fs_id")), "isDir": _s(f.get("isdir")) == "1",
                                   "size": _int(f.get("size"))})
            if _int(data.get("has_more")) != 1 or added == 0:
                break
            cursor = _s(data.get("last_msg_time"))
            if not cursor:
                break
        if cache:
            self._cache_set(key, shares, SHARE_CACHE_TTL_MS)
        return shares

    @staticmethod
    def _map_file(f, parent_fs_id, from_uk, msg_id):
        return {"name": f.get("server_filename") or "", "path": safe_decode(f.get("path") or ""),
                "isDir": f.get("isdir") in (1, "1"), "size": _int(f.get("size")), "fsId": _s(f.get("fs_id")),
                "md5": f.get("md5") or "", "category": _int(f.get("category")), "ctime": _s(f.get("server_ctime")),
                "mtime": _s(f.get("server_mtime")), "parentFsId": parent_fs_id, "fromUk": from_uk, "msgId": msg_id}

    def _share_info_raw(self, gid, fs_id, from_uk, msg_id, page, page_size):
        token = self.get_bdstoken()
        params = {"type": "2", "from_uk": safe_token(from_uk, "from_uk"), "msg_id": safe_token(msg_id, "msg_id"),
                  "to_uk": "0", "num": str(page_size), "page": str(page), "fs_id": _s(fs_id), "gid": safe_token(gid, "gid"),
                  "clienttype": "0", "app_id": APP_ID, "web": "1", "bdstoken": token}
        data = self._json(PAN_BASE + "/mbox/msg/shareinfo?" + urllib.parse.urlencode(params), method="POST", form={})
        if data.get("errno") != 0:
            raise BdpError("API 返回错误: errno=%s" % data.get("errno"), data.get("errno"))
        records = data.get("records") if isinstance(data.get("records"), list) else []
        if any(_s(r.get("fs_id")) == _s(fs_id) for r in records):
            raise BdpError("shareinfo 被限流（self-echo）", -3, throttled=True)
        return data

    def _share_info_retry(self, gid, fs_id, from_uk, msg_id, page, page_size, budget=None, throttle=None):
        if budget is not None:
            if budget["remaining"] <= 0:
                raise BdpError("shareinfo 请求预算已耗尽", -3)
            budget["remaining"] -= 1
        attempts = 0
        while True:
            try:
                data = self._share_info_raw(gid, fs_id, from_uk, msg_id, page, page_size)
                if throttle is not None:
                    throttle["consecutive"] = 0
                return data
            except Exception as exc:
                throttled = isinstance(exc, BdpError) and exc.throttled
                network = not isinstance(exc, BdpError) or exc.errno is None
                if not throttled and not network:
                    raise
                if throttled and throttle is not None:
                    throttle["consecutive"] = throttle.get("consecutive", 0) + 1
                    throttle["total"] = throttle.get("total", 0) + 1
                max_retries = 0 if throttled and throttle and (throttle["consecutive"] >= 3 or throttle.get("total", 0) >= 5) else 2
                if attempts >= max_retries:
                    raise
                attempts += 1
                time.sleep(2 * attempts)

    def _resolve_source(self, gid, fs_id, from_uk="", msg_id="", cache=True):
        if from_uk:
            safe_token(from_uk, "from_uk")
        if msg_id:
            safe_token(msg_id, "msg_id")
        if not from_uk or not msg_id:
            match = next((s for s in self.list_shares(gid, cache) if _s(s.get("fsId")) == _s(fs_id)), None)
            if not match:
                raise BdpError("无法确定 fsId %s（不是顶层分享），请提供 from_uk 与 msg_id" % fs_id)
            from_uk, msg_id = match.get("fromUk") or "", match.get("msgId") or ""
        return _s(from_uk), _s(msg_id)

    def list_files(self, gid, fs_id, page=1, page_size=50, from_uk="", msg_id="", parent_fs_id="", cache=True):
        gid = safe_token(gid, "gid")
        page = min(max(1, _int(page, 1)), 100000)
        page_size = min(max(1, _int(page_size, 50)), MAX_PAGE_SIZE)
        from_uk, msg_id = self._resolve_source(gid, fs_id, from_uk, msg_id, cache)
        attempts = list(dict.fromkeys(n for n in (page_size, 50, 20, 10) if n <= page_size))
        last_error = None
        for size in attempts:
            try:
                data = self._share_info_retry(gid, fs_id, from_uk, msg_id, page, size)
                records = data.get("records") if isinstance(data.get("records"), list) else []
                files = [self._map_file(f, _s(fs_id), from_uk, msg_id) for f in records]
                has_more = _int(data.get("has_more")) == 1
                return {"files": files, "hasMore": has_more, "nextPage": page + 1 if has_more else None,
                        "page": page, "pageSize": size, "fromUk": from_uk, "msgId": msg_id, "fallback": None}
            except BdpError as exc:
                if exc.errno == -3:
                    last_error = exc
                    continue
                if exc.errno == 2131:
                    shares = self.list_shares(gid, cache)
                    match = next((s for s in shares if _s(s.get("fsId")) == _s(fs_id)), None)
                    if match:
                        return self.list_files(gid, fs_id, page, size, match.get("fromUk"), match.get("msgId"), parent_fs_id, cache)
                raise
        if parent_fs_id:
            data = self._share_info_retry(gid, parent_fs_id, from_uk, msg_id, 1, 50)
            files = [self._map_file(f, _s(parent_fs_id), from_uk, msg_id) for f in (data.get("records") or [])]
            has_more = _int(data.get("has_more")) == 1
            return {"files": files, "hasMore": has_more, "nextPage": 2 if has_more else None,
                    "page": 1, "pageSize": 50, "fromUk": from_uk, "msgId": msg_id,
                    "fallback": {"reason": "errno=-3", "requestedFsId": _s(fs_id), "resolvedFsId": _s(parent_fs_id), "level": "parent"}}
        match = next((s for s in self.list_shares(gid, cache) if _s(s.get("fsId")) == _s(fs_id)), None)
        if match:
            item = {"name": match.get("name") or "", "path": match.get("name") or "", "isDir": bool(match.get("isDir")),
                    "size": match.get("size") or 0, "fsId": _s(fs_id), "md5": "", "category": 0, "ctime": "", "mtime": "",
                    "parentFsId": "", "fromUk": match.get("fromUk") or "", "msgId": match.get("msgId") or ""}
            return {"files": [item], "hasMore": False, "nextPage": None, "page": 1, "pageSize": 50,
                    "fromUk": from_uk, "msgId": msg_id,
                    "fallback": {"reason": "errno=-3", "requestedFsId": _s(fs_id), "resolvedFsId": _s(fs_id), "level": "group-shares"}}
        raise last_error or BdpError("shareinfo 请求失败", -3)

    def fetch_dir(self, gid, fs_id, from_uk, msg_id, max_pages=50, cache=True, budget=None, throttle=None):
        key = "dir:%s:%s:%s:%s" % (gid, fs_id, from_uk, msg_id)
        if cache:
            hit = self._cache_get(key)
            if hit is not None:
                out = dict(hit)
                out["cached"] = True
                return out
        files, seen, has_more, pages = [], set(), False, 0
        for page in range(1, max_pages + 1):
            data = self._share_info_retry(gid, fs_id, from_uk, msg_id, page, MAX_PAGE_SIZE, budget, throttle)
            records = data.get("records") if isinstance(data.get("records"), list) else []
            for f in records:
                fs = _s(f.get("fs_id"))
                if fs in seen:
                    continue
                seen.add(fs)
                files.append(self._map_file(f, _s(fs_id), from_uk, msg_id))
            has_more = _int(data.get("has_more")) == 1
            pages = page
            if not has_more or not records:
                break
        result = {"files": files, "hasMore": has_more, "pages": pages, "truncated": pages >= max_pages}
        if cache:
            self._cache_set(key, result, EMPTY_DIR_CACHE_TTL_MS if not files else DIR_CACHE_TTL_MS)
        result["cached"] = False
        return result

    def search_files(self, gid, keyword, limit=50, page=1, concurrency=4, unique=True, fetch_all=False,
                     depth=1, max_pages=50, cache=True, max_requests=DEFAULT_MAX_REQUESTS,
                     timeout_ms=0, exact=False, any_word=False, progress=None):
        gid = safe_token(gid, "gid")
        mode = "exact" if exact else ("any" if any_word else "all")
        limit, page = max(1, _int(limit, 50)), min(max(1, _int(page, 1)), 100000)
        concurrency = min(max(1, _int(concurrency, 4)), 8)
        depth = min(max(1, _int(depth, 1)), 5)
        max_pages = min(max(1, _int(max_pages, 50)), 200)
        max_requests = min(max(1, _int(max_requests, DEFAULT_MAX_REQUESTS)), 2000)
        start_idx = (page - 1) * limit
        stop_at = float("inf") if fetch_all else start_idx + limit + 1
        budget, throttle = {"remaining": max_requests}, {"consecutive": 0, "total": 0}
        shares = self.list_shares(gid, cache)
        total_shares = len(shares)
        seen, results, failed_dirs = set(), [], []
        scanned = failed = throttled_shares = cached_dirs = 0
        finished = timed_out = False
        stopped_reason = None
        deadline = time.monotonic() + timeout_ms / 1000 if timeout_ms > 0 else None
        state_lock = threading.RLock()

        def push(item):
            nonlocal finished, stopped_reason
            with state_lock:
                if finished:
                    return
                key = _s(item.get("fsId")) if unique else _s(item.get("fsId")) + "|" + _s(item.get("msgId"))
                if unique and key in seen:
                    return
                seen.add(key)
                results.append(item)
                if len(results) >= stop_at:
                    finished = True
                    stopped_reason = stopped_reason or "page-limit"

        for share in shares:
            if finished:
                break
            if not share.get("isDir"):
                scanned += 1
            if matches_name(keyword, share.get("name"), mode):
                push({"name": share.get("name") or "", "path": share.get("name") or "", "isDir": bool(share.get("isDir")),
                      "size": share.get("size") or 0, "fsId": share.get("fsId") or "", "md5": "", "category": 0,
                      "ctime": "", "mtime": "", "parentFsId": "", "fromUk": share.get("fromUk") or "",
                      "msgId": share.get("msgId") or "", "fromUser": share.get("fromUser") or "", "group": gid})

        queue = [{"fsId": s.get("fsId"), "name": s.get("name"), "fromUk": s.get("fromUk"), "msgId": s.get("msgId")}
                 for s in shares if s.get("isDir")]

        def snapshot(running):
            return {"results": list(results), "page": page, "pageSize": limit, "total": None, "complete": False,
                    "partial": True, "running": running, "timedOut": False, "stoppedReason": stopped_reason,
                    "scannedShares": scanned, "totalShares": total_shares, "failedShares": failed,
                    "throttledShares": throttled_shares, "cachedDirs": cached_dirs,
                    "budgetUsed": max_requests - budget["remaining"], "depth": depth, "maxPages": max_pages}

        for level in range(1, depth + 1):
            if not queue or finished:
                break
            if deadline and time.monotonic() >= deadline:
                timed_out, finished, stopped_reason = True, True, stopped_reason or "timeout"
                break
            current, queue = queue, []
            for offset in range(0, len(current), concurrency):
                if finished or (deadline and time.monotonic() >= deadline):
                    if deadline and time.monotonic() >= deadline:
                        timed_out, finished, stopped_reason = True, True, stopped_reason or "timeout"
                    break
                batch = current[offset:offset + concurrency]

                def scan(share):
                    nonlocal scanned, failed, throttled_shares, cached_dirs, stopped_reason
                    with state_lock:
                        scanned += 1
                        if budget["remaining"] <= 0:
                            failed += 1
                            stopped_reason = stopped_reason or "budget"
                            return [], []
                    try:
                        out = self.fetch_dir(gid, share.get("fsId"), share.get("fromUk"), share.get("msgId"),
                                             max_pages, cache, budget, throttle)
                        if out.get("cached"):
                            cached_dirs += 1
                        files = out.get("files") or []
                        return [f for f in files if matches_name(keyword, f.get("name"), mode)], [f for f in files if f.get("isDir")]
                    except Exception as exc:
                        with state_lock:
                            failed += 1
                            if isinstance(exc, BdpError) and exc.throttled:
                                throttled_shares += 1
                            failed_dirs.append({"fsId": share.get("fsId"), "name": share.get("name") or "",
                                                "errno": exc.errno if isinstance(exc, BdpError) else "?", "message": str(exc)})
                        return [], []

                with ThreadPoolExecutor(max_workers=min(concurrency, len(batch))) as pool:
                    batch_results = list(pool.map(scan, batch))
                for found, subdirs in batch_results:
                    if finished:
                        break
                    for f in found:
                        f["group"] = gid
                        push(f)
                    if level < depth and not finished:
                        queue.extend({"fsId": d.get("fsId"), "name": d.get("name"), "fromUk": d.get("fromUk"), "msgId": d.get("msgId")} for d in subdirs)
                if throttle.get("consecutive", 0) > 0:
                    time.sleep(0.3)
                if throttle.get("consecutive", 0) >= 3:
                    throttled_shares = max(throttled_shares, 3)
                    finished, stopped_reason = True, stopped_reason or "throttled"
                    break
                if progress:
                    progress(snapshot(True))

        if deadline and time.monotonic() >= deadline and not finished:
            timed_out, finished = True, True
        if timed_out:
            stopped_reason = stopped_reason or "timeout"
        scan_done = not finished and not timed_out
        complete = scan_done and failed == 0
        has_more = not fetch_all and len(results) > start_idx + limit
        page_slice = results if fetch_all else results[start_idx:start_idx + limit]
        if not stopped_reason:
            stopped_reason = "complete" if complete else "stopped"
        out = {"results": page_slice, "page": page, "pageSize": limit, "returned": len(page_slice), "total": None,
               "hasMore": has_more, "nextPage": page + 1 if has_more else None, "unique": unique, "complete": complete,
               "partial": not complete, "timedOut": timed_out, "stoppedReason": stopped_reason,
               "throttled": throttle.get("consecutive", 0) >= 3, "failedDirs": failed_dirs[:50] if failed else [],
               "scannedShares": scanned, "totalShares": total_shares, "failedShares": failed,
               "throttledShares": throttled_shares, "cachedDirs": cached_dirs,
               "budgetUsed": max_requests - budget["remaining"], "depth": depth, "maxPages": max_pages}
        if progress:
            final = dict(out)
            final["results"] = results
            final["running"] = False
            progress(final)
        return out

    def get_share_dlink(self, gid, fs_id, from_uk="", msg_id="", cache=True):
        gid = safe_token(gid, "gid")
        from_uk, msg_id = self._resolve_source(gid, fs_id, from_uk, msg_id, cache)
        token = self.get_bdstoken()
        url = PAN_BASE + "/api/sharedownload?sign=&timestamp=&clienttype=0&app_id=%s&web=1&bdstoken=%s" % (APP_ID, urllib.parse.quote(token))
        data = self._json(url, method="POST", form={"uk": from_uk, "product": "mbox", "encrypt": "0", "primaryid": msg_id,
                                                    "fid_list": json.dumps([_s(fs_id)]), "extra": json.dumps({"type": "group", "gid": gid}, separators=(",", ":"))})
        if data.get("errno") != 0:
            raise BdpError("API 返回错误: errno=%s" % data.get("errno"), data.get("errno"))
        items = data.get("list") or []
        if not items:
            raise BdpError("未能获取 fsId %s 的文件信息" % fs_id)
        item = items[0]
        result = {"dlink": item.get("dlink") or "", "name": item.get("server_filename") or "", "size": _int(item.get("size")),
                  "isDir": item.get("isdir") in (1, "1"), "md5": item.get("md5") or "", "path": safe_decode(item.get("path") or ""),
                  "fsId": _s(item.get("fs_id")), "fromUk": from_uk, "msgId": msg_id}
        if result["isDir"]:
            raise BdpError("fsId %s 是目录，sharedownload 只支持单文件" % fs_id)
        if not result["dlink"]:
            raise BdpError("未能获取下载链接（分享可能已失效或禁止下载）")
        return result

    def download_file(self, gid, fs_id, out_dir, from_uk="", msg_id="", filename="", force=False, timeout_sec=3600):
        info = self.get_share_dlink(gid, fs_id, from_uk, msg_id)
        out_dir = Path(out_dir)
        out_dir.mkdir(parents=True, exist_ok=True)
        name = safe_download_name(filename or info.get("name"), "fs_" + _s(info.get("fsId")))
        target = out_dir / name
        if target.is_file() and not force:
            raise BdpError("目标文件已存在，已拒绝覆盖: %s" % target)
        part = out_dir / (name + ".part")
        part.unlink(missing_ok=True)
        request = urllib.request.Request(info["dlink"], headers=self._headers(ua="pan.baidu.com"))
        try:
            with urllib.request.urlopen(request, timeout=60) as response, open(part, "wb") as output:
                started = time.monotonic()
                while True:
                    if time.monotonic() - started > timeout_sec:
                        raise BdpError("下载超时")
                    chunk = response.read(256 * 1024)
                    if not chunk:
                        break
                    output.write(chunk)
            size = part.stat().st_size
            if size <= 0:
                raise BdpError("下载失败（0 字节）")
            if info.get("size", 0) <= 0:
                raise BdpError("接口没有给出文件大小，无法确认下载内容")
            if size != info["size"]:
                raise BdpError("下载大小不匹配：实际 %d 字节，预期 %d 字节" % (size, info["size"]))
            target.unlink(missing_ok=True)
            os.replace(part, target)
            return {"ok": True, "path": str(target), "name": name, "size": size,
                    "fromUk": info["fromUk"], "msgId": info["msgId"]}
        except urllib.error.HTTPError as e:
            part.unlink(missing_ok=True)
            raise BdpError("下载失败：HTTP %s" % e.code) from e
        except Exception:
            part.unlink(missing_ok=True)
            raise


def _parse_args(args):
    positional, flags = [], {}
    key_map = {"page-size": "pageSize", "from-uk": "fromUk", "msg-id": "msgId", "parent-fs-id": "parentFsId",
               "max-pages": "maxPages", "max-requests": "maxRequests", "json-file": "jsonFile", "any-word": "anyWord",
               "all-results": "allResults", "no-cache": "noCache"}
    value_flags = {"page", "pageSize", "fromUk", "msgId", "parentFsId", "limit", "depth", "concurrency", "maxPages",
                   "maxRequests", "timeout", "jsonFile", "output", "o", "filename"}
    i = 0
    while i < len(args):
        arg = _s(args[i])
        if arg == "-o":
            flags["o"] = _s(args[i + 1]); i += 2; continue
        if not arg.startswith("--"):
            positional.append(arg); i += 1; continue
        key_value = arg[2:]
        if "=" in key_value:
            key, value = key_value.split("=", 1)
        else:
            key = key_value
            if key in value_flags or key_map.get(key) in value_flags:
                i += 1
                if i >= len(args):
                    raise ValueError("参数 --%s 缺少取值" % key)
                value = _s(args[i])
            else:
                value = True
        flags[key_map.get(key, key)] = value
        i += 1
    return positional, flags


def cli(args, config_dir=None, request_func=None):
    """模拟原 run_bdp 的进程边界，返回 (退出码, stdout)。不向输出写凭据。"""
    config_dir = config_dir or os.environ.get("BDP_CONFIG_DIR")
    if not config_dir:
        return 127, json.dumps({"ok": False, "error": "BDP_CONFIG_DIR 未配置"}, ensure_ascii=False)
    client = BdpClient(config_dir, request_func=request_func)
    json_file = None
    try:
        pos, flags = _parse_args(list(args))
        command = pos.pop(0) if pos else ""
        json_file = flags.get("jsonFile")
        if command == "login":
            result = client.login(flags.get("bduss", ""), flags.get("stoken", ""))
        elif command == "groups":
            result = client.list_groups()
        elif command == "gshares":
            result = client.list_shares(pos[0], cache=flags.get("noCache") is not True)
        elif command == "gls":
            result = client.list_files(pos[0], pos[1], flags.get("page", 1), flags.get("pageSize", 50),
                                       flags.get("fromUk", ""), flags.get("msgId", ""), flags.get("parentFsId", ""),
                                       cache=flags.get("noCache") is not True)
        elif command == "gsearch":
            def progress(payload):
                if json_file:
                    path = Path(json_file)
                    path.parent.mkdir(parents=True, exist_ok=True)
                    temp = path.with_suffix(path.suffix + ".tmp")
                    temp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
                    os.replace(temp, path)
            result = client.search_files(pos[0], pos[1], limit=_int(flags.get("limit"), 50), page=_int(flags.get("page"), 1),
                                         concurrency=_int(flags.get("concurrency"), 4), unique=flags.get("unique") is not False,
                                         fetch_all=flags.get("all") is True or flags.get("allResults") is True,
                                         depth=_int(flags.get("depth"), 1), max_pages=_int(flags.get("maxPages"), 50),
                                         cache=flags.get("noCache") is not True, max_requests=_int(flags.get("maxRequests"), DEFAULT_MAX_REQUESTS),
                                         timeout_ms=int(float(flags.get("timeout", 0)) * 1000), exact=flags.get("exact") is True,
                                         any_word=flags.get("anyWord") is True, progress=progress if json_file else None)
        elif command == "gdownload":
            result = client.download_file(pos[0], pos[1], flags.get("o") or flags.get("output") or os.getcwd(),
                                          flags.get("fromUk", ""), flags.get("msgId", ""), flags.get("filename", ""),
                                          force=flags.get("force") is True)
        else:
            return 2, "不支持的 Android bdp 子命令：%s" % command
        output = json.dumps(result, ensure_ascii=False)
        if json_file and command != "gsearch":
            path = Path(json_file); path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(output, encoding="utf-8")
        return 0, output
    except Exception as exc:
        output = json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False)
        if json_file:
            try:
                Path(json_file).write_text(output, encoding="utf-8")
            except Exception:
                pass
        return 1, output


def bdp_json(args, config_dir=None, timeout=45):
    code, text = cli(args, config_dir)
    try:
        return json.loads(text), ""
    except Exception:
        return None, text[-300:]


def crawl(rows, config_dir=None, concurrency=8, max_pages=30):
    """替代 yd_crawl_worker.js；输出沿用 yd_catalog 的 (row, files, error)。"""
    client = BdpClient(config_dir or os.environ.get("BDP_CONFIG_DIR"))

    def one(row):
        try:
            out = client.fetch_dir(str(row["gid"]), str(row["fs_id"]), str(row.get("from_uk") or ""),
                                   str(row.get("msg_id") or ""), max_pages=max_pages, cache=True)
            return row, out.get("files") or [], ""
        except Exception as exc:
            return row, [], str(exc)

    with ThreadPoolExecutor(max_workers=max(1, min(int(concurrency or 8), 8))) as pool:
        return list(pool.map(one, rows))
