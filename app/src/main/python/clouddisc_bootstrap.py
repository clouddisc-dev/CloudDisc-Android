# -*- coding: utf-8 -*-
"""CloudDisc Android 启动与平台适配。

对外仍由 yd_api.Handler 提供 127.0.0.1:18765；这里只替换 Windows 专属
路径、子进程创建参数、Node/bdp 与 curl 的实现，不重写路由响应。
"""
from __future__ import annotations

import json
import os
import re
import stat
import subprocess
import sys
import threading
import time
import urllib.request
from pathlib import Path

_SERVER = None
_SERVER_LOCK = threading.RLock()
_INIT_STARTED = False
_RUNTIME = {"dataDir": "", "libraryDir": "", "cacheDir": "", "nativeDir": "", "startedAt": 0}


def _tail(value, n=500):
    return str(value or "").strip()[-n:]


def _configure(data_dir, library_dir, cache_dir, native_dir):
    data = Path(data_dir).resolve()
    library = Path(library_dir).resolve()
    cache = Path(cache_dir).resolve()
    native = Path(native_dir).resolve()
    data.mkdir(parents=True, exist_ok=True)
    library.mkdir(parents=True, exist_ok=True)
    cache.mkdir(parents=True, exist_ok=True)
    # 原模块统一计算 <LOCALAPPDATA>/YunDieMusic，因此这里传其父目录。
    os.environ["LOCALAPPDATA"] = str(data.parent)
    os.environ["APPDATA"] = str(data)
    os.environ["HOME"] = str(data.parent)
    os.environ["TMPDIR"] = str(cache)
    os.environ["BDP_CONFIG_DIR"] = str(data / "bdp_config")
    os.environ["YD_UI"] = "1"
    os.environ["YD_UI_FILE"] = str(Path(__file__).resolve().parent / "yd_ui.html")
    os.environ["YD_HTTP_ACCESS_LOG"] = "0"
    os.environ.setdefault("YD_CATALOG_WORKERS", "4")
    os.environ["YD_SYNC_ENABLED"] = "0"
    os.environ["YD_SYNC_DISCOVERY"] = "0"
    os.environ["YD_LIBRARY_DIR"] = str(library)
    os.environ["YD_CORE"] = str(native / "libBaiduPCS-Go.so")
    os.environ["PYTHONIOENCODING"] = "utf-8"
    os.environ.pop("http_proxy", None)
    os.environ.pop("https_proxy", None)
    _RUNTIME.update({"dataDir": str(data), "libraryDir": str(library), "cacheDir": str(cache),
                     "nativeDir": str(native), "startedAt": time.time()})
    return data, library, cache, native


def _core_security(core):
    """启动时核验一次：PackageManager 的解包文件不能被当前应用修改。"""
    core_stat = core.stat()
    mode = stat.S_IMODE(core_stat.st_mode)
    uid = os.getuid()
    groups = set(os.getgroups() + [os.getgid()])
    writable = bool((core_stat.st_uid == uid and mode & stat.S_IWUSR)
                    or (core_stat.st_gid in groups and mode & stat.S_IWGRP)
                    or mode & stat.S_IWOTH)
    if writable:
        # 不对 apk_data_file 强行 chmod；任何可写状态都应明确失败，不能带病加载。
        raise RuntimeError("原生引擎当前应用可写，已停止启动")
    return {"mode": mode, "uid": core_stat.st_uid, "writable": False}


def _android_run_core(api, args, timeout=60):
    core = Path(os.environ["YD_CORE"])
    if not core.exists():
        raise FileNotFoundError("Android 个人网盘引擎缺失")
    env = api.core_env()
    env["HOME"] = os.environ["HOME"]
    try:
        proc = subprocess.run([str(core)] + [str(a) for a in args], capture_output=True, text=True,
                              encoding="utf-8", errors="replace", timeout=timeout,
                              env=env, cwd=os.environ["HOME"])
        return (proc.stdout or "") + (proc.stderr or "")
    except subprocess.TimeoutExpired as exc:
        def dec(v):
            return v.decode("utf-8", "replace") if isinstance(v, bytes) else str(v or "")
        raise RuntimeError("个人网盘命令超时（%ss）：%s" % (timeout, _tail(dec(exc.stdout) + dec(exc.stderr))))


def _android_group_fallback(api, payload, save_dir, name):
    try:
        import yd_netdisk_bdp
        client = yd_netdisk_bdp.BdpClient(api.GROUP_CONFIG)
        result = client.download_file(str(payload.get("gid")), str(payload.get("fs_id")), str(save_dir),
                                      str(payload.get("from_uk") or ""), str(payload.get("msg_id") or ""))
        target = Path(result["path"])
        return True, "直链兜底下载成功（%d 字节）" % result["size"], target
    except Exception as exc:
        return False, "直链兜底下载失败：%s" % _tail(exc), None


