# -*- coding: utf-8 -*-
"""CloudDisc 内置播放器的本地准备与 Range 流式读取。

只接收一期搜索结果或当前曲库文件；上游直链保存在短期内存会话中，不返回给 UI。
不改变搜索、下载、落盘与 DSH 路由行为，也不识别或拦截会员提示音频。
"""
from __future__ import annotations

import json
import os
import re
import threading
import time
import uuid
import urllib.error
import urllib.request
from pathlib import Path

SESSIONS = {}
SESSION_LOCK = threading.Lock()
SESSION_TTL = 30 * 60
MIME = {
    ".mp3": "audio/mpeg", ".flac": "audio/flac", ".wav": "audio/x-wav",
    ".m4a": "audio/mp4", ".aac": "audio/aac", ".ogg": "audio/ogg",
    ".opus": "audio/ogg", ".wma": "audio/x-ms-wma",
}


def audio_mime(name, fallback="application/octet-stream"):
    return MIME.get(Path(str(name or "")).suffix.lower(), fallback)


def _title(item):
    name = str(item.get("name") or "未知音频").strip()
    return re.sub(r"\.(mp3|flac|wav|m4a|aac|ogg|opus|wma)$", "", name, flags=re.I)


def _public(item, token, kind, fmt=""):
    return {
        "ok": True, "token": token, "url": "/api/play/stream?token=" + token,
        "name": _title(item), "artist": str(item.get("artist") or ""),
        "format": str(fmt or Path(str(item.get("name") or "")).suffix.lstrip(".")).lower(),
        "kind": kind, "expiresIn": SESSION_TTL,
    }


def _save(item, descriptor):
    now = time.time()
    token = uuid.uuid4().hex + uuid.uuid4().hex
    with SESSION_LOCK:
        for key in [k for k, v in SESSIONS.items() if v.get("expires", 0) < now]:
            SESSIONS.pop(key, None)
        SESSIONS[token] = dict(descriptor, item=dict(item), created=now, expires=now + SESSION_TTL)
    return token


def get_session(token):
    with SESSION_LOCK:
        item = SESSIONS.get(str(token or ""))
        if not item:
            return None
        if item.get("expires", 0) < time.time():
            SESSIONS.pop(str(token or ""), None)
            return None
        item["expires"] = time.time() + SESSION_TTL
        return item


def _external_module(api, route):
    if not route:
        raise RuntimeError("外部播放条目缺少 downloadRoute")
    if api.yd_sources is None:
        raise RuntimeError("音源注册表不可用")
    entry = api.yd_sources.get(route)
    if not entry:
        raise RuntimeError("音源不存在：" + route)
    if not entry.get("enabled", True):
        raise RuntimeError("音源已停用：" + route)
    mod = next((item.get("module") for item in api.yd_sources.snapshot()
                if item.get("id") == route), None)
    if mod is None or not callable(getattr(mod, "get_url", None)):
        raise RuntimeError("音源未提供播放取链能力：" + route)
    return mod


def _playback_quality(item):
    if item.get("format"):
        return str(item.get("format")), str(item.get("bitrate") or "")
    choices = [m for m in (item.get("minfo") or []) if isinstance(m, dict)]
    mp3 = [m for m in choices if str(m.get("format") or "").lower() == "mp3"]
    for m in mp3:
        if str(m.get("bitrate") or "") == "320":
            return "mp3", "320"
    if mp3:
        best = max(mp3, key=lambda m: int(str(m.get("bitrate") or "0")) if str(m.get("bitrate") or "0").isdigit() else 0)
        return "mp3", str(best.get("bitrate") or "128")
    if choices:
        return str(choices[0].get("format") or "mp3"), str(choices[0].get("bitrate") or "")
    return "mp3", "128"


def _playback_qualities(item):
    """按原音质优先排列候选；上游错发加密格式时可回退到可播放 MP3。"""
    candidates = []
    seen = set()

    def add(fmt, bitrate):
        pair = (str(fmt or "mp3").lower(), str(bitrate or ""))
        if pair not in seen:
            seen.add(pair)
            candidates.append(pair)

    add(*_playback_quality(item))
    choices = [m for m in (item.get("minfo") or []) if isinstance(m, dict)]
    mp3 = [m for m in choices if str(m.get("format") or "").lower() == "mp3"]
    mp3.sort(key=lambda m: int(str(m.get("bitrate") or "0")) if str(m.get("bitrate") or "0").isdigit() else 0, reverse=True)
    for media in mp3:
        add("mp3", media.get("bitrate") or "128")
    add("mp3", "320")
    add("mp3", "128")
    return candidates


