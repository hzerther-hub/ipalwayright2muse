# -*- coding: utf-8 -*-
"""Core logic for the local static-IP compliance panel.

Everything here is stdlib-only and safe to import from the HTTP server:

  * exit_ip()      - discover the current egress IP through the chain relay
  * check_ip()     - Muse region eligibility + multi-source risk scoring
  * catalog()      - static-residential node catalogue from the vendor
  * hop()          - iKuuu jump-hop state and three-layer chain health
  * service_*()    - start/stop/restart muse2api and the chain relay

Credentials (the upstream SOCKS user/password) are read from data/chain.env
into memory only and are never returned to the caller.
"""
from __future__ import annotations

import json
import os
import re
import socket
import ssl
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager

REPO = os.path.dirname(os.path.abspath(__file__))
TOOLS = os.path.join(REPO, "tools")
LIB = os.path.join(REPO, "lib")
DATA = os.path.join(REPO, "data")
CHAIN_ENV = os.path.join(DATA, "chain.env")

RELAY_LISTEN = ("127.0.0.1", 17891)
MUSE_PORT = 18610
PANEL_PORT = 18611

# Muse consumer regions that the account policy accepts.
MUSE_REGIONS = ("US", "CA", "JP", "SG", "MX", "AU")

# Warn when the Muse session has less than this many seconds left.
SESSION_WARN_SECONDS = 6 * 3600

UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/160.0.0.0 Safari/537.36"
)