def _patch_platform(api, catalog, library):
    import yd_netdisk_bdp
    api.CORE = Path(os.environ["YD_CORE"])
    api.LIBRARY_DIR = Path(library)
    api.DEFAULT_SAVE = Path(_RUNTIME["dataDir"]) / "云碟下载"
    api.DEFAULT_SAVE.mkdir(parents=True, exist_ok=True)
    api.run_core = lambda args, timeout=60: _android_run_core(api, args, timeout)
    api.run_bdp = lambda args, timeout=90: yd_netdisk_bdp.cli(args, api.GROUP_CONFIG)
    api._group_dlink_fallback = lambda payload, save_dir, name: _android_group_fallback(api, payload, save_dir, name)
    if catalog is not None:
        catalog._bdp_json = lambda args, timeout=45: yd_netdisk_bdp.bdp_json(args, catalog.GROUP_CONFIG, timeout)
        catalog._crawl_worker = lambda rows, concurrency=None, timeout=240: yd_netdisk_bdp.crawl(
            rows, catalog.GROUP_CONFIG, concurrency or catalog.WORKERS, catalog.MAX_PAGES_PER_DIR)


def _initialize_async(api, catalog):
    def initialize():
        engine_report = {"path": os.environ.get("YD_CORE", ""), "exists": Path(os.environ.get("YD_CORE", "")).exists()}
        try:
            output = api.run_core(["--version"], timeout=15)
            engine_report.update({"ok": "v4.0.2" in output, "versionOutput": _tail(output, 200)})
        except Exception as exc:
            engine_report.update({"ok": False, "error": str(exc)})
        try:
            (api.DATA_DIR / "android_engine.json").write_text(json.dumps(engine_report, ensure_ascii=False, indent=2), encoding="utf-8")
        except Exception:
            pass
        try:
            api.repair_core_stoken()
        except Exception as exc:
            api.log("修复 core stoken 异常：" + str(exc))
        # 启动阶段不做群健康检查、全群遍历或索引；首次群搜索/手动刷新时再按需建立。
    threading.Thread(target=initialize, name="clouddisc-init", daemon=True).start()


def start(data_dir, library_dir, cache_dir, native_dir):
    """由 CloudDiscService 的单线程 executor 调用，阻塞到 stop()。"""
    global _SERVER, _INIT_STARTED
    with _SERVER_LOCK:
        if _SERVER is not None:
            return {"ok": True, "alreadyRunning": True, "port": 18765}
        data, library, cache, native = _configure(data_dir, library_dir, cache_dir, native_dir)
        import yd_api
        import yd_catalog
        _patch_platform(yd_api, yd_catalog, library)
        import sqlite3
        import ssl
        # 引擎由 Python 作为独立进程执行，不走 Java System.load/DCL。
        # nativeLibraryDir 文件通常由 system 所有；SELinux 之外再按 UID/GID/权限位核验。
        core_security = _core_security(Path(os.environ["YD_CORE"]))
        runtime_report = {"python": sys.version, "sqlite": sqlite3.sqlite_version, "openssl": ssl.OPENSSL_VERSION,
                          "uiFile": Path(os.environ["YD_UI_FILE"]).exists(), "syncEnabled": False,
                          "dataDir": str(data), "libraryDir": str(library), "coreFile": os.environ["YD_CORE"],
                          "coreFileMode": core_security["mode"], "coreFileUid": core_security["uid"],
                          "coreWritableByApp": core_security["writable"]}
        (data / "android_runtime.json").write_text(json.dumps(runtime_report, ensure_ascii=False, indent=2), encoding="utf-8")
        try:
            server = yd_api.ThreadingHTTPServer((yd_api.HOST, yd_api.PORT), yd_api.Handler)
        except OSError as exc:
            yd_api.log("端口 %s 被占用或无法监听：%s" % (yd_api.PORT, exc))
            raise
        server.daemon_threads = True
        _SERVER = server
        _INIT_STARTED = False
        yd_api.log("===== CloudDisc Android 启动 v%s port=%s =====" % (yd_api.VERSION, yd_api.PORT))
    if not _INIT_STARTED:
        _INIT_STARTED = True
        _initialize_async(yd_api, yd_catalog)
    try:
        server.serve_forever(poll_interval=0.4)
    finally:
        server.server_close()
        with _SERVER_LOCK:
            _SERVER = None
    return {"ok": True, "stopped": True}


def stop():
    server = _SERVER
    if server is not None:
        server.shutdown()
        return True
    return False


