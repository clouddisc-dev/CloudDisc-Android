# -*- coding: utf-8 -*-
"""
云碟音乐 · 对等节点同步模块（yd_sync）

定位
    独立于 v1.3.1 业务接口（127.0.0.1:18765）的元数据同步服务，监听 18766，
    只在局域网内双向同步「搜索历史 / 下载任务 / 曲库标记」。
    不修改、不代理、不劫持 18765 的任何既有路由与搜索/下载逻辑。

安全边界
    - 18765 业务接口保持只绑定 127.0.0.1，本模块不触碰。
    - 18766 默认绑定 0.0.0.0（局域网），所有远程 /v1/* 请求必须带 X-Sync-Secret，
      不一致直接 403；/v1/local/* 仅允许 127.0.0.1 回环调用。
    - 只同步元数据，网盘凭证 / token / cookie / 直链 / 音频文件一律不进同步库。

设计要点（与《云碟音乐对等节点同步架构设计》对齐）
    - 双端对等，无主从；任意一端离线照常工作，恢复后增量补齐。
    - 传输：局域网 HTTP + 共享密钥鉴权（TLS/mTLS 作为部署加固项，见模块尾注）。
    - 协议：pull（GET /v1/changes）+ push（POST /v1/apply）+ notify（POST /v1/notify）。
    - 游标：每节点单调递增 feed_seq；peer_cursor 记「我拉取/应用了对方多少」，
      ack_cursor 记「对方已应用我多少」。游标与数据同事务推进，断点续传。
    - 幂等：全局唯一 change_id（origin_node:origin_seq），重复投递直接跳过。
    - 冲突：HLC（物理毫秒 + 逻辑计数 + node_id 决胜）按字段合并，删除用墓碑。
    - 隔离：格式/越权/非法记录进 quarantine，不阻塞其余合法批次。

运行方式
    1) 随 yd_api.py 内嵌启动：yd_api 调用 yd_sync.ensure_started()
    2) 独立启动：python yd_sync.py
    配置通过环境变量覆盖，默认写在 %LOCALAPPDATA%/YunDieMusic/ 下：
        YD_SYNC_ENABLED   0/1（默认 1）
        YD_SYNC_DB        同步库路径（默认 %LOCALAPPDATA%/YunDieMusic/sync.db）
        YD_SYNC_PORT      同步端口（默认 18766）
        YD_SYNC_BIND      绑定地址（默认 0.0.0.0）
        YD_SYNC_NODE_NAME 展示名（默认主机名）
        YD_SYNC_SECRET    共享密钥（缺省自动生成并持久化）
        YD_SYNC_PEER      对端 host:port（可留空，测试时填）
        YD_SYNC_LIBRARY_DIR 曲库目录（用于库内文件存在性扫描）
"""

import hashlib
import json
import os
import re
import socket
import sqlite3
import sys
import threading
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

APP_NAME = "云碟音乐同步"
PROTO = 1
SCHEMA = 1
SYNC_PORT_DEFAULT = 18766
CHANGES_LIMIT = 200

# 节点自动发现：UDP 组播信标（非权威，仅用于局域网内定位对端地址；
# 身份与权限仍以共享密钥 + /v1/hello 握手为准，见架构文档 2.2/2.3 节）
DISCOVERY_GROUP = "239.255.42.99"
DISCOVERY_PORT = 18767
DISCOVERY_INTERVAL = 10.0

AUDIO_EXTS = (".mp3", ".flac", ".wav", ".m4a", ".aac", ".ogg", ".opus", ".wma")

# 同步实体白名单：只允许这些字段进入同步库，其余一律丢弃（纵深防御）
ENTITY_SPEC = {
    "search_history": {
        "id_field": "search_id",
        "fields": {"search_id", "keyword", "normalized_keyword", "searched_at",
                   "origin_node_id", "result_count"},
        "mutable": False,
    },
    "download_task": {
        "id_field": "task_id",
        "fields": {"task_id", "track_key", "title", "artist", "album", "source_type",
                   "requested_quality", "attempt", "status", "error_code",
                   "owner_node_id", "created_at", "finished_at", "related_task_id"},
        "mutable": True,
        "owned_fields": {"status"},
        "field_version_fields": {"status"},
    },
    "library_mark": {
        "id_field": "track_key",
        "fields": {"track_key", "title", "artist", "album", "marks"},
        "mutable": True,
        "field_version_fields": {"marks"},
    },
    "library_presence": {
        # entity_id = track_key + "::" + node_id；只有所属节点能写自己的存在性
        "id_field": "track_key",
        "fields": {"track_key", "node_id", "presence", "format", "quality", "size", "observed_at"},
        "mutable": True,
        "owned_fields": {"presence", "format", "quality", "size", "observed_at"},
    },
}

# 敏感字段黑名单：键名命中即拒绝该字段（大小写不敏感，包含匹配）
_SENSITIVE_KEYS = (
    "token", "bduss", "stoken", "cookie", "password", "secret", "credential",
    "authorization", "referer", "user-agent", "dlink", "url", "download",
    "command", "cmd", "shell", "save", "path", "dir",
)


def _env_bool(name, default=True):
    v = os.getenv(name)
    if v is None:
        return default
    return str(v).strip().lower() not in ("0", "false", "no", "off")


def _base_dir():
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent


def _data_dir():
    d = Path(os.getenv("LOCALAPPDATA", str(_base_dir()))) / "YunDieMusic"
    d.mkdir(parents=True, exist_ok=True)
    return d


class HLC:
    """混合逻辑时钟：物理毫秒 + 逻辑计数 + node_id 决胜。只用于冲突排序，不作拉取游标。"""

    __slots__ = ("physical", "logical", "node")

    def __init__(self, physical, logical, node):
        self.physical = int(physical)
        self.logical = int(logical)
        self.node = str(node or "")

    def cmp_key(self):
        return (self.physical, self.logical, self.node)

    def to_list(self):
        return [self.physical, self.logical, self.node]

    @staticmethod
    def from_list(v):
        try:
            return HLC(v[0], v[1], v[2])
        except Exception:
            return HLC(0, 0, "")

    @staticmethod
    def zero():
        return HLC(0, 0, "")


def hlc_cmp(a, b):
    ka = a.cmp_key()
    kb = b.cmp_key()
    return (ka > kb) - (ka < kb)


