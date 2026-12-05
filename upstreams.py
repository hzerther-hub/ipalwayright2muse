# -*- coding: utf-8 -*-
"""Upstream services this panel manages.

The panel is not tied to one upstream. Anything that speaks the **upstream
contract** below can be registered here and gets the full panel treatment:
exit guarantee, account pool, login, API key, service control.

The contract (all paths relative to the service's base URL):

  GET   {admin}/status
        -> {accounts: [...], browser_running: bool}
        An account needs: id, label, enabled, ok, expires_at, cookies_exp,
        proxy {server, username, password}, quota {weekly_used_pct, ...},
        essential_ok, proxy_status {proxy_configured, proxy_reachable,
        exit_ip}
  POST  {admin}/accounts          {label, cookies, expires, proxy}
  PATCH {admin}/accounts/{id}     {enabled, proxy}
  POST  {admin}/accounts/{id}/proxy/test   {proxy}
  POST  {admin}/accounts/{id}/test
  GET   {admin}/apikey             -> {api_key, base_url, models_url, ...}
  POST  {admin}/apikey/rotate
  GET   {health}                   -> liveness

Configuration lives in ``upstreams.json`` next to the panel (gitignored) so
new upstreams can be added without touching code; the built-in defaults
below cover a stock install.
"""
from __future__ import annotations

import json
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = HERE

DEFAULT_ADMIN = "/admin"
EGRESS_VALUES = ("none", "proxy", "static")
# none: 国内直连，不要求代理，也不停用账号。
# proxy: 必须给账号配一个代理，但不核对是不是那台静态住宅 IP。
# static: muse2api 的规则，出口必须是配置的静态住宅节点。
DEFAULT_EGRESS = {
    "muse2api": "static",
    "chatgpt2api": "proxy",
    "deepseek2api": "none",
    "longcat2api": "none",
}