def _panel_config():
    """Panel settings: env vars win, then panel.env, then defaults.

    Nothing here is specific to one operator: the target country, the
    vendor name and the catalogue to consult are all configuration, because
    a static-residential proxy can be bought in any Muse-supported country
    from any vendor.
    """
    values = {}
    env_file = os.path.join(REPO, "panel.env")
    try:
        with open(env_file, encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                key, _, val = line.partition("=")
                values[key.strip().upper()] = val.strip().strip("'\"")
    except OSError:
        pass
    # 环境变量优先于 panel.env。PANEL_ACCESS_CODE_REQUIRED 是个例外：
    # 它得能显式关掉闸门，所以空值不覆盖 panel.env 里的设置。
    for key in ("MUSE2API_DIR", "REQUIRED_COUNTRY", "PROXY_VENDOR",
                "PANEL_BIND_HOST",
                "PANEL_ACCESS_CODE", "PANEL_ACCESS_CODE_SHA256",
                "PANEL_LOCK_MODE"):
        env_value = os.environ.get(key, "").strip()
        if env_value:
            values[key] = env_value
    env_required = os.environ.get("PANEL_ACCESS_CODE_REQUIRED", "").strip()
    if env_required:
        values["PANEL_ACCESS_CODE_REQUIRED"] = env_required
    return values


_CONFIG = _panel_config()


def _muse_dir():
    """Resolve the muse2api deployment this panel manages.

    Layout guarantee: the panel and muse2api live as SIBLINGS, each directory
    named after its own repository - so the panel sits next to a directory
    called "muse2api". That is the default lookup and it is checked, not
    assumed (see muse_dir_state).

    Override with MUSE2API_DIR (environment variable or panel.env) when the
    two are not siblings.
    """
    value = _CONFIG.get("MUSE2API_DIR", "")
    if not value:
        value = os.path.join(os.path.dirname(REPO), "muse2api")
    return os.path.abspath(value)


# The country the egress must be in. Empty means "any country Muse serves",
# which is the generic default - pin it to a specific country only when the
# deployment calls for one.
REQUIRED_COUNTRY = _CONFIG.get("REQUIRED_COUNTRY", "").strip().upper()

# How the upstream static-residential provider is referred to in messages.
PROXY_VENDOR = _CONFIG.get("PROXY_VENDOR", "").strip() or "静态住宅代理"

MUSE_DIR = _muse_dir()
MUSE_DATA = os.path.join(MUSE_DIR, "data")
MUSE_ENV = os.path.join(MUSE_DIR, ".env")


def muse_dir_state():
    """Whether the resolved muse2api directory really is a muse2api install.

    The sibling layout is a guarantee, so it should be verified rather than
    assumed - a wrong path shows up as an unreadable account pool or a
    missing API key, which is hard to trace back to a layout problem.
    """
    parent = os.path.dirname(MUSE_DIR)
    return {
        "path": MUSE_DIR,
        "exists": os.path.isdir(MUSE_DIR),
        "has_app": os.path.isfile(os.path.join(MUSE_DIR, "app.py")),
        "has_env": os.path.isfile(MUSE_ENV),
        "has_accounts": os.path.isfile(os.path.join(MUSE_DATA, "accounts.json")),
        "sibling_of_panel": os.path.abspath(parent) == os.path.abspath(
            os.path.dirname(REPO)),
        "panel_dir": REPO,
        "parent": parent,
        "ok": (os.path.isfile(os.path.join(MUSE_DIR, "app.py"))
               and os.path.isfile(MUSE_ENV)),
    }

sys.path.insert(0, TOOLS)
sys.path.insert(0, LIB)
sys.path.insert(0, REPO)
import upstreams  # noqa: E402
try:
    import ipdeep_catalog  # noqa: E402
except Exception:  # noqa: BLE001  - catalogue is optional
    ipdeep_catalog = None


# --------------------------------------------------------------------------
# small helpers
# --------------------------------------------------------------------------

def _read_text(path):
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as fh:
            return fh.read()
    except OSError:
        return ""


def _chain_cfg():
    """Parse data/chain.env. Credentials stay in memory and never leave here."""
    cfg = {}
    for line in _read_text(CHAIN_ENV).splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, val = line.partition("=")
        cfg[key.strip()] = val.strip()
    return cfg


def _jump_proxy():
    """iKuuu jump HTTP proxy used for every outbound probe.

    Python's urllib does not read the Windows system proxy, so a direct
    https lookup resolves DNS locally and fails for domains the local
    resolver cannot answer. Routing through the jump keeps DNS and egress
    identical to the browser's.
    """
    return _chain_cfg().get("CHAIN_HTTP_PROXY") or "http://127.0.0.1:7890"


def _http_get(url, timeout=20, via=None, headers=None):
    if via:
        opener = urllib.request.build_opener(
            urllib.request.ProxyHandler({"http": via, "https": via}))
    else:
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    req = urllib.request.Request(url, headers=headers or {"User-Agent": UA})
    opener.addheaders = [("User-Agent", UA), ("Accept", "*/*")]
    try:
        with opener.open(req, timeout=timeout) as resp:
            return resp.read().decode("utf-8", "replace")
    except Exception as exc:  # noqa: BLE001
        return "ERR:%s:%s" % (type(exc).__name__, str(exc)[:140])


def _json_get(url, timeout=20, via=None, headers=None):
    body = _http_get(url, timeout=timeout, via=via, headers=headers)
    if body.startswith("ERR:"):
        return None
    try:
        return json.loads(body)
    except Exception:  # noqa: BLE001
        return None


def _muse_post(path, payload=None, timeout=60):
    """POST to muse2api's admin API with the shared bearer key."""
    key = (_muse_env() or {}).get("MUSE2API_KEY", "")
    if not key:
        return {"error": "读不到 MUSE2API_KEY"}
    data = None
    headers = {"Authorization": "Bearer " + key}
    if payload is not None:
        data = json.dumps(payload).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request("http://127.0.0.1:%d%s" % (MUSE_PORT, path),
                                 data=data, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            body = resp.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        return {"error": "HTTP %d: %s" % (exc.code,
                                          exc.read().decode("utf-8", "replace")[:200])}
    except Exception as exc:  # noqa: BLE001
        return {"error": "%s: %s" % (type(exc).__name__, exc)}
    try:
        return json.loads(body)
    except ValueError:
        return {"error": "响应不是 JSON"}


# --------------------------------------------------------------------------
# upstream-agnostic API client
# --------------------------------------------------------------------------

def upstream_request(upstream_id, method, path, payload=None, timeout=60):
    """Call any registered upstream's admin API.

    Every upstream speaks the same contract (see upstreams.py), so the panel
    needs one client rather than one per service.
    """
    spec = upstreams.get(upstream_id)
    if not spec:
        return {"error": "未知的上游：%s" % upstream_id}
    key = upstreams.api_key_of(spec)
    if not key:
        return {"error": "读不到 %s 的访问密钥" % (spec.get("key_env") or "API Key")}
    url = upstreams.admin_base(spec) + path
    data = None
    headers = {"Authorization": "Bearer " + key}
    if payload is not None:
        data = json.dumps(payload).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            body = resp.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        return {"error": "HTTP %d: %s" % (exc.code,
                                          exc.read().decode("utf-8", "replace")[:200])}
    except Exception as exc:  # noqa: BLE001
        return {"error": "%s: %s" % (type(exc).__name__, exc)}
    try:
        return json.loads(body)
    except ValueError:
        return {"error": "响应不是 JSON"}


def upstream_accounts(upstream_id):
    """The upstream's account pool, straight from its own store on disk.

    ``accounts_file`` wins when the upstream declares one: some services keep
    their credentials outside their own directory (chatgpt2api and
    longcat2api share the deepseek2api deployment's data folder).
    """
    spec = upstreams.get(upstream_id)
    if not spec:
        return []
    explicit = spec.get("accounts_file")
    if explicit:
        path = explicit
    else:
        data_dir = spec.get("data_dir")
        if not data_dir:
            data_dir = os.path.join(spec.get("cwd") or "", "data")
        path = os.path.join(data_dir, "accounts.json")
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except Exception:  # noqa: BLE001
        return []


_UPSTREAM = os.environ.get("PANEL_UPSTREAM", "").strip() or "muse2api"

# 线程局部的「当前上游」。核验是慢操作（实测出口 + 浏览器探测），
# 期间操作者可以在页面上切换上游。如果核验结束后的停用指令按「此刻」
# 的上游发出去，就会把 A 服务的账号停用到 B 服务去。核验期间把上游
# 钉死，整轮核验从头到尾都对着同一个服务。
_UPSTREAM_LOCAL = threading.local()


def upstream_id():
    """The upstream the panel is currently pointed at."""
    pinned = getattr(_UPSTREAM_LOCAL, "id", "")
    return pinned or _UPSTREAM


@contextmanager
def pinned_upstream(upstream_id_value):
    """Pin the upstream for this thread until the block exits."""
    previous = getattr(_UPSTREAM_LOCAL, "id", "")
    _UPSTREAM_LOCAL.id = upstream_id_value or ""
    try:
        yield upstream_id_value
    finally:
        _UPSTREAM_LOCAL.id = previous


def set_upstream(upstream_id_value):
    """Point the panel at a different upstream (process-wide)."""
    global _UPSTREAM
    if not upstreams.get(upstream_id_value):
        return False
    _UPSTREAM = upstream_id_value
    os.environ["PANEL_UPSTREAM"] = upstream_id_value
    return True


def _account_store():
    """muse2api 的账号池落盘文件（含 cookie 与代理口令，管理接口不回传）。"""
    path = os.path.join(MUSE_DATA, "accounts.json")
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except Exception:  # noqa: BLE001
        return []


def _muse_get(path, timeout=30):
    """GET from muse2api's admin API with the shared bearer key."""
    key = (_muse_env() or {}).get("MUSE2API_KEY", "")
    if not key:
        return {"error": "读不到 MUSE2API_KEY"}
    req = urllib.request.Request("http://127.0.0.1:%d%s" % (MUSE_PORT, path),
                                 headers={"Authorization": "Bearer " + key})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            body = resp.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        return {"error": "HTTP %d: %s" % (exc.code,
                                          exc.read().decode("utf-8", "replace")[:200])}
    except Exception as exc:  # noqa: BLE001
        return {"error": "%s: %s" % (type(exc).__name__, exc)}
    try:
        return json.loads(body)
    except ValueError:
        return {"error": "响应不是 JSON"}


def api_key_info():
    """The service's access key and the URLs clients connect to."""
    upstream = upstream_id()
    data = upstream_request(upstream, "GET", "/apikey")
    if "error" in data:
        return data
    base_url = data.get("base_url") or ""
    if not base_url:
        # The public base is unset -> the admin page derives the host from
        # the browser. The panel cannot, so give the local address.
        spec = upstreams.get(upstream) or {}
        base_url = (spec.get("base") or "").rstrip("/") + "/v1"
    models_url = data.get("models_url") or (base_url + "/models")
    media_url = data.get("media_url") or "/v1/media/{name}"
    return {
        "upstream": upstream,
        "api_key": data.get("api_key") or "",
        "base_url": base_url,
        "models_url": models_url,
        "media_url": media_url,
    }


def api_key_rotate():
    """Generate a fresh access key. The old one stops working immediately."""
    upstream = upstream_id()
    data = upstream_request(upstream, "POST", "/apikey/rotate", {}, timeout=30)
    if "error" in data:
        return data
    return {
        "ok": bool(data.get("ok")),
        "upstream": upstream,
        "api_key": data.get("api_key") or "",
        "previous": data.get("previous") or "",
        "message": data.get("message") or "",
    }


def _muse_env():
    """Parse muse2api's own .env (MUSE2API_KEY lives there)."""
    cfg = {}
    for line in _read_text(MUSE_ENV).splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, val = line.partition("=")
        cfg[key.strip()] = val.strip()
    return cfg


# --------------------------------------------------------------------------
# exit IP discovery
# --------------------------------------------------------------------------

def _ipinfo_via_proxy(proxy_url, timeout=25):
    """Read the egress IP through an HTTP CONNECT proxy.

    Reads exactly Content-Length bytes: waiting for EOF would hang on
    keep-alive and report a false negative.
    """
    # 解析放在 try 里面。以前 host_port/port 的解析在 try 之前，
    # 一个没带 scheme 的 CHAIN_HTTP_PROXY（比如 "127.0.0.1:7890"）
    # 会直接 IndexError/ValueError，把整个四步核验炸掉。
    try:
        host_port = proxy_url.split("://", 1)[1].rstrip("/")
        host, _, port = host_port.partition(":")
        port = int(port or 80)
    except (IndexError, ValueError, AttributeError):
        return {"error": "代理地址格式不对：%r" % (proxy_url,)}
    target = "ipinfo.io"
    try:
        sock = socket.create_connection((host, port), timeout=timeout)
        sock.settimeout(timeout)
        sock.sendall(
            ("CONNECT %s:443 HTTP/1.1\r\nHost: %s:443\r\n\r\n" % (target, target)).encode())
        buf = b""
        while b"\r\n\r\n" not in buf:
            chunk = sock.recv(4096)
            if not chunk:
                break
            buf += chunk
        head = buf.split(b"\r\n", 1)[0].decode("latin1", "replace")
        if " 200 " not in head:
            return {"error": "proxy refused CONNECT: %s" % head.strip()}
        ctx = ssl.create_default_context()
        tls = ctx.wrap_socket(sock, server_hostname=target)
        tls.settimeout(timeout)
        tls.sendall(
            ("GET /json HTTP/1.1\r\nHost: %s\r\nUser-Agent: panel\r\n"
             "Accept: application/json\r\nConnection: close\r\n\r\n" % target).encode())
        data = b""
        while b"\r\n\r\n" not in data:
            chunk = tls.recv(65536)
            if not chunk:
                break
            data += chunk
        header, _, rest = data.partition(b"\r\n\r\n")
        clen = None
        for line in header.decode("latin1", "replace").split("\r\n")[1:]:
            if line.lower().startswith("content-length:"):
                clen = int(line.split(":", 1)[1].strip())
        body = rest
        if clen is not None:
            while len(body) < clen:
                chunk = tls.recv(65536)
                if not chunk:
                    break
                body += chunk
            body = body[:clen]
        return json.loads(body.decode("utf-8", "replace"))
    except Exception as exc:  # noqa: BLE001
        return {"error": "%s: %s" % (type(exc).__name__, exc)}


def exit_ip(proxy_url=None):
    """Current egress IP and geo, through the chain relay by default."""
    proxy = proxy_url or ("http://%s:%d" % RELAY_LISTEN)
    info = _ipinfo_via_proxy(proxy)
    if info and "error" not in info and info.get("ip"):
        return {
            "ip": info.get("ip"),
            "country_code": info.get("country"),
            "country": info.get("country"),
            "city": info.get("city"),
            "region": info.get("region"),
            "org": info.get("org"),
            "timezone": info.get("timezone"),
            "source": "ipinfo.io",
        }
    # Fallback: ip-api over the same proxy.
    data = _json_get(
        "http://ip-api.com/json/?fields=query,country,countryCode,city,regionName,org,as,isp,proxy,hosting",
        timeout=25, via=proxy)
    if data and data.get("query"):
        return {
            "ip": data.get("query"),
            "country_code": data.get("countryCode"),
            "country": data.get("country"),
            "city": data.get("city"),
            "region": data.get("regionName"),
            "org": data.get("org"),
            "timezone": None,
            "source": "ip-api.com",
        }
    return {"error": info.get("error") if isinstance(info, dict) else "egress probe failed"}


# --------------------------------------------------------------------------
# risk scoring
# --------------------------------------------------------------------------

def _yes(value):
    """Interpret proxycheck.io style string flags ("yes"/"no").

    Python truthiness would read the string "no" as True, so every flag coming
    from proxycheck.io has to be normalised explicitly.
    """
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        return value.strip().lower() in ("yes", "true", "1")
    return bool(value)


def _probe_proxycheck(ip):
    # The api. subdomain was decommissioned and no longer has a DNS record;
    # the API lives on the apex domain now.
    data = _json_get(
        "https://proxycheck.io/v2/%s?vpn=1&asn=1&risk=1" % ip,
        timeout=25, via=_jump_proxy())
    if not data or data.get("status") != "ok":
        return None
    # The current API returns the record under the IP as a top-level key; the
    # retired api. host used to wrap it in a "data" object. Accept both.
    container = data.get("data") if isinstance(data.get("data"), dict) else data
    node = container.get(ip) or {}
    if not node:
        return None
    node_type = str(node.get("type") or "").strip()
    # The keyless tier omits "vpn" for clean IPs and only returns "type",
    # so the type is the field that actually carries the VPN verdict.
    vpn_flag = _yes(node.get("vpn")) or node_type.lower() == "vpn"
    fraud = node.get("fraud_score")
    try:
        fraud = int(fraud) if fraud is not None else None
    except (TypeError, ValueError):
        fraud = None
    return {
        "proxy": node.get("proxy"),
        "vpn": "yes" if vpn_flag else "no",
        "tor": node.get("tor"),
        "type": node_type,
        "risk": node.get("risk"),
        "fraud_score": fraud,
        "asn": node.get("asn"),
        "org": node.get("organisation") or node.get("org"),
    }


def _probe_ipapi(ip):
    data = _json_get(
        "http://ip-api.com/json/%s?fields=status,message,country,countryCode,city,regionName,"
        "org,as,isp,proxy,hosting,mobile" % ip, timeout=25, via=_jump_proxy())
    if not data or data.get("status") != "success":
        return None
    return {
        "country_code": data.get("countryCode"),
        "country": data.get("country"),
        "city": data.get("city"),
        "region": data.get("regionName"),
        "org": data.get("org"),
        "asn": data.get("as"),
        "isp": data.get("isp"),
        "proxy": data.get("proxy"),
        "hosting": data.get("hosting"),
        "mobile": data.get("mobile"),
    }


def _probe_ipwhois(ip):
    """ipwho.is - country / city / ASN / ISP / timezone.

    Its free tier carries no `security` block, so it complements rather than
    replaces proxycheck.io; it is the more accurate geo source though.
    """
    data = _json_get("https://ipwho.is/%s" % ip, timeout=25, via=_jump_proxy())
    if not data or not data.get("success"):
        return None
    conn = data.get("connection") or {}
    tz = data.get("timezone") or {}
    return {
        "country_code": data.get("country_code"),
        "country": data.get("country"),
        "city": data.get("city"),
        "region": data.get("region"),
        "asn": conn.get("asn"),
        "org": conn.get("org"),
        "isp": conn.get("isp"),
        "domain": conn.get("domain"),
        "timezone": tz.get("id"),
    }


def _probe_scamalytics(ip):
    body = _http_get("https://scamalytics.com/ip/%s" % ip, timeout=25, via=_jump_proxy())
    if not body or body.startswith("ERR:"):
        return None
    m = re.search(r"Fraud Score:\s*(\d+)", body)
    if not m:
        return None
    return {"fraud_score": int(m.group(1))}


def _probe_blocklist(ip):
    body = _http_get("https://blocklist.de/api.php?ip=%s" % ip, timeout=25, via=_jump_proxy())
    if not body or body.startswith("ERR:"):
        return None
    m = re.search(r"([\d,]+)\s+entries found", body)
    if not m:
        # 页面结构变了 / 服务返回了别的东西——这是「测不到」，不是
        # 「没有黑名单」。当成 0 命中就是把源站故障说成合规。
        return None
    return {"hits": int(m.group(1).replace(",", ""))}


def check_ip(ip=None):
    """Muse eligibility + risk verdict for one IP (defaults to current exit)."""
    current = exit_ip() if not ip else None
    if not ip:
        if "error" in current:
            return {"error": current["error"]}
        ip = current["ip"]
    else:
        # 手输的 IP 会被拼进五个查询源的 URL。先校验，别让任意文本
        # 进去（顺便也挡住注入）。
        ip = _valid_ipv4(str(ip).strip())
        if not ip:
            return {"error": "这不是一个合法的 IPv4 地址"}

    # The five risk sources are independent and each may take up to its
    # timeout; run them concurrently so one slow source cannot dominate.
    probes = {
        "ipapi": _probe_ipapi,
        "ipwhois": _probe_ipwhois,
        "proxycheck": _probe_proxycheck,
        "scamalytics": _probe_scamalytics,
        "blocklist": _probe_blocklist,
    }
    results = {}
    with ThreadPoolExecutor(max_workers=len(probes)) as pool:
        futures = {name: pool.submit(fn, ip) for name, fn in probes.items()}
        for name, fut in futures.items():
            try:
                results[name] = fut.result(timeout=40)
            except Exception:  # noqa: BLE001
                results[name] = None
    ipapi = results.get("ipapi")
    ipwhois = results.get("ipwhois")
    proxycheck = results.get("proxycheck")
    scamalytics = results.get("scamalytics")
    blocklist = results.get("blocklist")

    country_code = ""
    if ipwhois:
        country_code = (ipwhois.get("country_code") or "").upper()
    if not country_code and ipapi:
        country_code = (ipapi.get("country_code") or "").upper()
    # Cross-check: two independent geo sources disagreeing is worth surfacing.
    geo_conflict = bool(
        ipapi and ipwhois
        and (ipapi.get("country_code") or "").upper() not in ("", country_code)
        and (ipapi.get("country_code") or "").upper() != country_code)

    hosting = bool(ipapi.get("hosting")) if ipapi else False
    is_proxy = bool(ipapi.get("proxy")) if ipapi else False
    vpn = _yes(proxycheck.get("vpn")) if proxycheck else False
    # 欺诈分：两个源各算各的，取最大的那个。
    # 以前用 `or` 串联，scamalytics 读到 0（干净）时是假值，会被
    # proxycheck 的值盖过去——主源明明说干净，却按次源报了风险。
    fraud_scores = [s for s in (
        (scamalytics or {}).get("fraud_score"),
        (proxycheck or {}).get("fraud_score"),
    ) if isinstance(s, (int, float))]
    fraud = int(max(fraud_scores)) if fraud_scores else 0
    # blocklist 测不到时是 None，不是 0——别把「没测到」当成「0 条拉黑」。
    hits = (blocklist or {}).get("hits")
    hits = int(hits) if isinstance(hits, (int, float)) else 0
    blocklist_unmeasured = blocklist is None

    # Hard risks decide the verdict. "hosting" is only advisory: every static
    # residential proxy segment carries a datacenter flag in the IP databases,
    # so vetoing on it would flag a healthy residential exit as unsafe.
    hard = []
    soft = []
    penalty = 0
    if hosting:
        penalty += 15
        soft.append("IP 段被标记为托管段（静态住宅代理常见；Muse 主要看地区与账号行为）")
    if geo_conflict:
        soft.append("两个地理数据源的国家码不一致")
    if is_proxy:
        penalty += 30
        hard.append("被标记为代理")
    if vpn:
        penalty += 30
        hard.append("被标记为 VPN")
    if fraud:
        penalty += min(40, int(fraud))
        hard.append("欺诈分 %s" % fraud)
    if hits:
        penalty += min(30, int(hits) * 10)
        hard.append("拉黑记录 %s 条" % hits)
    if blocklist_unmeasured:
        # 拉黑源没读到 ≠ 没有拉黑记录。记成提示，别在结论里说「均为 0」。
        soft.append("拉黑数据源未响应，本项未核对")

    score = max(0, 100 - penalty)
    eligible = country_code in MUSE_REGIONS

    if not eligible:
        verdict = "not_eligible"
        headline = "%s 不在 Muse 可用地区（%s）" % (
            country_code or "未知", "/".join(MUSE_REGIONS))
    elif hard:
        verdict = "risky"
        headline = "%s 地区合规，但存在风险：%s" % (country_code, "、".join(hard))
    else:
        verdict = "compliant"
        if blocklist_unmeasured:
            headline = "%s 地区合规，代理 / VPN / 欺诈分均为 0（拉黑项未核对）" % country_code
        else:
            headline = "%s 地区合规，代理 / VPN / 欺诈分 / 拉黑项均为 0" % country_code

    return {
        "ip": ip,
        "country_code": country_code,
        "country": (ipwhois or {}).get("country") or (ipapi or {}).get("country"),
        "city": (ipwhois or {}).get("city") or (ipapi or {}).get("city"),
        "region": (ipwhois or {}).get("region") or (ipapi or {}).get("region"),
        "org": (ipwhois or {}).get("org") or (ipapi or {}).get("org") or (proxycheck or {}).get("org"),
        "asn": (ipwhois or {}).get("asn") or (ipapi or {}).get("asn") or (proxycheck or {}).get("asn"),
        "isp": (ipwhois or {}).get("isp") or (ipapi or {}).get("isp"),
        "timezone": (ipwhois or {}).get("timezone") or (current or {}).get("timezone"),
        "hosting": hosting,
        "proxy": is_proxy,
        "muse_eligible": eligible,
        "muse_regions": list(MUSE_REGIONS),
        "risk": {
            "ipwhois": ipwhois,
            "proxycheck": proxycheck,
            "ipapi": ipapi,
            "scamalytics": scamalytics,
            "blocklist": blocklist,
        },
        "score": score,
        "verdict": verdict,
        "headline": headline,
        "reasons": hard,
        "notes": soft,
    }


# --------------------------------------------------------------------------
# static-overseas exit + muse2api safety
# --------------------------------------------------------------------------

def _valid_ipv4(value):
    """Accept only a plain dotted-quad IPv4 string."""
    text = (value or "").strip()
    if not re.match(r"^\d{1,3}(\.\d{1,3}){3}$", text):
        return ""
    parts = text.split(".")
    for part in parts:
        if len(part) > 1 and part.startswith("0"):
            return ""
        if int(part) > 255:
            return ""
    return text


def _sample_exit_ip(proxy_url, timeout=25):
    """Read the egress IP through one proxy, with echo-service fallbacks.

    ip-api is the primary source: plain HTTP, so there is no TLS handshake to
    fail, and it does not rate-limit a shared static exit the way ipinfo.io
    does (429 on the very IP we are checking).
    """
    data = _json_get(
        "http://ip-api.com/json/?fields=query", timeout=timeout, via=proxy_url)
    ip = _valid_ipv4((data or {}).get("query"))
    if ip:
        return ip
    info = _ipinfo_via_proxy(proxy_url, timeout=timeout)
    ip = _valid_ipv4((info or {}).get("ip"))
    if ip:
        return ip
    body = _http_get("https://ifconfig.me/ip", timeout=timeout, via=proxy_url)
    if body and not body.startswith("ERR:"):
        return _valid_ipv4(body)
    return ""


def static_exit_check(rounds=3, gap=1.2, exit_data=None):
    """Verify the egress really is a static overseas (Japan) IP.

    "Static" cannot be read off a single lookup - it is proven by sampling the
    egress several times: a rotating or session-bound exit changes between
    samples, a static one never does.

    Three outcomes, not two. Sampling can fail (the chain relay is down, the
    echo service rate-limits us); that is "unmeasurable", which is NOT the
    same as "not static". Reporting a dead link as a rotating IP would cry
    wolf, and a false alarm on the safety page reads as "the account is
    unsafe" when the truth is "we could not look".

    exit_data lets the caller pass an already-probed exit so we do not spend
    a second, equally flaky request on the very same question.
    """
    cfg = _chain_cfg()
    configured = cfg.get("CHAIN_SOCKS_HOST", "")
    relay = "http://%s:%d" % RELAY_LISTEN

    samples = []
    for attempt in range(2):
        samples = []
        for index in range(rounds):
            ip = _sample_exit_ip(relay)
            if not ip:
                # one network hiccup must not spoil a whole round - retry
                # the same round once before giving up on it
                time.sleep(0.8)
                ip = _sample_exit_ip(relay)
            if ip:
                samples.append(ip)
            if index + 1 < rounds:
                time.sleep(gap)
        if samples:
            break
        # nothing came back - give the relay one more chance before we call
        # the measurement a failure
        if attempt == 0:
            time.sleep(2.0)

    current = exit_data or exit_ip()
    country = (current.get("country_code") or "").upper()
    country_known = bool(country)
    unique = sorted(set(samples))
    collected = len(samples)
    # Three independent unknowns: no sample at all, only one sample, and no
    # country. Any of them means "could not measure", never "not compliant".
    unmeasurable = collected < 2 or not country_known
    is_static = (not unmeasurable) and len(unique) == 1
    matches_configured = bool(configured) and bool(unique) and unique[0] == configured
    is_overseas = country_known and country != "CN"
    # No pinned country means "any region Muse serves"; a pinned country
    # narrows it further for deployments that need one specific region.
    country_ok = ((country == REQUIRED_COUNTRY if REQUIRED_COUNTRY
                   else country in MUSE_REGIONS) if country_known else False)

    reasons = []
    notes = []
    if collected == 0:
        reasons.append("读不到出口 IP（链路或回显服务不可用）")
    elif collected < 2:
        reasons.append("只采到 %d 次出口 IP，不足以判定是否静态" % collected)
    elif not is_static:
        reasons.append("出口 IP 在 %d 次采样中变化（%s），不是静态 IP"
                       % (collected, " / ".join(unique)))
    elif collected < rounds:
        notes.append("有 %d 次采样未取到，已用 %d 次成功采样判定静态"
                     % (rounds - collected, collected))
    if not country_known:
        reasons.append("读不到出口的国家信息，无法判定地区")
    else:
        if not is_overseas:
            reasons.append("出口不在海外（国家码 %s）" % country)
        if not country_ok:
            reasons.append("出口国家是 %s，要求 %s"
                           % (country,
                              REQUIRED_COUNTRY or "Muse 支持地区 %s" % ("/".join(MUSE_REGIONS),)))

    return {
        "required_country": REQUIRED_COUNTRY,
        "sample_rounds": rounds,
        "samples": samples,
        "unique": unique,
        "measured": collected >= 2,
        "unmeasurable": unmeasurable,
        "is_static": is_static,
        "is_overseas": is_overseas,
        "country_code": country,
        "country_known": country_known,
        "country_ok": country_ok,
        "configured_node": configured,
        "matches_configured_node": matches_configured,
        "ok": bool(samples) and is_static and is_overseas and country_ok,
        "reasons": reasons,
        "notes": notes,
    }


def muse2api_safety(exit_data=None, static_data=None):
    """Judge whether the current upstream is safe to run on this egress."""
    upstream = upstream_id()
    spec = upstreams.get(upstream) or {}
    port = _port_of(spec)
    label = spec.get("label") or upstream
    result = {
        "verdict": "unknown",
        "headline": "",
        "service_running": False,
        "browser_running": False,
        "upstream": upstream,
        "exit_ip": (exit_data or {}).get("ip") or "",
        "accounts": [],
        "issues": [],
        "notes": [],
        "confirmations": [],
    }

    if not port or not _port_open("127.0.0.1", port):
        result["verdict"] = "bad"
        result["headline"] = "%s 服务未运行（%s 端口无监听）" % (label, port)
        result["issues"].append("服务未启动，请在「服务控制」页启动")
        return result
    result["service_running"] = True

    if not upstreams.api_key_of(spec):
        result["verdict"] = "bad"
        result["headline"] = "读不到 %s 的访问密钥，无法校验" % label
        result["issues"].append("%s 的密钥未配置" % label)
        return result

    data = upstream_request(upstream, "GET", "/status", timeout=40)
    if not data or "error" in data:
        result["verdict"] = "bad"
        result["headline"] = "无法读取 %s 的管理接口" % label
        result["issues"].append("管理接口无响应")
        return result

    result["browser_running"] = bool(data.get("browser_running"))
    exit_now = result["exit_ip"]
    if not exit_now:
        # Standalone call (GET /api/muse2api) arrives without exit_data.
        # Measure the egress ourselves, otherwise the "exit matches" check
        # below would pass vacuously and the UI would claim a verification
        # that never happened.
        probe = exit_ip()
        exit_now = probe.get("ip") or ""
        result["exit_ip"] = exit_now
    now = time.time()

    for account in data.get("accounts") or []:
        pstatus = account.get("proxy_status") or {}
        quota = account.get("quota") or {}
        expires = float(account.get("expires_at") or 0)
        session_left = expires - now if expires else 0
        issues = []
        notes = []
        # exit_ip_match 三态：True 相符 / False 不符 / None 测不到。
        # 测不到的时候绝不能算「相符」——那会让整个账号在没有核验过的
        # 情况下报「安全」，正是这个项目反复强调要避免的假绿。
        if exit_now:
            exit_match = (pstatus.get("exit_ip") == exit_now)
        else:
            exit_match = None
        checks = {
            "enabled": bool(account.get("enabled")),
            "session_ok": bool(account.get("ok")),
            "essential_cookies": bool(account.get("essential_ok")),
            "proxy_configured": bool(pstatus.get("proxy_configured")),
            "proxy_reachable": bool(pstatus.get("proxy_reachable")),
            "exit_ip_match": exit_match,
            "session_valid": expires > now,
        }
        if not checks["enabled"]:
            issues.append("账号已停用")
        if not checks["session_ok"]:
            issues.append("Muse 会话校验未通过")
        if not checks["essential_cookies"]:
            issues.append("关键 Cookie 不完整")
        if not checks["proxy_configured"]:
            issues.append("未配置代理")
        elif not checks["proxy_reachable"]:
            issues.append("代理不可达")
        if exit_match is False:
            issues.append("账号出口 %s 与当前出口 %s 不一致"
                          % (pstatus.get("exit_ip") or "?", exit_now))
        elif exit_match is None:
            # 测不到 ≠ 不安全，但也不能说出口「正常」。记成提示。
            notes.append("测不到当前出口 IP，无法核对账号出口是否一致")
        if expires and session_left < SESSION_WARN_SECONDS:
            issues.append("会话将在 %.1f 小时后过期" % (session_left / 3600))
        used = quota.get("weekly_used_pct")
        extra_used = quota.get("extra_used_pct")
        extra_left = quota.get("extra_left") or ""
        extra_never = quota.get("extra_expires") == "never"
        # The weekly allowance and the additional credits are two separate
        # pools. Running the weekly one out does not mean the account is
        # spent - the additional credits never expire, so they are what
        # actually decides whether generation still works.
        extra_available = bool(extra_left) and (
            not isinstance(extra_used, int) or extra_used < 100)
        if isinstance(used, int) and used >= 100:
            if extra_available:
                notes.append("周限额已用满（%d%%），但额外额度仍有余量（%s）"
                             % (used, extra_left))
            else:
                issues.append("周限额已用满（%d%%），且额外额度也已耗尽" % used)
        elif isinstance(used, int) and used >= 80:
            notes.append("周限额已用 %d%%" % used)

        result["accounts"].append({
            "id": account.get("id"),
            "label": account.get("label") or account.get("id"),
            "checks": checks,
            "session_left_seconds": int(session_left) if expires else 0,
            "weekly_used_pct": used,
            "weekly_reset": quota.get("weekly_reset") or "",
            "quota_plan": quota.get("plan") or "",
            "extra_used_pct": extra_used,
            "extra_left": extra_left,
            "extra_expires": "never" if extra_never else "",
            "account_exit_ip": pstatus.get("exit_ip") or "",
            "issues": issues,
            "notes": notes,
            "ok": not issues,
        })

    hard = []
    soft = []
    for account in result["accounts"]:
        hard.extend(account["issues"])
        soft.extend(account["notes"])

    if static_data:
        if static_data.get("ok"):
            result["confirmations"].append(
                "出口为静态 %s IP（%s）" % (static_data.get("required_country"),
                                          " / ".join(static_data.get("unique") or [])))
        elif static_data.get("unmeasurable"):
            # 测不到 ≠ 不安全。链路不可达时只能说「没测到」，不能把
            # 「没测到」说成「有风险」——那是假警报，比坏消息更糟。
            soft.append("无法判定出口是否静态：%s"
                        % "；".join(static_data.get("reasons") or []))
        else:
            hard.extend(static_data.get("reasons") or [])
    if exit_data:
        if exit_data.get("verdict") == "not_eligible":
            hard.append("出口地区不在 Muse 白名单")
        elif exit_data.get("verdict") == "risky":
            hard.extend(exit_data.get("reasons") or [])
    if not result["browser_running"]:
        soft.append("无头浏览器未运行，生成任务会失败")
    if not result["accounts"]:
        soft.append("muse2api 账号池为空")
    for account in result["accounts"]:
        if not account["ok"]:
            continue
        if account["checks"].get("exit_ip_match") is True:
            result["confirmations"].append(
                "%s 会话、Cookie、代理出口均正常（剩余 %.1f 小时）"
                % (account["label"], account["session_left_seconds"] / 3600))
        else:
            # 出口没核对成，就别写「代理出口均正常」。
            result["confirmations"].append(
                "%s 会话、Cookie 正常；出口未能核对（剩余 %.1f 小时）"
                % (account["label"], account["session_left_seconds"] / 3600))

    result["issues"] = hard
    result["notes"] = soft
    if hard:
        result["verdict"] = "bad"
        result["headline"] = "%s 当前不安全：%s" % (label, "、".join(hard[:3]))
    elif soft:
        result["verdict"] = "warn"
        result["headline"] = "%s 可用，但有 %d 项提示" % (label, len(soft))
    else:
        result["verdict"] = "safe"
        result["headline"] = "%s 安全：出口、会话、代理、额度全部正常" % label
    return result


def exit_overview():
    """Current egress: compliance verdict + static check + muse2api safety."""
    ipdata = check_ip()
    if "error" in ipdata:
        return {"error": ipdata["error"]}
    # Reuse the exit we already probed: a second probe of the same question
    # is another chance to fail (and another chance to lie).
    static_data = static_exit_check(exit_data=ipdata)
    ipdata["static_exit"] = static_data
    ipdata["muse2api"] = muse2api_safety(exit_data=ipdata, static_data=static_data)
    return ipdata


# --------------------------------------------------------------------------
# vendor catalogue
# --------------------------------------------------------------------------

def catalog():
    """Static-residential nodes from the vendor, annotated with Muse eligibility."""
    if ipdeep_catalog is None:
        return {"error": "ipdeep_catalog module unavailable"}
    try:
        rows = ipdeep_catalog.collect()
    except Exception as exc:  # noqa: BLE001
        return {"error": "%s: %s" % (type(exc).__name__, exc)}
    if not rows:
        return {"error": "catalogue fetch returned no nodes"}

    for row in rows:
        row["muse_ok"] = row.get("country") in MUSE_REGIONS

    eligible = sorted(
        [r for r in rows if r["muse_ok"]],
        key=lambda r: (r["price"], r["country"], r["city"]))
    ineligible = sorted(
        [r for r in rows if not r["muse_ok"]],
        key=lambda r: (r["price"], r["country"], r["city"]))

    current = exit_ip()
    current_ip = current.get("ip")

    return {
        "fetched_at": int(time.time()),
        "total": len(rows),
        "eligible_count": len(eligible),
        "nodes": eligible + ineligible,
        "current": {
            "ip": current_ip,
            "country_code": current.get("country_code"),
            "city": current.get("city"),
        } if current_ip else None,
    }


# --------------------------------------------------------------------------
# IPDEEP upstream credentials (the two copy formats the vendor hands out)
# --------------------------------------------------------------------------

# The IPDEEP portal's "switch format" dialog offers exactly two layouts, and
# both have to be pasteable:
#   主机:端口:用户名:密码   e.g. 1.2.3.4:1080:ipdeep-abc:xyz
#   用户名:密码@主机:端口   e.g. ipdeep-abc:xyz@1.2.3.4:1080
IPDEEP_FORMATS = (
    ("host-port-user-pass", "主机:端口:用户名:密码"),
    ("user-pass-host-port", "用户名:密码@主机:端口"),
)

_PROXY_SCHEMES = ("socks5h://", "socks5://", "socks4://", "http://", "https://")


def _mask_user(value):
    """Keep just enough of a username to recognise the sub-account."""
    value = (value or "").strip()
    if not value:
        return ""
    if len(value) <= 5:
        return "*" * len(value)
    return "%s…%s" % (value[:3], value[-2:])


def _mask_secret(value):
    value = value or ""
    return "（%d 字符）" % len(value) if value else "（空）"


def _parse_ipdeep_fields(text):
    """Split pasted node info into host / port / user / password.

    Both vendor layouts normalise here:
      主机:端口:用户名:密码   e.g. 1.2.3.4:1080:ipdeep-abc:xyz
      用户名:密码@主机:端口   e.g. ipdeep-abc:xyz@1.2.3.4:1080

    A password may contain ':' or '@' without breaking the split: the
    username/password boundary is always the FIRST separator, and the
    host/port boundary is always the LAST one.
    """
    raw = (text or "").strip().strip('"').strip("'").strip()
    if not raw:
        return {"ok": False, "message": "没有内容可解析"}

    lowered = raw.lower()
    for scheme in _PROXY_SCHEMES:
        if lowered.startswith(scheme):
            raw = raw[len(scheme):].strip()
            break

    if "@" in raw:
        cred, _, hostport = raw.rpartition("@")
        if ":" not in cred:
            return {"ok": False,
                    "message": "「用户名:密码@主机:端口」里用户名与密码之间缺少 ':'"}
        user, _, password = cred.partition(":")
        host, _, port = hostport.rpartition(":")
        fmt = "user-pass-host-port"
    else:
        # 主机:端口:用户名:密码 —— 只切前三个 ':'，密码原样保留。
        # IPv6 主机要先摘掉方括号，否则它自己的 ':' 会被当成分隔符。
        host = ""
        rest = raw
        if rest.startswith("["):
            end = rest.find("]")
            if end < 0:
                return {"ok": False, "message": "IPv6 主机的方括号没有闭合"}
            host = rest[1:end]
            rest = rest[end + 1:]
            if not rest.startswith(":"):
                return {"ok": False, "message": "IPv6 主机后面缺端口"}
            rest = rest[1:]
        parts = rest.split(":", 3)
        if host:
            # 主机已经摘出来了，剩下的是 端口:用户名:密码
            if len(parts) < 3:
                return {"ok": False,
                        "message": "格式不认：应为「主机:端口:用户名:密码」四段"}
            port, user, password = parts
        else:
            if len(parts) < 4:
                if len(parts) == 3:
                    return {"ok": False,
                            "message": "缺密码：应为「主机:端口:用户名:密码」四段"}
                return {"ok": False,
                        "message": "格式不认：既没有 '@'，也不够四段（主机:端口:用户名:密码）"}
            host, port, user, password = parts
        fmt = "host-port-user-pass"

    host = host.strip()
    if host.startswith("[") and host.endswith("]"):
        host = host[1:-1]
    port = port.strip()
    user = user.strip()
    password = password.strip()

    if not host:
        return {"ok": False, "message": "主机为空"}
    if not port.isdigit() or not 1 <= int(port) <= 65535:
        return {"ok": False, "message": "端口不合法：%r" % port}
    if not user:
        return {"ok": False, "message": "用户名为空"}

    return {"ok": True, "format": fmt, "host": host, "port": port,
            "user": user, "password": password}


def parse_ipdeep_proxy(text):
    """Preview a paste without leaking it: the password never leaves memory."""
    parsed = _parse_ipdeep_fields(text)
    if not parsed.get("ok"):
        return parsed
    return {
        "ok": True,
        "format": parsed["format"],
        "format_label": dict(IPDEEP_FORMATS).get(parsed["format"], parsed["format"]),
        "host": parsed["host"],
        "port": parsed["port"],
        "user_masked": _mask_user(parsed["user"]),
        "password_masked": _mask_secret(parsed["password"]),
    }


def _write_chain_cfg(cfg):
    """Write data/chain.env back, keeping the relay/jump keys intact."""
    os.makedirs(DATA, exist_ok=True)
    lines = [
        "# Chain relay config for muse2api",
        "# client -> 127.0.0.1:17891 -> iKuuuVPN(7890) -> IPDEEP SOCKS5 -> target",
    ]
    for key in sorted(cfg):
        lines.append("%s=%s" % (key, cfg[key]))
    # Same newline convention the launcher uses (CRLF on Windows).
    with open(CHAIN_ENV, "w", encoding="utf-8") as fh:
        fh.write("\n".join(lines) + "\n")


def ipdeep_status():
    """The configured upstream node, credentials masked."""
    cfg = _chain_cfg()
    host = (cfg.get("CHAIN_SOCKS_HOST") or "").strip()
    return {
        "configured": bool(host),
        "host": host,
        "port": (cfg.get("CHAIN_SOCKS_PORT") or "").strip(),
        "user_masked": _mask_user(cfg.get("CHAIN_SOCKS_USER") or ""),
        "password_set": bool((cfg.get("CHAIN_SOCKS_PASS") or "").strip()),
        "env_file": "data/chain.env",
        "formats": [{"id": k, "label": v} for k, v in IPDEEP_FORMATS],
    }


def apply_ipdeep_proxy(text, restart=True):
    """Store pasted node info in data/chain.env and restart the relay.

    The relay reads its credentials from the environment at start-up, so a
    new node only takes effect after a restart - hence the default.
    """
    parsed = _parse_ipdeep_fields(text)
    if not parsed.get("ok"):
        return parsed

    cfg = _chain_cfg()
    cfg["CHAIN_SOCKS_HOST"] = parsed["host"]
    cfg["CHAIN_SOCKS_PORT"] = parsed["port"]
    cfg["CHAIN_SOCKS_USER"] = parsed["user"]
    cfg["CHAIN_SOCKS_PASS"] = parsed["password"]
    _write_chain_cfg(cfg)

    result = parse_ipdeep_proxy(text)
    result["applied"] = True
    result["restarted"] = False
    result["upstream_reachable"] = None
    result["message"] = "已写入 data/chain.env"

    if restart:
        svc = service_restart("chain")
        result["restarted"] = bool(svc.get("ok"))
        result["message"] += (
            "，链式中继已重启" if svc.get("ok")
            else "，链式中继重启失败：%s" % (svc.get("message") or "未知错误"))
        fresh = _chain_cfg()
        result["upstream_reachable"] = _upstream_reachable(
            fresh.get("CHAIN_SOCKS_HOST", ""),
            int(fresh.get("CHAIN_SOCKS_PORT", "1080") or 1080),
            fresh.get("CHAIN_SOCKS_USER", ""),
            fresh.get("CHAIN_SOCKS_PASS", ""),
            fresh.get("CHAIN_HTTP_PROXY") or "http://127.0.0.1:7890")
        if result["upstream_reachable"] is False:
            result["message"] += "；上游节点暂时连不通（凭据或节点本身的问题）"
    return result


# --------------------------------------------------------------------------
# muse2api 出口开关：让 muse2api 走 IPDEEP 静态住宅，还是直连
# --------------------------------------------------------------------------

RELAY_URL = "http://%s:%d" % RELAY_LISTEN


def static_switch_state():
    """The muse2api static-IP switch: is it on, and do the accounts follow it?

    The switch IS the upstream's egress policy (upstreams.json):
      static - every enabled account must egress through the chain relay
      none   - direct connection; no static expectations, no auto-disable
    One source of truth, so the watchdog can never disagree with the page.

    Only meaningful while the panel points at muse2api; other upstreams
    report ``supported: False``.
    """
    if upstream_id() != "muse2api":
        return {"supported": False, "upstream": upstream_id()}
    policy = upstreams.egress_of("muse2api")
    accounts = []
    for account in _account_store():
        if not account.get("enabled"):
            continue
        server = (account.get("proxy") or {}).get("server") or ""
        accounts.append({
            "id": account.get("id"),
            "label": account.get("label") or account.get("id"),
            "server": server,
            "aligned": server == RELAY_URL,
        })
    cfg = _chain_cfg()
    return {
        "supported": True,
        "upstream": "muse2api",
        "on": policy == "static",
        "policy": policy,
        "relay_url": RELAY_URL,
        "relay_alive": _port_open(*RELAY_LISTEN),
        "node": (cfg.get("CHAIN_SOCKS_HOST") or "").strip() or None,
        "accounts": accounts,
        "unaligned_count": sum(1 for a in accounts if not a["aligned"]),
    }


def set_static_switch(on):
    """Flip the switch: route muse2api through the IPDEEP chain, or direct.

    ON  - every enabled account's proxy is pointed at the chain relay
         (client -> relay -> iKuuu -> IPDEEP static residential). The relay
         is brought up if it is down: an account pointed at a dead relay
         falls back to the system proxy, which is exactly what the switch
         promises not to do.
    OFF - the enabled accounts' proxies are cleared, so muse2api connects
         directly. The accounts come back as "untested" - a cleared proxy
         must be re-tested before it serves traffic again.

    Returns the new state plus what was actually patched.
    """
    value = bool(on)
    if upstream_id() != "muse2api":
        return {"ok": False, "supported": False,
                "message": "出口开关只对 muse2api 生效"}
    policy = "static" if value else "none"
    if upstreams.set_egress("muse2api", policy) is False:
        return {"ok": False,
                "message": "出口策略写入失败：upstreams.json 不可写"}

    relay_alive = _port_open(*RELAY_LISTEN)
    relay_started = False
    if value and not relay_alive:
        svc = service_start("chain")
        relay_started = bool(svc.get("ok"))
        relay_alive = _port_open(*RELAY_LISTEN)

    updated, failed = [], []
    for account in _account_store():
        if not account.get("enabled"):
            continue
        aid = account.get("id")
        label = account.get("label") or aid
        server = (account.get("proxy") or {}).get("server") or ""
        if value:
            if server == RELAY_URL:
                continue  # already on the chain; don't disturb a working account
            payload = {"proxy": {"server": RELAY_URL}}
        else:
            if not server:
                continue
            payload = {"proxy": None}
        res = upstream_request("muse2api", "PATCH", "/accounts/%s" % aid,
                               payload, timeout=30)
        if "error" in res:
            failed.append("%s：%s" % (label, res.get("error")))
        else:
            updated.append(label)

    state = static_switch_state()
    state["ok"] = not failed
    state["relay_started"] = relay_started
    state["updated"] = updated
    state["failed"] = failed
    state["message"] = (
        "已切换到「%s」：%d 个账号已更新代理%s"
        % ("使用 IPDEEP 静态 IP" if value else "直连",
           len(updated),
           ("；%d 个失败" % len(failed)) if failed else "，无需变动账号已跳过")
    )
    if value and state["unaligned_count"]:
        state["message"] += "，仍有 %d 个账号未对齐（见下方清单）" % state["unaligned_count"]
    if not value:
        state["message"] += "；被清空代理的账号需重新测试后才提供服务"
    return state


# --------------------------------------------------------------------------
# jump hop + chain health
# --------------------------------------------------------------------------

def _port_open(host, port, timeout=1.5):
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def hop():
    """iKuuu jump state plus the three-layer chain health."""
    cfg = _chain_cfg()
    jump_proxy = cfg.get("CHAIN_HTTP_PROXY") or "http://127.0.0.1:7890"

    jump_port = int(jump_proxy.rsplit(":", 1)[1] or 7890)

    relay_alive = _port_open(*RELAY_LISTEN)
    jump_alive = _port_open("127.0.0.1", jump_port)

    upstream_reachable = False
    if jump_alive:
        upstream_reachable = _upstream_reachable(
            cfg.get("CHAIN_SOCKS_HOST", ""), int(cfg.get("CHAIN_SOCKS_PORT", "1080") or 1080),
            cfg.get("CHAIN_SOCKS_USER", ""), cfg.get("CHAIN_SOCKS_PASS", ""), jump_proxy)

    # ipinfo.io rate-limits the very exit being probed (429), so read it
    # through exit_ip()'s ipinfo -> ip-api fallback like the other probes.
    # Reading one source made a healthy jump look like a mainland exit.
    jump_exit = {}
    probe_error = ""
    if jump_alive:
        try:
            info = exit_ip(jump_proxy)
        except Exception as exc:  # noqa: BLE001
            info = {"error": "%s: %s" % (type(exc).__name__, exc)}
        if info.get("ip"):
            jump_exit = {
                "exit_ip": info.get("ip"),
                "country_code": info.get("country_code"),
                "city": info.get("city"),
                "org": info.get("org"),
                "source": info.get("source"),
            }
        else:
            probe_error = info.get("error") or "探测源没有返回数据"

    country = (jump_exit.get("country_code") or "").upper()
    # Unmeasurable is not mainland: no country means unknown, never "CN".
    mainland = (country == "CN") if country else None
    recommendation = ""
    if not jump_alive:
        recommendation = ("iKuuu 核心未运行（%d 端口无监听），读不到跳板出口 IP，"
                          "请启动 iKuuuVPN。" % jump_port)
    elif not jump_exit:
        recommendation = ("iKuuu 核心在运行（%d 端口有监听），但读不到跳板出口 IP："
                          "多半是探测源（ipinfo.io / ip-api）限流或暂不可达，"
                          "不代表跳板有问题，稍后刷新即可。" % jump_port)
    elif mainland is None:
        recommendation = ("读到跳板出口 %s，但查不到所属国家，无法判断是否中国大陆。"
                          % jump_exit["exit_ip"])
    elif mainland:
        recommendation = ("跳板出口为中国大陆（%s），无法访问境外静态 IP 节点，"
                          "请在 iKuuuGUI 中切换到非中国大陆节点。" % (country or "未知"))
    elif not relay_alive:
        recommendation = "跳板出口 %s 可用，但链式中继 %d 未监听，请先启动链式中继。" % (
            country, RELAY_LISTEN[1])
    elif not upstream_reachable:
        recommendation = ("跳板出口 %s 正常，但上游节点经跳板不可达，"
                          "静态 IP 链路已断，请检查上游节点或重启链式中继。" % country)
    else:
        recommendation = ("跳板出口 %s/%s 非中国大陆，链路三层通畅，无需切换。"
                          % (country, jump_exit.get("city") or "-"))

    return {
        "jump_alive": jump_alive,
        "relay_alive": relay_alive,
        "upstream_reachable": upstream_reachable,
        "jump_exit": jump_exit,
        "jump_exit_known": bool(jump_exit),
        "mainland": mainland,
        "probe_error": probe_error,
        "chain": {
            "relay": "%s:%d" % RELAY_LISTEN,
            "jump": jump_proxy,
            "upstream": "%s:%s" % (cfg.get("CHAIN_SOCKS_HOST", "?"),
                                   cfg.get("CHAIN_SOCKS_PORT", "?")),
        },
        "recommendation": recommendation,
    }


def _upstream_reachable(host, port, user, password, jump_proxy, timeout=20):
    """Can we reach the upstream SOCKS5 through the jump proxy?"""
    if not host:
        return False
    try:
        jhost, _, jport = jump_proxy.split("://", 1)[1].rstrip("/").partition(":")
        sock = socket.create_connection((jhost, int(jport or 80)), timeout=timeout)
        sock.settimeout(timeout)
        sock.sendall(("CONNECT %s:%d HTTP/1.1\r\nHost: %s:%d\r\n\r\n"
                      % (host, port, host, port)).encode())
        buf = b""
        while b"\r\n\r\n" not in buf:
            chunk = sock.recv(4096)
            if not chunk:
                break
            buf += chunk
        head = buf.split(b"\r\n", 1)[0].decode("latin1", "replace")
        if " 200 " not in head:
            return False
        sock.sendall(b"\x05\x02\x00\x02")
        resp = sock.recv(2)
        if len(resp) < 2 or resp[0] != 0x05:
            return False
        if resp[1] == 0x02:
            sock.sendall(b"\x01" + bytes([len(user)]) + user.encode()
                         + bytes([len(password)]) + password.encode())
            auth = sock.recv(2)
            if len(auth) < 2 or auth[1] != 0x00:
                return False
        elif resp[1] != 0x00:
            return False
        req = (b"\x05\x01\x00\x03" + bytes([len(b"ipinfo.io")]) + b"ipinfo.io"
               + (443).to_bytes(2, "big"))
        sock.sendall(req)
        reply = sock.recv(4)
        return len(reply) >= 4 and reply[1] == 0x00
    except Exception:  # noqa: BLE001
        return False


# --------------------------------------------------------------------------
# service control
# --------------------------------------------------------------------------

def _run_text(cmd, timeout=20):
    """Run a command and return its stdout as text, never raising on decode.

    netstat and PowerShell emit the console codepage (GBK on zh-CN Windows),
    not UTF-8. Decoding with the default codec raises inside the reader
    thread, which makes subprocess.run return stdout=None and turns a
    cosmetic encoding problem into a 500 on /api/status.
    """
    try:
        proc = subprocess.run(cmd, capture_output=True, timeout=timeout)
    except Exception:  # noqa: BLE001
        return None
    if proc.stdout is None:
        return None
    return proc.stdout.decode("utf-8", "replace")


_NETSTAT_CACHE = {"at": 0.0, "text": ""}
_NETSTAT_TTL = 2.0


def _listening_pid(port):
    """PID owning a listening TCP port, via netstat (no third-party deps).

    netstat 的输出缓存两秒。/api/status 会对每个服务查一遍端口，
    每次查都拉一次 netstat（一次要几十毫秒，还带一个子进程）——
    缓存之后一轮 status() 只拉一次。
    """
    now = time.time()
    if now - _NETSTAT_CACHE["at"] > _NETSTAT_TTL:
        _NETSTAT_CACHE["text"] = _run_text(["netstat", "-ano"]) or ""
        _NETSTAT_CACHE["at"] = now
    out = _NETSTAT_CACHE["text"]
    if not out:
        return None
    for line in out.splitlines():
        if "LISTENING" not in line:
            continue
        parts = line.split()
        if len(parts) < 5:
            continue
        local = parts[1]
        try:
            if int(local.rsplit(":", 1)[1]) != int(port):
                continue
        except (ValueError, IndexError):
            continue
        try:
            return int(parts[-1])
        except ValueError:
            return None
    return None


_PID_START_CACHE = {}
# PID 会被系统回收复用。同一个 PID 在不同进程身上，启动时间不一样。
# 早先的缓存永久有效，服务重启后 PID 恰好被复用，面板就会显示
# 上一个进程的启动时间。给缓存加个有效期，过期就重新问一次。
_PID_START_TTL = 300.0


def _process_start_times(pids):
    """Start times for several PIDs, in ONE PowerShell call.

    Starting PowerShell costs ~1.8s on its own, so asking per PID made
    /api/status take as many seconds as there were services. Batch it and
    cache.
    """
    now = time.time()
    wanted = [int(p) for p in pids
              if p and _cached_start_time(int(p), now) is None]
    if not wanted:
        return
    script = ";".join(
        "$p=Get-Process -Id %d -ErrorAction SilentlyContinue; "
        "if($p){Write-Output ('%d|'+$p.StartTime.ToString('s'))}" % (pid, pid)
        for pid in wanted)
    out = _run_text(["powershell", "-NoProfile", "-Command", script], timeout=30)
    for line in (out or "").splitlines():
        pid_text, _, stamp = line.strip().partition("|")
        if pid_text.isdigit() and stamp:
            _PID_START_CACHE[int(pid_text)] = (stamp, now)


def _cached_start_time(pid, now):
    entry = _PID_START_CACHE.get(pid)
    if not entry:
        return None
    stamp, seen = entry
    if now - seen > _PID_START_TTL:
        return None
    return stamp


def _process_start_time(pid):
    if not pid:
        return None
    pid = int(pid)
    stamp = _cached_start_time(pid, time.time())
    if stamp:
        return stamp
    _process_start_times([pid])
    return _cached_start_time(pid, time.time())


def service_status(target):
    """Status of a managed service. "chain" is the local relay; anything
    else is a registered upstream."""
    if target == "chain":
        pid = _listening_pid(RELAY_LISTEN[1])
        return {"target": target, "port": RELAY_LISTEN[1], "running": bool(pid),
                "pid": pid, "started_at": _process_start_time(pid) if pid else None}
    spec = upstreams.get(target)
    if not spec:
        return {"error": "unknown target"}
    port = _port_of(spec)
    pid = _listening_pid(port)
    return {"target": target, "label": spec.get("label") or target, "port": port,
            "running": bool(pid), "pid": pid,
            "started_at": _process_start_time(pid) if pid else None}


def _port_of(spec):
    base = spec.get("base") or ""
    try:
        return int(base.rsplit(":", 1)[1])
    except (IndexError, ValueError):
        return 0


def service_start(target):
    status = service_status(target)
    if status.get("running"):
        return {"ok": True, "message": "already running", "pid": status.get("pid")}

    if target == "chain":
        try:
            proc = subprocess.run(
                [sys.executable, os.path.join(TOOLS, "start_chain.py")],
                cwd=REPO, capture_output=True, timeout=90)
        except subprocess.TimeoutExpired:
            return {"ok": False,
                    "message": "启动链式中继超时（90 秒）。链子可能已经起来了，"
                               "但启动器没返回——检查一下端口 17891。"}
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "message": "启动链式中继失败：%s" % exc}
        time.sleep(1.5)
        status = service_status(target)
        output = (proc.stdout or b"").decode("utf-8", "replace")
        errors = (proc.stderr or b"").decode("utf-8", "replace")
        return {"ok": bool(status.get("running")),
                "message": (output or errors or "").strip()[-300:],
                "pid": status.get("pid")}

    spec = upstreams.get(target)
    if not spec:
        return {"ok": False, "message": "unknown target"}
    command = list(spec.get("start") or [])
    if not command:
        return {"ok": False, "message": "上游 %s 没有定义启动命令" % target}
    # 绑定地址按面板的配置来，不听 upstreams.json 里写死的那个。
    # 注册表里写的是 0.0.0.0，照搬的话面板的「启动」按钮会把带管理
    # 接口的服务开到局域网上——README 说的是默认只绑 127.0.0.1。
    bind_host = str(_CONFIG.get("PANEL_BIND_HOST", "") or "").strip() or "127.0.0.1"
    if "--host" in command:
        command[command.index("--host") + 1] = bind_host
    else:
        command += ["--host", bind_host]
    cwd = spec.get("cwd") or REPO
    data_dir = spec.get("data_dir") or os.path.join(cwd, "data")
    try:
        os.makedirs(data_dir, exist_ok=True)
        log = open(os.path.join(data_dir, "server.out.log"), "a", encoding="utf-8")
    except OSError:
        log = subprocess.DEVNULL
    creation = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0) | \
        getattr(subprocess, "DETACHED_PROCESS", 0)
    try:
        proc = subprocess.Popen(command, cwd=cwd, stdout=log,
                                stderr=subprocess.STDOUT,
                                creationflags=creation, close_fds=True)
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "message": "启动失败：%s" % exc}
    time.sleep(3.0)
    # 别只看 Popen 没抛异常——端口被占、依赖缺失这类情况，子进程会在
    # 这 3 秒里直接死掉，端口还是原来那个进程在听。报「已启动」是骗人。
    if proc.poll() is not None:
        return {"ok": False,
                "message": "%s 启动后立刻退出（退出码 %s），看 %s"
                           % (target, proc.returncode,
                              os.path.join(data_dir, "server.out.log"))}
    return {"ok": True, "message": "%s started" % target, "pid": proc.pid}