def normalize_key_part(value):
    """曲目键规范化：NFKC -> 去首尾空白 -> 连续空白折叠 -> casefold（保留标点与版本信息）。"""
    s = unicodedata.normalize("NFKC", str(value or ""))
    s = s.strip()
    s = re.sub(r"\s+", " ", s)
    return s.casefold()


def track_key(title, artist=""):
    t = normalize_key_part(title)
    a = normalize_key_part(artist)
    joined = t + "\x1f" + a
    digest = hashlib.sha256(joined.encode("utf-8")).hexdigest()[:32]
    return "track:v1:" + digest


def parse_title_artist(stem):
    """从文件名推测「歌名 / 歌手」，仅用于曲库存在性扫描（尽力而为，不参与 v1.3.1 搜索去重）。"""
    s = str(stem or "").strip()
    if " - " in s:
        title, artist = s.split(" - ", 1)
        return title.strip(), artist.strip()
    return s, ""


def _sanitize_payload(entity_type, payload):
    """按白名单过滤字段，剔除敏感键与非法值。返回 (干净 payload, 错误信息或空)。"""
    spec = ENTITY_SPEC.get(entity_type)
    if not spec:
        return None, "未知实体类型"
    if not isinstance(payload, dict):
        return None, "payload 必须是对象"
    allowed = spec["fields"]
    out = {}
    for k, v in payload.items():
        lk = str(k).lower()
        if k not in allowed:
            continue
        if any(s in lk for s in _SENSITIVE_KEYS):
            continue
        if isinstance(v, str):
            if len(v) > 2000:
                return None, "字段 %s 超长" % k
            out[k] = v
        elif isinstance(v, bool) or v is None:
            out[k] = v
        elif isinstance(v, (int, float)):
            out[k] = v
        elif isinstance(v, dict):
            # marks 等嵌套对象：递归限制一层，值只允许基础类型
            sub = {}
            for sk, sv in v.items():
                if isinstance(sv, (str, bool, int, float)) or sv is None:
                    sub[str(sk)] = sv
                elif isinstance(sv, str) and len(sv) > 2000:
                    return None, "字段 %s.%s 超长" % (k, sk)
            out[k] = sub
        else:
            continue
    if entity_type == "library_presence":
        for req in ("track_key", "node_id"):
            if not out.get(req):
                return None, "library_presence 缺少 %s" % req
    return out, ""


def _valid_change_id(change_id, origin_node):
    return change_id and isinstance(change_id, str) and change_id.startswith(str(origin_node) + ":")


class Discovery:
    """UDP 组播自动发现（非权威）。

    节点定期向局域网组播组广播自己的 node_id/node_name/sync_port，并监听其他节点的
    广播，从而在没有手工配置 peer 地址时也能定位对端。发现的只是「地址线索」，配对与
    授权仍以共享密钥 + /v1/hello 握手为准（架构文档 2.2/2.3 节）。
    """

    def __init__(self, node_id, node_name, sync_port):
        self.node_id = node_id
        self.node_name = node_name or ""
        self.sync_port = int(sync_port or 0)
        self._peers = {}
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._sock = None
        self._threads = []

    def _make_socket(self):
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        s.bind(("", DISCOVERY_PORT))
        mreq = socket.inet_aton(DISCOVERY_GROUP) + socket.inet_aton("0.0.0.0")
        s.setsockopt(socket.IPPROTO_IP, socket.IP_ADD_MEMBERSHIP, mreq)
        s.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_LOOP, 1)
        s.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_TTL, 1)
        s.settimeout(1.0)
        return s

    def _beacon(self):
        return json.dumps({
            "v": 1, "node_id": self.node_id, "node_name": self.node_name,
            "sync_port": self.sync_port,
        }, ensure_ascii=False).encode("utf-8")

    def start(self):
        if self._sock is not None:
            return
        try:
            self._sock = self._make_socket()
        except OSError:
            self._sock = None
            return
        self._announce()
        t1 = threading.Thread(target=self._announce_loop, name="yd-discovery-announce", daemon=True)
        t2 = threading.Thread(target=self._listen_loop, name="yd-discovery-listen", daemon=True)
        self._threads = [t1, t2]
        t1.start()
        t2.start()

    def _announce(self):
        if self._sock is None:
            return
        try:
            self._sock.sendto(self._beacon(), (DISCOVERY_GROUP, DISCOVERY_PORT))
        except OSError:
            pass

    def announce_now(self):
        """立即广播一次（供测试与手动触发用）。"""
        self._announce()

    def _announce_loop(self):
        while not self._stop.is_set():
            self._stop.wait(DISCOVERY_INTERVAL)
            if not self._stop.is_set():
                self._announce()

    def _listen_loop(self):
        while not self._stop.is_set():
            try:
                data, addr = self._sock.recvfrom(4096)
            except socket.timeout:
                continue
            except OSError:
                break
            try:
                msg = json.loads(data.decode("utf-8", "replace"))
            except (ValueError, AttributeError):
                continue
            if not isinstance(msg, dict):
                continue
            nid = str(msg.get("node_id") or "")
            if not nid or nid == self.node_id:
                continue
            with self._lock:
                self._peers[nid] = {
                    "node_id": nid,
                    "node_name": str(msg.get("node_name") or ""),
                    "sync_port": int(msg.get("sync_port") or 0),
                    "ip": addr[0],
                    "last_seen": time.time(),
                }

    def peers(self):
        with self._lock:
            return [dict(v) for v in self._peers.values()]

    def stop(self):
        self._stop.set()
        if self._sock is not None:
            try:
                self._sock.close()
            except OSError:
                pass
            self._sock = None