def _sniff_audio_format(header):
    """只识别封装/文件头，不判断歌曲内容，也不拦截会员提示音频。"""
    data = bytes(header or b"")
    if data.startswith(b"ID3"):
        return "mp3"
    if data.startswith(b"fLaC"):
        return "flac"
    if data.startswith(b"OggS"):
        return "ogg"
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WAVE":
        return "wav"
    if len(data) >= 12 and data[4:8] == b"ftyp":
        return "m4a"
    if data.startswith(bytes.fromhex("3026b2758e66cf11a6d900aa0062ce6c")):
        return "wma"
    if len(data) >= 2 and data[0] == 0xFF and (data[1] & 0xF0) == 0xF0:
        # ADTS 的 layer 位为 00；MP3 帧的 layer 位不能为 00。
        return "aac" if (data[1] & 0x06) == 0 else "mp3"
    return ""


def _probe_remote_format(remote_url, headers):
    request_headers = dict(headers or {})
    request_headers["Range"] = "bytes=0-4095"
    request_headers.setdefault("Accept", "*/*")
    request = urllib.request.Request(remote_url, headers=request_headers, method="GET")
    with urllib.request.urlopen(request, timeout=45) as response:
        return _sniff_audio_format(response.read(4096))


def _personal_url(api, path):
    errors = []
    for args in (["locate", path], ["locate", "--pan", path]):
        try:
            output = api.run_core(args, timeout=75)
            urls = re.findall(r"https?://[^\s\"'<>]+", output or "")
            if urls:
                return urls[-1].rstrip("),;]")
            errors.append("未返回直链")
        except Exception as exc:
            errors.append(str(exc)[-180:])
    raise RuntimeError("个人网盘播放取链失败：" + "；".join(errors))


def prepare(api, payload):
    item = payload.get("item") if isinstance(payload, dict) else None
    if not isinstance(item, dict):
        return {"ok": False, "errorCode": "BAD_REQUEST", "error": "缺少播放条目 item"}
    item = dict(item)
    origin = str(item.get("origin") or ("local" if item.get("path") and not item.get("downloadRoute") else "")).lower()
    try:
        if origin == "local":
            path = Path(str(item.get("path") or "")).resolve()
            root = Path(api.LIBRARY_DIR).resolve()
            if path != root and root not in path.parents:
                raise ValueError("只允许播放当前曲库目录内的音频")
            if not path.is_file() or path.stat().st_size <= 0:
                raise ValueError("音频文件不存在或为空")
            if path.suffix.lower() not in api.AUDIO_EXT:
                raise ValueError("暂不支持 %s 格式" % path.suffix.lower())
            item["name"] = path.name
            token = _save(item, {"kind": "local", "path": str(path), "format": path.suffix.lower().lstrip(".")})
            return _public(item, token, "local", path.suffix.lower().lstrip("."))

        if origin == "netdisk" or item.get("downloadRoute") == "netdisk":
            source = str(item.get("source") or ("group" if item.get("gid") else "personal"))
            if source == "group":
                import yd_netdisk_bdp
                client = yd_netdisk_bdp.BdpClient(api.GROUP_CONFIG)
                info = client.get_share_dlink(str(item.get("gid") or ""), str(item.get("fs_id") or ""),
                                              str(item.get("from_uk") or ""), str(item.get("msg_id") or ""))
                remote_url = info["dlink"]
                headers = client._headers(ua="pan.baidu.com")
            else:
                if not item.get("path"):
                    raise ValueError("个人网盘条目缺少 path")
                remote_url = _personal_url(api, str(item["path"]))
                headers = {
                    "User-Agent": "netdisk;P2SP;3.0.0.8;netdisk;11.12.3;ANG-AN00;android-android;10.0;JSbridge4.4.0;jointBridge;1.1.0;",
                    "Referer": "https://pan.baidu.com/",
                }
            token = _save(item, {"kind": "remote", "remoteUrl": remote_url, "headers": headers, "boundedRange": True,
                                 "format": Path(str(item.get("name") or "")).suffix.lower().lstrip(".")})
            return _public(item, token, "netdisk")

        route = str(item.get("downloadRoute") or item.get("origin") or "").strip().lower()
        mod = _external_module(api, route)
        songid = str(item.get("songid") or item.get("id") or "").strip()
        if not songid:
            raise ValueError("外部播放条目缺少 songid")
        headers = {"User-Agent": "CloudDisc-Android/2.6.2", "Accept": "*/*"}
        attempts = []
        for index, (fmt, bitrate) in enumerate(_playback_qualities(item)):
            try:
                info = mod.get_url(songid, fmt, bitrate, name=str(item.get("name") or ""),
                                   artist=str(item.get("artist") or ""), platform=str(item.get("platform") or ""))
                if not info.get("url"):
                    attempts.append("%s %s：未返回直链" % (fmt, bitrate))
                    continue
                # 上游标记可能与实际内容不符（例如请求 MP3 却返回 mflac），以文件头为准。
                actual_fmt = _probe_remote_format(str(info["url"]), headers)
                if not actual_fmt:
                    attempts.append("%s %s：返回 %s，不是可直接播放的音频" %
                                    (fmt, bitrate, str(info.get("format") or "未知格式")))
                    continue
                token = _save(item, {"kind": "remote", "remoteUrl": str(info["url"]), "headers": headers, "format": actual_fmt})
                result = _public(item, token, "online", actual_fmt)
                result["bitrate"] = str(info.get("bitrate") or bitrate)
                result["downgraded"] = index > 0 or bool(info.get("downgraded"))
                return result
            except Exception as exc:
                attempts.append("%s %s：%s" % (fmt, bitrate, str(exc)[-160:]))
        raise RuntimeError("线上音源未返回可直接播放的音频（已尝试 %s）；加密格式不做解码" %
                           ("、".join("%s %s" % pair for pair in _playback_qualities(item))))
    except Exception as exc:
        return {"ok": False, "errorCode": "PLAYBACK_PREPARE_FAILED", "error": str(exc)}