def service_stop(target):
    status = service_status(target)
    if not status.get("running"):
        return {"ok": True, "message": "not running"}
    pid = status["pid"]
    # Bytes, not text: taskkill writes the console codepage, and decoding it
    # as UTF-8 raises inside the reader thread and kills the call.
    try:
        subprocess.run(["taskkill", "/PID", str(pid), "/F", "/T"],
                       capture_output=True, timeout=30)
    except subprocess.TimeoutExpired:
        return {"ok": False, "message": "结束 pid %s 超时" % pid}
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "message": "结束 pid %s 失败：%s" % (pid, exc)}
    time.sleep(1.5)
    after = service_status(target)
    return {"ok": not after.get("running"),
            "message": "stopped pid %s" % pid,
            "pid": None if not after.get("running") else after.get("pid")}


def service_restart(target):
    service_stop(target)
    time.sleep(1.0)
    return service_start(target)


def status():
    """Overall panel status - every registered upstream plus the relay."""
    ids = upstreams.ids()
    targets = list(ids) + ["chain"]
    # One PowerShell call for every PID (each call costs ~1.8s of startup).
    pids = []
    for target in targets:
        if target == "chain":
            port = RELAY_LISTEN[1]
        else:
            port = _port_of(upstreams.get(target) or {})
        pid = _listening_pid(port)
        if pid:
            pids.append(pid)
    _process_start_times(pids)

    services = {}
    for uid in ids:
        services[uid] = service_status(uid)
    services["chain"] = service_status("chain")
    return {
        "panel": {"port": PANEL_PORT, "repo": REPO},
        "services": services,
        "exit": exit_ip(),
        "muse_regions": list(MUSE_REGIONS),
        "now": int(time.time()),
    }