class SyncNode:
    """一个同步节点：拥有自己的数据库、身份、HTTP 服务与后台同步循环。"""

    def __init__(self, db_path=None, port=None, bind=None, node_id=None, node_name=None,
                 secret=None, peer=None, library_dir=None, enabled=True, discovery=None):
        self.db_path = str(db_path or (_data_dir() / "sync.db"))
        self.port = int(port or os.getenv("YD_SYNC_PORT", SYNC_PORT_DEFAULT))
        self.bind = bind or os.getenv("YD_SYNC_BIND", "0.0.0.0")
        self.peer = peer if peer is not None else (os.getenv("YD_SYNC_PEER") or "")
        self.library_dir = library_dir if library_dir is not None else os.getenv("YD_SYNC_LIBRARY_DIR")
        self.enabled = enabled
        if discovery is None:
            discovery = str(os.getenv("YD_SYNC_DISCOVERY", "")).strip().lower() in ("1", "true", "yes", "on")
        self.discovery_enabled = bool(discovery)
        self._discovery = None
        self._lock = threading.RLock()
        self._conn = None
        self._conn_pid = None
        self._last_hlc = None
        self._origin_seq = 0
        self._server = None
        self._server_thread = None
        self._loop_thread = None
        self._stop = threading.Event()
        self._wake = threading.Event()
        self._backoff = 5.0
        self.node_id = node_id
        self.node_name = node_name
        self.secret = secret
        if self.enabled:
            self._init_identity()

    # ---------- 持久化 ----------

    def db(self):
        with self._lock:
            if self._conn is None or self._conn_pid != os.getpid():
                Path(self.db_path).parent.mkdir(parents=True, exist_ok=True)
                self._conn = sqlite3.connect(self.db_path, check_same_thread=False, timeout=30)
                self._conn.row_factory = sqlite3.Row
                self._conn.execute("PRAGMA journal_mode=WAL")
                self._conn.execute("PRAGMA synchronous=NORMAL")
                self._conn.executescript(
                    """
                    CREATE TABLE IF NOT EXISTS meta (
                        key TEXT PRIMARY KEY,
                        value TEXT
                    );
                    CREATE TABLE IF NOT EXISTS change_log (
                        feed_seq INTEGER PRIMARY KEY AUTOINCREMENT,
                        change_id TEXT NOT NULL UNIQUE,
                        entity_type TEXT NOT NULL,
                        entity_id TEXT NOT NULL,
                        op TEXT NOT NULL,
                        payload_json TEXT NOT NULL,
                        version_json TEXT NOT NULL,
                        field_versions_json TEXT NOT NULL DEFAULT '{}',
                        origin_node TEXT NOT NULL,
                        origin_seq INTEGER NOT NULL,
                        created_at REAL NOT NULL
                    );
                    CREATE TABLE IF NOT EXISTS entities (
                        entity_type TEXT NOT NULL,
                        entity_id TEXT NOT NULL,
                        payload_json TEXT NOT NULL,
                        version_json TEXT NOT NULL,
                        field_versions_json TEXT NOT NULL DEFAULT '{}',
                        tombstone INTEGER NOT NULL DEFAULT 0,
                        PRIMARY KEY (entity_type, entity_id)
                    );
                    CREATE TABLE IF NOT EXISTS peer_state (
                        peer_node TEXT PRIMARY KEY,
                        peer_cursor INTEGER NOT NULL DEFAULT 0,
                        ack_cursor INTEGER NOT NULL DEFAULT 0,
                        last_success REAL,
                        last_error TEXT
                    );
                    CREATE TABLE IF NOT EXISTS sync_log (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        ts REAL, peer TEXT, direction TEXT,
                        pulled INTEGER, pushed INTEGER, result TEXT, error TEXT
                    );
                    CREATE TABLE IF NOT EXISTS quarantine (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        ts REAL, change_id TEXT, reason TEXT, raw TEXT
                    );
                    """
                )
                self._conn_pid = os.getpid()
            return self._conn

    def _meta_get(self, key, default=None):
        row = self.db().execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
        return row[0] if row else default

    def _meta_set(self, key, value):
        self.db().execute(
            "INSERT INTO meta (key,value) VALUES (?,?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value", (key, str(value)))
        # 本运行时 sqlite3 对 DML 不隐式提交（in_transaction 常开、连接关闭即回滚），
        # 这里显式落盘，保证节点身份/origin_seq/last_hlc 在首个 ingest 之前即可持久化，
        # 外部连接（看板 /ui/config、/sync/* 转发）才能读到 meta。
        self.db().commit()

    def _init_identity(self):
        with self._lock:
            db = self.db()
            if not self.node_id:
                self.node_id = self._meta_get("node_id")
                if not self.node_id:
                    self.node_id = ("pc-" if os.name == "nt" else "dev-") + uuid.uuid4().hex[:8]
                    self._meta_set("node_id", self.node_id)
            if not self.node_name:
                self.node_name = self._meta_get("node_name") or socket.gethostname()
                self._meta_set("node_name", self.node_name)
            if not self.secret:
                self.secret = self._meta_get("sync_secret")
                if not self.secret:
                    self.secret = uuid.uuid4().hex
                    self._meta_set("sync_secret", self.secret)
            try:
                self._origin_seq = int(self._meta_get("origin_seq", 0))
            except Exception:
                self._origin_seq = 0
            try:
                last = self._meta_get("last_hlc")
                if last:
                    self._last_hlc = HLC.from_list(json.loads(last))
            except Exception:
                self._last_hlc = None

    # ---------- HLC ----------

    def now_hlc(self):
        with self._lock:
            last = self._last_hlc
            p = int(time.time() * 1000)
            if last is not None and last.physical > p:
                p = last.physical
            logical = (last.logical + 1) if (last is not None and last.physical == p) else 0
            h = HLC(p, logical, self.node_id)
            self._last_hlc = h
            self._meta_set("last_hlc", json.dumps(h.to_list()))
            return h

    def _observe_hlc(self, other):
        with self._lock:
            if other is None:
                return
            if self._last_hlc is None or hlc_cmp(other, self._last_hlc) > 0:
                self._last_hlc = other
                self._meta_set("last_hlc", json.dumps(other.to_list()))

    # ---------- 变更写入 ----------

    def _append_change(self, entity_type, entity_id, op, payload, field_versions=None):
        """本地产生一条变更：分配 origin_seq + change_id + feed_seq，并写入变更日志。"""
        with self._lock:
            self._origin_seq += 1
            self._meta_set("origin_seq", self._origin_seq)
            change_id = "%s:%d" % (self.node_id, self._origin_seq)
            ver = self.now_hlc()
            fv = field_versions or {}
            cur = self.db().execute(
                "INSERT INTO change_log (change_id, entity_type, entity_id, op, payload_json,"
                " version_json, field_versions_json, origin_node, origin_seq, created_at)"
                " VALUES (?,?,?,?,?,?,?,?,?,?)",
                (change_id, entity_type, entity_id, op,
                 json.dumps(payload, ensure_ascii=False),
                 json.dumps(ver.to_list()), json.dumps(fv, ensure_ascii=False),
                 self.node_id, self._origin_seq, time.time()))
            feed_seq = cur.lastrowid
            self.db().commit()
            change = {
                "feed_seq": feed_seq, "change_id": change_id,
                "origin_node": self.node_id, "origin_seq": self._origin_seq,
                "entity_type": entity_type, "entity_id": entity_id, "op": op,
                "version": ver.to_list(), "payload": payload,
                "field_versions": fv,
            }
            self._wake.set()
            return change

    def ingest(self, entity_type, entity_id, op, payload, field_versions=None):
        """本地旁路入口：写入变更并立即合并进本机当前状态（同一事务）。"""
        payload, err = _sanitize_payload(entity_type, payload)
        if err:
            return {"ok": False, "error": err}
        with self._lock:
            change = self._append_change(entity_type, entity_id, op, payload, field_versions)
            self._merge_entity(change)
            self.db().commit()
        self._wake.set()
        return {"ok": True, "change": change}

    # ---------- 合并与冲突 ----------

    def _load_entity(self, entity_type, entity_id):
        row = self.db().execute(
            "SELECT * FROM entities WHERE entity_type=? AND entity_id=?",
            (entity_type, entity_id)).fetchone()
        if not row:
            return None
        return {
            "payload": json.loads(row["payload_json"]),
            "version": HLC.from_list(json.loads(row["version_json"])),
            "field_versions": json.loads(row["field_versions_json"]),
            "tombstone": int(row["tombstone"]),
        }

    def _save_entity(self, entity_type, entity_id, payload, version, field_versions, tombstone):
        self.db().execute(
            "INSERT INTO entities (entity_type, entity_id, payload_json, version_json,"
            " field_versions_json, tombstone) VALUES (?,?,?,?,?,?) "
            "ON CONFLICT(entity_type, entity_id) DO UPDATE SET payload_json=excluded.payload_json,"
            " version_json=excluded.version_json, field_versions_json=excluded.field_versions_json,"
            " tombstone=excluded.tombstone",
            (entity_type, entity_id, json.dumps(payload, ensure_ascii=False),
             json.dumps(version.to_list()), json.dumps(field_versions, ensure_ascii=False),
             int(tombstone)))

    def _ownership_ok(self, change, payload, cur):
        spec = ENTITY_SPEC.get(change["entity_type"], {})
        owned = spec.get("owned_fields") or set()
        if not owned:
            return True
        touches_owned = any(f in owned for f in payload)
        if not touches_owned:
            return True
        origin = change.get("origin_node")
        if change["entity_type"] == "download_task":
            owner = payload.get("owner_node_id") or (cur["payload"].get("owner_node_id") if cur else "")
            return bool(owner) and origin == owner
        if change["entity_type"] == "library_presence":
            owner = payload.get("node_id")
            return bool(owner) and origin == owner
        return True

    def _merge_entity(self, change):
        """按字段合并一条变更进 entities。返回结果标记：applied / noop / stale / rejected_ownership。"""
        et = change["entity_type"]
        spec = ENTITY_SPEC.get(et)
        if not spec:
            return "rejected"
        eid = change["entity_id"]
        payload = change.get("payload") or {}
        ver = HLC.from_list(change.get("version"))
        fv = change.get("field_versions") or {}
        op = change.get("op")
        cur = self._load_entity(et, eid)

        if cur is None:
            versions = {}
            for f in payload:
                if f == "marks" and isinstance(payload.get(f), dict):
                    for mk in payload[f]:
                        key = "marks:" + str(mk)
                        versions[key] = (HLC.from_list(fv.get(key)).to_list()
                                         if key in fv else ver.to_list())
                else:
                    versions[f] = HLC.from_list(fv.get(f)).to_list() if f in fv else ver.to_list()
            if op == "delete":
                versions["lifecycle"] = ver.to_list()
                self._save_entity(et, eid, payload, ver, versions, 1)
            else:
                self._save_entity(et, eid, payload, ver, versions, 0)
            return "applied"

        cur_payload = dict(cur["payload"])
        cur_versions = dict(cur["field_versions"])
        cur_rec = cur["version"]
        cur_lifecycle = HLC.from_list(cur_versions.get("lifecycle", [0, 0, ""]))
        cur_tombstone = cur["tombstone"]

        if op == "delete":
            if hlc_cmp(ver, cur_lifecycle) > 0:
                cur_versions["lifecycle"] = ver.to_list()
                rec = ver if hlc_cmp(ver, cur_rec) > 0 else cur_rec
                self._save_entity(et, eid, cur_payload, rec, cur_versions, 1)
                return "applied"
            return "stale"

        # upsert：墓碑尚未被更新的显式写入复活
        if cur_tombstone and hlc_cmp(ver, cur_lifecycle) <= 0:
            return "stale"

        if not self._ownership_ok(change, payload, cur):
            return "rejected_ownership"

        changed = False
        for f, val in payload.items():
            if f == "marks" and isinstance(val, dict):
                existing = cur_payload.get("marks") or {}
                if not isinstance(existing, dict):
                    existing = {}
                for mk, mv in val.items():
                    iv = HLC.from_list(fv.get("marks:" + str(mk))).to_list() \
                        if ("marks:" + str(mk)) in fv else ver.to_list()
                    cv = HLC.from_list(cur_versions.get("marks:" + str(mk), [0, 0, ""]))
                    if hlc_cmp(HLC.from_list(iv), cv) >= 0:
                        existing[str(mk)] = mv
                        cur_versions["marks:" + str(mk)] = iv
                        changed = True
                if changed:
                    cur_payload["marks"] = existing
                continue
            if f in (spec.get("field_version_fields") or set()):
                iv = HLC.from_list(fv.get(f)).to_list() if f in fv else ver.to_list()
                cv = HLC.from_list(cur_versions.get(f, [0, 0, ""]))
            else:
                iv = ver.to_list()
                cv = HLC.from_list(cur_rec.to_list())
            if hlc_cmp(HLC.from_list(iv), cv) >= 0:
                cur_payload[f] = val
                cur_versions[f] = iv
                changed = True

        new_tombstone = cur_tombstone
        if cur_tombstone and hlc_cmp(ver, cur_lifecycle) > 0:
            new_tombstone = 0
            cur_versions.pop("lifecycle", None)
            changed = True
        rec = ver if hlc_cmp(ver, cur_rec) > 0 else cur_rec
        self._save_entity(et, eid, cur_payload, rec, cur_versions, new_tombstone)
        return "applied" if changed else "noop"

    def apply_changes(self, changes, peer_node):
        """合并一批来自对端的变更。返回计数。幂等、按 change_id 去重、非法记录隔离。"""
        stats = {"applied": 0, "stale": 0, "duplicate": 0, "rejected": 0, "quarantined": 0}
        if not changes:
            return stats
        max_peer_feed = 0
        with self._lock:
            conn = self.db()
            for c in changes:
                try:
                    if not isinstance(c, dict):
                        raise ValueError("change 不是对象")
                    change_id = c.get("change_id")
                    et = c.get("entity_type")
                    op = c.get("op")
                    origin = c.get("origin_node")
                    if not _valid_change_id(change_id, origin):
                        raise ValueError("change_id 非法")
                    if op not in ("upsert", "delete"):
                        raise ValueError("op 非法")
                    payload, perr = _sanitize_payload(et, c.get("payload") or {})
                    if perr:
                        raise ValueError(perr)
                    exists = conn.execute("SELECT 1 FROM change_log WHERE change_id=?",
                                          (change_id,)).fetchone()
                    if exists:
                        stats["duplicate"] += 1
                    else:
                        ver = c.get("version") or [0, 0, ""]
                        fv = c.get("field_versions") or {}
                        cur = conn.execute(
                            "INSERT INTO change_log (change_id, entity_type, entity_id, op,"
                            " payload_json, version_json, field_versions_json, origin_node,"
                            " origin_seq, created_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
                            (change_id, et, c.get("entity_id"), op,
                             json.dumps(payload, ensure_ascii=False),
                             json.dumps(ver), json.dumps(fv, ensure_ascii=False),
                             origin, int(c.get("origin_seq") or 0), time.time()))
                        norm_change = {
                            "feed_seq": cur.lastrowid, "change_id": change_id,
                            "origin_node": origin, "origin_seq": int(c.get("origin_seq") or 0),
                            "entity_type": et, "entity_id": c.get("entity_id"), "op": op,
                            "version": ver, "payload": payload, "field_versions": fv,
                        }
                        result = self._merge_entity(norm_change)
                        if result == "applied":
                            stats["applied"] += 1
                        elif result == "noop":
                            stats["applied"] += 1
                        elif result == "stale":
                            stats["stale"] += 1
                        elif result == "rejected_ownership":
                            stats["rejected"] += 1
                            # 归属校验失败的变更不进入 entities，但已落 change_log，标记为隔离避免误导
                            conn.execute(
                                "INSERT INTO quarantine (ts, change_id, reason, raw) VALUES (?,?,?,?)",
                                (time.time(), change_id, "ownership_rejected", json.dumps(c, ensure_ascii=False)[:2000]))
                            stats["quarantined"] += 1
                        else:
                            stats["rejected"] += 1
                        self._observe_hlc(HLC.from_list(ver))
                    feed = int(c.get("feed_seq") or 0)
                    if feed > max_peer_feed:
                        max_peer_feed = feed
                except Exception as e:  # noqa: BLE001
                    stats["quarantined"] += 1
                    conn.execute(
                        "INSERT INTO quarantine (ts, change_id, reason, raw) VALUES (?,?,?,?)",
                        (time.time(), (c.get("change_id") if isinstance(c, dict) else ""),
                         str(e)[:200], json.dumps(c if isinstance(c, dict) else str(c), ensure_ascii=False)[:2000]))
            # 更新对端游标（我应用了对方多少）
            if peer_node:
                prev = conn.execute("SELECT peer_cursor FROM peer_state WHERE peer_node=?",
                                    (peer_node,)).fetchone()
                prev_cursor = int(prev[0]) if prev else 0
                conn.execute(
                    "INSERT INTO peer_state (peer_node, peer_cursor) VALUES (?,?) "
                    "ON CONFLICT(peer_node) DO UPDATE SET peer_cursor=excluded.peer_cursor",
                    (peer_node, max(max_peer_feed, prev_cursor)))
            conn.commit()
        self._wake.set()
        return stats

    # ---------- 查询 ----------

    def latest_feed_seq(self):
        row = self.db().execute("SELECT MAX(feed_seq) AS m FROM change_log").fetchone()
        return int(row["m"] or 0)

    def changes_after(self, after, limit=CHANGES_LIMIT):
        rows = self.db().execute(
            "SELECT * FROM change_log WHERE feed_seq > ? ORDER BY feed_seq ASC LIMIT ?",
            (int(after or 0), int(limit))).fetchall()
        return [self._row_to_change(r) for r in rows]

    def _row_to_change(self, row):
        return {
            "feed_seq": row["feed_seq"], "change_id": row["change_id"],
            "origin_node": row["origin_node"], "origin_seq": row["origin_seq"],
            "entity_type": row["entity_type"], "entity_id": row["entity_id"],
            "op": row["op"], "version": json.loads(row["version_json"]),
            "payload": json.loads(row["payload_json"]),
            "field_versions": json.loads(row["field_versions_json"]),
        }

    def get_entity(self, entity_type, entity_id):
        return self._load_entity(entity_type, entity_id)

    def peer_cursor(self, peer_node):
        row = self.db().execute("SELECT peer_cursor FROM peer_state WHERE peer_node=?",
                                (peer_node,)).fetchone()
        return int(row[0]) if row else 0

    def ack_cursor(self, peer_node):
        row = self.db().execute("SELECT ack_cursor FROM peer_state WHERE peer_node=?",
                                (peer_node,)).fetchone()
        return int(row[0]) if row else 0

    def _set_ack(self, peer_node, value):
        self.db().execute(
            "INSERT INTO peer_state (peer_node, ack_cursor) VALUES (?,?) "
            "ON CONFLICT(peer_node) DO UPDATE SET ack_cursor=excluded.ack_cursor",
            (peer_node, int(value)))
        self.db().commit()

    def _record_peer(self, peer_node, ok=True, error=""):
        self.db().execute(
            "INSERT INTO peer_state (peer_node, last_success, last_error) VALUES (?,?,?) "
            "ON CONFLICT(peer_node) DO UPDATE SET last_success=excluded.last_success,"
            " last_error=excluded.last_error",
            (peer_node, time.time() if ok else None, ("" if ok else str(error)[:300])))
        self.db().commit()

    # ---------- HTTP 客户端 ----------

    def _http(self, method, url, payload=None, timeout=8):
        headers = {
            "X-Sync-Secret": self.secret,
            "X-Node-Id": self.node_id,
            "Content-Type": "application/json; charset=utf-8",
        }
        data = None
        if payload is not None:
            data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(url, data=data, method=method, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw = resp.read().decode("utf-8", "replace")
        except urllib.error.HTTPError as e:
            body = e.read().decode("utf-8", "replace") if e.fp else ""
            raise RuntimeError("HTTP %s %s: %s" % (e.code, url, body[:300]))
        except Exception as e:
            raise RuntimeError("连接 %s 失败：%s" % (url, e))
        try:
            return json.loads(raw)
        except Exception:
            raise RuntimeError("对端返回非 JSON：%s" % raw[:200])

    def _peer_url(self, peer):
        p = str(peer or "").strip()
        if not p:
            return ""
        if p.startswith("http://") or p.startswith("https://"):
            return p.rstrip("/")
        return "http://" + p

    def hello(self, peer):
        url = self._peer_url(peer) + "/v1/hello"
        return self._http("GET", url)

    def pull(self, peer):
        """从对端拉取变更（我读对方 stream，游标=peer_cursor）。"""
        peer_node = ""
        after = 0
        pulled = 0
        while True:
            # 每次翻页前先取 hello 获取对方节点 id 与本页游标
            if not peer_node:
                info = self.hello(peer)
                peer_node = str(info.get("node_id") or "")
                self._set_ack(peer_node, int(info.get("ack_for_caller") or 0))
                after = self.peer_cursor(peer_node)
            url = self._peer_url(peer) + "/v1/changes?after=%d&limit=%d" % (after, CHANGES_LIMIT)
            data = self._http("GET", url)
            changes = data.get("changes") or []
            if not changes:
                break
            stats = self.apply_changes(changes, peer_node)
            pulled += stats["applied"]
            next_cursor = int(data.get("next_cursor") or 0)
            after = next_cursor
            if not data.get("has_more"):
                break
        if peer_node:
            self._record_peer(peer_node, ok=True)
        return pulled

    def push(self, peer):
        """把本地变更推给对端（POST /v1/apply），推进 ack_cursor。"""
        peer_node = ""
        pushed = 0
        while True:
            if not peer_node:
                info = self.hello(peer)
                peer_node = str(info.get("node_id") or "")
                self._set_ack(peer_node, int(info.get("ack_for_caller") or 0))
            ack = self.ack_cursor(peer_node)
            rows = self.db().execute(
                "SELECT * FROM change_log WHERE feed_seq > ? ORDER BY feed_seq ASC LIMIT ?",
                (ack, CHANGES_LIMIT)).fetchall()
            changes = [self._row_to_change(r) for r in rows]
            if not changes:
                break
            url = self._peer_url(peer) + "/v1/apply"
            resp = self._http("POST", url, {"changes": changes})
            pushed += int(resp.get("applied") or 0)
            new_ack = int(resp.get("ack") or 0)
            if new_ack <= ack:
                break
            self._set_ack(peer_node, new_ack)
        if peer_node:
            self._record_peer(peer_node, ok=True)
        return pushed

    def sync_once(self, peer=None):
        """一轮双向同步：先拉取对方，再推本地（对等、无主从）。失败抛异常由调用方退避。"""
        peer = peer or self.peer
        if not peer:
            return {"pulled": 0, "pushed": 0}
        pulled = self.pull(peer)
        pushed = self.push(peer)
        self._log_run(peer, pulled, pushed, "ok")
        return {"pulled": pulled, "pushed": pushed}

    def _log_run(self, peer, pulled, pushed, result, error=""):
        try:
            self.db().execute(
                "INSERT INTO sync_log (ts, peer, direction, pulled, pushed, result, error)"
                " VALUES (?,?,?,?,?,?,?)",
                (time.time(), peer, "both", pulled, pushed, result, str(error)[:300]))
            self.db().commit()
        except Exception:
            pass

    def _log_error(self, peer, error):
        try:
            self.db().execute(
                "INSERT INTO sync_log (ts, peer, direction, pulled, pushed, result, error)"
                " VALUES (?,?,?,?,?,?,?)",
                (time.time(), peer, "both", 0, 0, "error", str(error)[:300]))
            self.db().commit()
        except Exception:
            pass

    # ---------- 业务旁路记录 ----------

    def record_search(self, keyword, source="all", mode="manual", result_count=0):
        keyword = str(keyword or "").strip()
        if not keyword:
            return
        sid = uuid.uuid4().hex
        payload = {
            "search_id": sid,
            "keyword": keyword[:500],
            "normalized_keyword": normalize_key_part(keyword)[:500],
            "searched_at": int(time.time() * 1000),
            "origin_node_id": self.node_id,
            "result_count": int(result_count or 0),
        }
        self.ingest("search_history", sid, "upsert", payload)

    def clear_search_history(self):
        """清空本机搜索历史，并用无内容墓碑阻止旧记录在后续同步中复活。"""
        with self._lock:
            rows = self.db().execute(
                "SELECT entity_id FROM entities WHERE entity_type='search_history' AND tombstone=0"
            ).fetchall()
            entity_ids = [row["entity_id"] for row in rows]
        deleted = 0
        for entity_id in entity_ids:
            result = self.ingest("search_history", entity_id, "delete", {})
            if result.get("ok"):
                deleted += 1
        with self._lock:
            # 保留实体 ID、版本和墓碑用于冲突判定，但不保留关键词等可读历史内容。
            self.db().execute("UPDATE entities SET payload_json='{}' WHERE entity_type='search_history'")
            self.db().execute("UPDATE change_log SET payload_json='{}' WHERE entity_type='search_history'")
            self.db().commit()
            remaining = self.db().execute(
                "SELECT COUNT(*) AS c FROM entities WHERE entity_type='search_history' AND tombstone=0"
            ).fetchone()["c"]
        return {"ok": remaining == 0, "deleted": deleted, "remaining": int(remaining)}

    def record_task_start(self, task_id, name, artist="", source="netdisk", quality="", track_key_=None):
        payload = {
            "task_id": task_id,
            "track_key": track_key_ or "",
            "title": str(name or ""),
            "artist": str(artist or ""),
            "album": "",
            "source_type": source or "netdisk",
            "requested_quality": quality or "",
            "attempt": 1,
            "status": "running",
            "error_code": "",
            "owner_node_id": self.node_id,
            "created_at": int(time.time() * 1000),
            "finished_at": 0,
            "related_task_id": "",
        }
        fv = {"status": self.now_hlc().to_list()}
        self.ingest("download_task", task_id, "upsert", payload, field_versions=fv)

    def record_task_end(self, task_id, status, error_code=""):
        payload = {
            "task_id": task_id,
            "status": status,
            "error_code": error_code or "",
            "finished_at": int(time.time() * 1000),
        }
        fv = {
            "status": self.now_hlc().to_list(),
            "error_code": self.now_hlc().to_list(),
            "finished_at": self.now_hlc().to_list(),
        }
        self.ingest("download_task", task_id, "upsert", payload, field_versions=fv)

    def record_library_mark(self, title, artist="", source="", size=0):
        tk = track_key(title, artist)
        payload = {
            "track_key": tk, "title": str(title or ""), "artist": str(artist or ""),
            "album": "", "marks": {"in_library": True},
        }
        fv = {"marks:in_library": self.now_hlc().to_list()}
        self.ingest("library_mark", tk, "upsert", payload, field_versions=fv)

    def record_library_remove(self, title, artist=""):
        tk = track_key(title, artist)
        payload = {"track_key": tk, "title": str(title or ""), "artist": str(artist or ""),
                   "album": "", "marks": {"in_library": False}}
        fv = {"marks:in_library": self.now_hlc().to_list()}
        self.ingest("library_mark", tk, "upsert", payload, field_versions=fv)

    def scan_library(self):
        """扫描本机曲库，按本节点发布 library_presence（present / missing 差分）。"""
        lib = self.library_dir
        if not lib or not Path(lib).exists():
            return 0
        now_ts = int(time.time() * 1000)
        present = {}
        for p in Path(lib).rglob("*"):
            try:
                if not p.is_file() or p.suffix.lower() not in AUDIO_EXTS:
                    continue
                title, artist = parse_title_artist(p.stem)
                tk = track_key(title, artist)
                present[tk] = (title, artist, p)
            except Exception:
                continue
        prev = {}
        rows = self.db().execute(
            "SELECT entity_id, payload_json FROM entities WHERE entity_type='library_presence'"
        ).fetchall()
        for r in rows:
            try:
                pl = json.loads(r["payload_json"])
                if pl.get("node_id") == self.node_id and pl.get("presence") == "present":
                    prev[r["entity_id"].split("::", 1)[-1]] = True
            except Exception:
                continue
        n = 0
        for tk, (title, artist, p) in present.items():
            eid = tk + "::" + self.node_id
            payload = {
                "track_key": tk, "node_id": self.node_id, "presence": "present",
                "format": p.suffix.lower().lstrip("."), "quality": "",
                "size": p.stat().st_size, "observed_at": now_ts,
            }
            self.ingest("library_presence", eid, "upsert", payload)
            n += 1
        for tk in prev:
            if tk not in present:
                eid = tk + "::" + self.node_id
                payload = {
                    "track_key": tk, "node_id": self.node_id, "presence": "missing",
                    "observed_at": now_ts,
                }
                self.ingest("library_presence", eid, "upsert", payload)
                n += 1
        return n

    # ---------- 后台循环 ----------

    def start_server(self):
        node = self

        class Handler(BaseHTTPRequestHandler):
            server_version = "YunDieSync/%d" % PROTO
            node_ref = node

            def log_message(self, fmt, *args):
                pass

            def _send(self, obj, code=200):
                body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(body)

            def _is_loopback(self):
                return self.client_address[0] in ("127.0.0.1", "::1")

            def _auth_ok(self):
                return self.headers.get("X-Sync-Secret") == self.node_ref.secret

            def _caller(self):
                return str(self.headers.get("X-Node-Id") or "").strip()

            def do_GET(self):
                parsed = urllib.parse.urlparse(self.path)
                path = parsed.path.rstrip("/") or "/"
                qs = urllib.parse.parse_qs(parsed.query)
                try:
                    if path == "/v1/hello":
                        if not self._auth_ok():
                            self._send({"ok": False, "error": "auth"}, 403)
                            return
                        caller = self._caller()
                        ack = self.node_ref.peer_cursor(caller) if caller else 0
                        self._send({
                            "ok": True, "node_id": self.node_ref.node_id, "node_name": self.node_ref.node_name,
                            "proto": PROTO, "schema": SCHEMA,
                            "latest_feed_seq": self.node_ref.latest_feed_seq(), "ack_for_caller": ack,
                        })
                        return
                    if path == "/v1/changes":
                        if not self._auth_ok():
                            self._send({"ok": False, "error": "auth"}, 403)
                            return
                        try:
                            after = int((qs.get("after") or ["0"])[0])
                        except Exception:
                            after = 0
                        try:
                            limit = int((qs.get("limit") or [str(CHANGES_LIMIT)])[0])
                        except Exception:
                            limit = CHANGES_LIMIT
                        limit = max(1, min(limit, CHANGES_LIMIT))
                        changes = self.node_ref.changes_after(after, limit)
                        has_more = len(changes) == limit
                        next_cursor = changes[-1]["feed_seq"] if changes else after
                        self._send({
                            "ok": True, "node_id": self.node_ref.node_id,
                            "changes": changes, "next_cursor": next_cursor, "has_more": has_more,
                        })
                        return
                    if path == "/v1/local/status":
                        if not self._is_loopback():
                            self._send({"ok": False, "error": "loopback only"}, 403)
                            return
                        self._send(self.node_ref.status())
                        return
                    self._send({"ok": False, "error": "not found"}, 404)
                except Exception as e:  # noqa: BLE001
                    self._send({"ok": False, "error": str(e)}, 500)

            def do_POST(self):
                parsed = urllib.parse.urlparse(self.path)
                path = parsed.path.rstrip("/") or "/"
                try:
                    length = int(self.headers.get("Content-Length") or 0)
                    raw = self.rfile.read(length) if length else b"{}"
                    payload = json.loads(raw.decode("utf-8") or "{}")
                    if path == "/v1/apply":
                        if not self._auth_ok():
                            self._send({"ok": False, "error": "auth"}, 403)
                            return
                        caller = self._caller()
                        changes = payload.get("changes") or []
                        if not isinstance(changes, list):
                            self._send({"ok": False, "error": "changes 必须是数组"}, 400)
                            return
                        stats = self.node_ref.apply_changes(changes, caller)
                        ack = self.node_ref.peer_cursor(caller) if caller else 0
                        self._send({"ok": True, "ack": ack, **stats})
                        return
                    if path == "/v1/notify":
                        if not self._auth_ok():
                            self._send({"ok": False, "error": "auth"}, 403)
                            return
                        self.node_ref._wake.set()
                        self._send({"ok": True})
                        return
                    if path.startswith("/v1/local/"):
                        if not self._is_loopback():
                            self._send({"ok": False, "error": "loopback only"}, 403)
                            return
                        if path == "/v1/local/sync-now":
                            res = self.node_ref.sync_once()
                            self._send({"ok": True, **res})
                            return
                        if path == "/v1/local/scan-library":
                            n = self.node_ref.scan_library()
                            self._send({"ok": True, "scanned": n})
                            return
                    self._send({"ok": False, "error": "not found"}, 404)
                except Exception as e:  # noqa: BLE001
                    self._send({"ok": False, "error": str(e)}, 500)

        srv = ThreadingHTTPServer((self.bind, self.port), Handler)
        srv.daemon_threads = True
        self._server = srv
        self._server_thread = threading.Thread(
            target=srv.serve_forever, name="yd-sync-http", daemon=True)
        self._server_thread.start()

    def stop_server(self):
        if self._server is not None:
            try:
                self._server.shutdown()
                self._server.server_close()
            except Exception:
                pass
            self._server = None

    def _interruptible_sleep(self, seconds):
        self._wake.clear()
        end = time.time() + max(0.0, seconds)
        while time.time() < end:
            remaining = end - time.time()
            if self._wake.wait(timeout=min(1.0, remaining)):
                return True
        return False

    def _loop(self):
        while not self._stop.is_set():
            peer = self.peer
            if not peer:
                self._stop.wait(5)
                continue
            try:
                self.sync_once(peer)
                self._backoff = 5.0
            except Exception as e:  # noqa: BLE001
                self._log_error(peer, e)
                self._backoff = min(self._backoff * 2, 300.0)
            jitter = self._backoff * (0.8 + 0.4 * (uuid.uuid4().int % 1000) / 1000.0)
            self._interruptible_sleep(jitter)

    def start_loop(self):
        if self._loop_thread is not None:
            return
        self._loop_thread = threading.Thread(target=self._loop, name="yd-sync-loop", daemon=True)
        self._loop_thread.start()

    def start(self):
        if not self.enabled:
            return
        self.start_server()
        self.start_loop()
        if self.discovery_enabled:
            self._discovery = Discovery(self.node_id, self.node_name, self.port)
            self._discovery.start()

    def stop(self):
        self._stop.set()
        self._wake.set()
        self.stop_server()
        if self._discovery is not None:
            self._discovery.stop()
            self._discovery = None

    def status(self):
        with self._lock:
            peers = []
            for r in self.db().execute("SELECT * FROM peer_state").fetchall():
                peers.append({
                    "peer": r["peer_node"], "peer_cursor": r["peer_cursor"],
                    "ack_cursor": r["ack_cursor"], "last_success": r["last_success"],
                    "last_error": r["last_error"],
                })
            quarantine = self.db().execute("SELECT COUNT(*) AS c FROM quarantine").fetchone()["c"]
            discovered = self._discovery.peers() if self._discovery is not None else []
            return {
                "ok": True, "app": APP_NAME, "node_id": self.node_id,
                "node_name": self.node_name, "port": self.port, "peer": self.peer,
                "proto": PROTO, "schema": SCHEMA,
                "latest_feed_seq": self.latest_feed_seq(), "peers": peers,
                "quarantine_count": quarantine, "db": self.db_path,
                "discovery_enabled": self.discovery_enabled,
                "discovered_peers": discovered,
            }


# ===================== 模块级单例（供 yd_api.py 旁路调用） =====================

_node = None
_node_lock = threading.Lock()


def _get_node():
    global _node
    if _node is None:
        with _node_lock:
            if _node is None:
                _node = SyncNode()
    return _node


def enabled():
    return _env_bool("YD_SYNC_ENABLED", True)


def local_node_id():
    try:
        return _get_node().node_id if enabled() else ""
    except Exception:
        return ""


def _safe(fn, *args, **kwargs):
    if not enabled():
        return
    try:
        fn(*args, **kwargs)
    except Exception:
        pass


def hook_search(keyword, source="all", mode="manual", result_count=0):
    _safe(_get_node().record_search, keyword, source, mode, result_count)


def clear_search_history():
    if not enabled():
        return {"ok": True, "deleted": 0, "remaining": 0, "syncDisabled": True}
    return _get_node().clear_search_history()


def hook_task_start(task_id, name, artist="", source="netdisk", quality=""):
    _safe(_get_node().record_task_start, task_id, name, artist, source, quality)


def hook_task_end(task_id, status, error_code=""):
    _safe(_get_node().record_task_end, task_id, status, error_code)


def hook_library_mark(title, artist="", source="", size=0):
    _safe(_get_node().record_library_mark, title, artist, source, size)


def hook_library_remove(title, artist=""):
    _safe(_get_node().record_library_remove, title, artist)


def ensure_started():
    """由 yd_api.py 启动时调用：内嵌启动同步服务与后台循环。任何异常都不影响主流程。"""
    if not enabled():
        return False
    try:
        node = _get_node()
        node.start()
        return True
    except Exception:
        return False


def main():
    node = _get_node()
    print(json.dumps(node.status(), ensure_ascii=False), flush=True)
    try:
        node.start()
        print("listening sync on %s:%s" % (node.bind, node.port), flush=True)
        while True:
            time.sleep(3600)
    except KeyboardInterrupt:
        node.stop()


if __name__ == "__main__":
    main()


# ===================== 部署加固项（不在本期后端模块范围内） =====================
# 1) TLS / mTLS：生产局域网建议在 18766 前置自签证书 + 双向认证，替代仅共享密钥。
# 2) 自动发现：已提供 UDP 组播信标（YD_SYNC_DISCOVERY=1 开启，非权威），可替代手工 peer 定位；
#    更细粒度的 mDNS/DNS-SD TXT 元数据（机型、能力位）留待前端/手机适配阶段补充。
# 3) 变更日志与墓碑压缩：本期不自动清理，避免长期离线节点复活旧数据；压缩需另设计快照水位。