def parse_range(value, size):
    """解析单段 bytes Range；无效或越界返回 None，由调用方返回 416。"""
    match = re.fullmatch(r"bytes=(\d*)-(\d*)", str(value or "").strip())
    if not match or size < 0:
        return None
    first, last = match.groups()
    if not first and not last:
        return None
    if not first:
        length = int(last)
        if length <= 0:
            return None
        start = max(0, size - length)
        end = size - 1
    else:
        start = int(first)
        end = int(last) if last else size - 1
    if start >= size or end < start:
        return None
    return start, min(end, size - 1)


def _open_url(descriptor, range_header, method):
    headers = dict(descriptor.get("headers") or {})
    if range_header:
        headers["Range"] = range_header
    else:
        headers.pop("Range", None)
    headers.setdefault("Accept", "*/*")
    request = urllib.request.Request(descriptor["remoteUrl"], headers=headers, method=method)
    return urllib.request.urlopen(request, timeout=75)


def _remote_size(descriptor):
    if int(descriptor.get("totalSize") or 0) > 0:
        return int(descriptor["totalSize"])
    with _open_url(descriptor, "bytes=0-0", "GET") as probe:
        content_range = probe.headers.get("Content-Range") or ""
        match = re.search(r"/(\d+)$", content_range)
        if match:
            total = int(match.group(1))
        else:
            total = int(probe.headers.get("Content-Length") or 0)
    if total <= 0:
        raise RuntimeError("网盘音频未返回文件总长度")
    descriptor["totalSize"] = total
    return total


def open_remote(descriptor, range_header="", method="GET"):
    """打开上游流；百度 locate 直链需把开放式 Range 转为闭区间。

    浏览器常发 bytes=0-，部分百度直链会对此返回 403。先以 0-0 探得总长，
    再请求明确结束位置；HEAD 预检也改用同一探针，避免上游不支持 HEAD。
    """
    if descriptor.get("boundedRange"):
        if method == "HEAD":
            range_header = range_header if re.fullmatch(r"bytes=\d+-\d+", range_header or "") else "bytes=0-0"
            method = "GET"
        else:
            match = re.fullmatch(r"bytes=(\d*)-(\d*)", (range_header or "").strip())
            needs_size = not range_header or (match and (not match.group(1) or not match.group(2)))
            if needs_size:
                total = _remote_size(descriptor)
                if not match:
                    start, end = 0, total - 1
                elif not match.group(1):
                    length = int(match.group(2))
                    if length <= 0:
                        raise ValueError("无效的音频 Range")
                    start, end = max(0, total - length), total - 1
                else:
                    start, end = int(match.group(1)), total - 1
                if start >= total:
                    raise ValueError("音频 Range 超出文件长度")
                range_header = "bytes=%d-%d" % (start, min(end, total - 1))
        bounded = re.fullmatch(r"bytes=(\d+)-(\d+)", range_header or "")
        if bounded:
            # 百度 locate 链路对超大区间会断开或返回 403；512 KiB 已实测稳定。
            start = int(bounded.group(1))
            end = min(int(bounded.group(2)), start + 512 * 1024 - 1)
            range_header = "bytes=%d-%d" % (start, end)
    return _open_url(descriptor, range_header, method)