def _muse_dir():
    value = os.environ.get("MUSE2API_DIR", "").strip()
    if not value:
        try:
            with open(os.path.join(REPO, "panel.env"), encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if line.startswith("MUSE2API_DIR="):
                        value = line.split("=", 1)[1].strip().strip("'\"")
                        break
        except OSError:
            pass
    if not value:
        value = os.path.join(os.path.dirname(REPO), "muse2api")
    return os.path.abspath(value)


def _defaults():
    """The built-in upstreams."""
    muse_dir = _muse_dir()
    return {
        "muse2api": {
            "label": "muse2api",
            "base": "http://127.0.0.1:18610",
            "admin": DEFAULT_ADMIN,
            "health": "/healthz",
            "key_env": "MUSE2API_KEY",
            "key_file": os.path.join(muse_dir, ".env"),
            "cwd": muse_dir,
            "start": [sys_executable(), "-m", "uvicorn", "app:app",
                      "--host", "0.0.0.0", "--port", "18610"],
            "browser": True,
            "note": "上游 muse2api：浏览器驱动的生图/生视频服务",
            "links": {
                "Muse 订阅与额度": "https://muse.ai/pricing",
            },
        },
    }


def sys_executable():
    import sys
    return sys.executable


def _resolve(path, fallback=None):
    """Resolve a configured path.

    A path may be absolute, relative to the panel repo, or relative to the
    panel's parent directory (where sibling deployments live). "<...>"
    placeholders are ignored so an example file can be copied verbatim.
    """
    if not path or str(path).startswith("<"):
        return fallback
    path = os.path.expanduser(str(path))
    if os.path.isabs(path):
        return os.path.normpath(path)
    sibling = os.path.join(os.path.dirname(REPO), path)
    if os.path.exists(sibling):
        return os.path.normpath(sibling)
    return os.path.normpath(os.path.join(REPO, path))


def load():
    """Merged upstream registry: defaults plus upstreams.json overrides."""
    registry = _defaults()
    for key in list(registry):
        registry[key]["links"] = _links_of(registry[key])
    path = os.path.join(REPO, "upstreams.json")
    try:
        with open(path, encoding="utf-8") as f:
            extra = json.load(f)
    except (OSError, ValueError):
        return registry
    if not isinstance(extra, dict):
        return registry
    for key, spec in extra.items():
        if not isinstance(spec, dict):
            continue
        merged = dict(registry.get(key) or {})
        merged.update(spec)
        merged.setdefault("label", key)
        merged.setdefault("admin", DEFAULT_ADMIN)
        merged.setdefault("health", "/healthz")
        # key_env 的默认值按服务名推：chatgpt2api -> CHATGPT2API_KEY。
        # 早先一律落成 MUSE2API_KEY，于是没写 key_env 的上游会去读
        # muse2api 的密钥，面板把别的服务的 Key 显示成 muse2api 的。
        merged.setdefault("key_env",
                          "%s_KEY" % str(key).upper().replace("-", "_"))
        merged.setdefault("browser", False)
        merged["links"] = _links_of(merged)
        # 路径只在 JSON 里真的写了的时候才覆盖。早先无条件覆盖，等于
        # 把内置默认值（cwd / key_file / data_dir）全冲掉——一个只写了
        # {"egress": "static"} 的条目会把 key_file 变成空。
        merged["cwd"] = _resolve(spec.get("cwd"), merged.get("cwd") or REPO)
        merged["key_file"] = _resolve(spec.get("key_file"),
                                      merged.get("key_file"))
        merged["data_dir"] = _resolve(spec.get("data_dir"),
                                      merged.get("data_dir"))
        # 账号池文件不一定在服务自己的 data/ 下——chatgpt2api 与 longcat2api
        # 共用 deepseek2api 部署里的凭证目录。
        merged["accounts_file"] = _resolve(spec.get("accounts_file"),
                                           merged.get("accounts_file"))
        merged.setdefault("base",
                          "http://127.0.0.1:%s" % (merged.get("port") or 0))
        if merged.get("port"):
            merged["base"] = merged["base"].rsplit(":", 1)[0] + ":%s" % merged["port"]
        command = merged.get("start")
        if isinstance(command, list) and command and command[0] == "python":
            command = [sys.executable] + command[1:]
        merged["start"] = command
        registry[key] = merged
    return registry


def _links_of(spec):
    """Purchase / top-up links for one upstream.

    Configured as ``"links": {"购买积分": "https://..."}`` in upstreams.json.
    The value may also be a list of ``{"label": ..., "url": ...}`` objects.
    """
    raw = spec.get("links") or {}
    out = []
    if isinstance(raw, dict):
        for label, url in raw.items():
            if isinstance(url, str) and url:
                out.append({"label": str(label), "url": url})
    elif isinstance(raw, list):
        for item in raw:
            if not isinstance(item, dict):
                continue
            label = item.get("label")
            url = item.get("url")
            if isinstance(label, str) and isinstance(url, str) and url:
                out.append({"label": label, "url": url})
    return out


def egress_of(upstream_id, spec=None):
    """How strictly this upstream's traffic must leave the machine."""
    if spec is None:
        spec = get(upstream_id) or {}
    value = str(spec.get("egress") or "").strip()
    if value not in EGRESS_VALUES:
        if upstream_id in DEFAULT_EGRESS:
            value = DEFAULT_EGRESS[upstream_id]
        elif spec.get("browser"):
            value = "static"
        else:
            value = "none"
    return value


def set_egress(upstream_id, value):
    """Persist the egress switch for one upstream. Returns False if invalid."""
    if value not in EGRESS_VALUES or get(upstream_id) is None:
        return False
    path = os.path.join(REPO, "upstreams.json")
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        data = {}
    if not isinstance(data, dict):
        data = {}
    spec = data.get(upstream_id)
    if not isinstance(spec, dict):
        spec = {}
    spec["egress"] = value
    data[upstream_id] = spec
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
        f.write("\n")
    os.replace(tmp, path)
    return True


def get(upstream_id):
    """One upstream record, or None."""
    return load().get(upstream_id)


def ids():
    return list(load().keys())


def api_key_of(spec):
    """The upstream's access key - read from its own env file / environment."""
    env_name = spec.get("key_env") or "MUSE2API_KEY"
    value = os.environ.get(env_name, "").strip()
    if value:
        return value
    path = spec.get("key_file")
    if path and os.path.isfile(path):
        try:
            with open(path, encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if line.startswith(env_name + "="):
                        return line.split("=", 1)[1].strip().strip("'\"")
        except OSError:
            pass
    return ""


def admin_base(spec):
    """Base URL for an upstream's admin API."""
    return (spec.get("base") or "").rstrip("/") + (spec.get("admin") or DEFAULT_ADMIN)