def _credential_snapshot(api):
    """在内存中暂存旧配置；失败时避免一次错误输入覆盖原先可用的登录态。"""
    paths = (api.DATA_DIR / "core_config" / "pcs_config.json", api.GROUP_CONFIG / "config.json")
    return {path: path.read_bytes() if path.is_file() else None for path in paths}


def _restore_credential_snapshot(snapshot):
    for path, content in snapshot.items():
        if content is None:
            path.unlink(missing_ok=True)
            continue
        path.parent.mkdir(parents=True, exist_ok=True)
        temp = path.with_name(path.name + ".restore.tmp")
        temp.write_bytes(content)
        os.replace(temp, path)


def import_credentials(bduss, stoken):
    """原生设置页调用；不经过 HTTP，不把凭据写入日志；验证失败时恢复旧配置。"""
    import yd_api
    import yd_catalog
    import yd_netdisk_bdp
    b, s = str(bduss or "").strip(), str(stoken or "").strip()
    if len(b) < 30 or len(s) < 20 or s.startswith("-") or any(c.isspace() for c in s):
        return {"ok": False, "personalOk": False, "groupOk": False, "error": "BDUSS/STOKEN 格式不正确"}
    snapshot = _credential_snapshot(yd_api)
    had_saved = any(content is not None for content in snapshot.values())
    personal_ok = False
    group_ok = False
    restored = False
    errors = []
    groups = []
    try:
        output = _android_run_core(yd_api, ["login", "-bduss=" + b, "-stoken=" + s], timeout=90)
        personal_ok, _uid, _info = yd_api.check_login()
        if not personal_ok:
            errors.append("个人网盘登录未通过：" + _tail(re.sub(r"(?i)(bduss|stoken)=([^\s;,&]+)", r"\1=<脱敏>", output), 240))
    except Exception as exc:
        errors.append("个人网盘登录异常：" + _tail(exc, 240))
    try:
        yd_netdisk_bdp.BdpClient(yd_api.GROUP_CONFIG).login(b, s)
        groups = yd_api.group_list() or []
        group_ok = True
    except Exception as exc:
        errors.append("群文件验证异常：" + _tail(exc, 240))

    ok = personal_ok and group_ok
    if ok:
        for group in groups:
            if re.search(r"音乐|歌曲|无损|音频|MP3|歌", group.get("name", ""), re.I):
                try:
                    yd_catalog.ensure_shares(str(group["gid"]))
                except Exception:
                    pass
        yd_catalog.start_background()
    else:
        try:
            _restore_credential_snapshot(snapshot)
            restored = True
            if had_saved:
                errors.append("本次验证未完整通过，已恢复原网盘凭据配置")
        except Exception as exc:
            errors.append("原凭据配置恢复失败：" + _tail(exc, 160))
    return {"ok": ok, "personalOk": personal_ok, "groupOk": group_ok, "restored": restored,
            "error": "；".join(errors)}


def logout_credentials():
    """清除应用内的个人/群网盘凭据，不删除曲库和下载任务记录。"""
    import yd_api
    errors = []
    try:
        _android_run_core(yd_api, ["logout", "-y"], timeout=45)
    except Exception as exc:
        errors.append(_tail(exc, 200))
    # 即使引擎退出异常，也清空本地账户字段，避免凭据残留。
    core_cfg = yd_api.DATA_DIR / "core_config" / "pcs_config.json"
    try:
        if core_cfg.exists():
            obj = json.loads(core_cfg.read_text(encoding="utf-8"))
            obj["baidu_user_list"] = []
            obj["baidu_active_uid"] = 0
            temp = core_cfg.with_suffix(".tmp")
            temp.write_text(json.dumps(obj, ensure_ascii=False, indent=2), encoding="utf-8")
            os.replace(temp, core_cfg)
    except Exception as exc:
        errors.append("个人配置清理失败：" + str(exc))
    try:
        cfg = yd_api.GROUP_CONFIG / "config.json"
        cfg.unlink(missing_ok=True)
        cache_dir = yd_api.GROUP_CONFIG / "cache"
        if cache_dir.exists():
            for path in cache_dir.glob("group-cache-*.json"):
                path.unlink(missing_ok=True)
    except Exception as exc:
        errors.append("群配置清理失败：" + str(exc))
    return {"ok": not errors, "error": "；".join(errors)}


def status():
    return {"ok": _SERVER is not None, "host": "127.0.0.1", "port": 18765,
            "syncEnabled": False, "runtime": dict(_RUNTIME)}


if __name__ == "__main__":
    # Windows/Linux 主机契约测试入口；Android 只通过 Java Service 调用 start()。
    root = Path(os.environ.get("CLOUDDISC_TEST_ROOT", str(Path.home() / "CloudDiscTest"))).resolve()
    start(str(root / "YunDieMusic"), str(root / "Library"), str(root / "Cache"), str(root / "Native"))
