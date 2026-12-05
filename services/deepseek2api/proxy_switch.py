# -*- coding: utf-8 -*-
"""Per-site proxy switches for the 18612 console（覆盖全部 15 个通道）。

默认直连：DeepSeek、LongCat、智谱清言、豆包、即梦、硅基流动、Mureka、SunoAPI.org。
默认走代理：ChatGPT、Gemini、Gmail、GitHub Models、Groq、OpenRouter、OpenMusic。
代理地址是普通代理，不要求固定静态 IP；留空则跟随系统代理。
"""
from __future__ import annotations

import json
import os
import time

import media

PATH = os.path.join(media.WORKSPACE_DATA, "proxy-switch.json")
SITES = ("deepseek", "longcat", "chatgpt", "zhipu", "doubao", "gemini",
         "jimeng", "gmail", "github", "groq", "openrouter", "siliconflow",
         "openmusic", "mureka", "sunoapiorg")
LABELS = {
    "deepseek": "DeepSeek",
    "longcat": "LongCat",
    "chatgpt": "ChatGPT",
    "zhipu": "智谱清言",
    "doubao": "豆包",
    "gemini": "Gemini",
    "jimeng": "即梦",
    "gmail": "Gmail",
    "github": "GitHub Models",
    "groq": "Groq",
    "openrouter": "OpenRouter",
    "siliconflow": "硅基流动",
    "openmusic": "OpenMusic",
    "mureka": "Mureka",
    "sunoapiorg": "SunoAPI.org",
}
DEFAULTS = {
    "deepseek": False, "longcat": False, "chatgpt": True,
    "zhipu": False, "doubao": False, "gemini": True,
    "jimeng": False, "gmail": True, "github": True,
    "groq": True, "openrouter": True, "siliconflow": False,
    "openmusic": True,
    "mureka": False, "sunoapiorg": False,
    "proxy": "",
}

# desk 浏览器各标签的域名（走代理的站点不进 bypass；关掉的进 bypass 直连）
BROWSER_DOMAINS = {
    "deepseek": ["chat.deepseek.com", "deepseek.com", "*.deepseek.com"],
    "chatgpt": ["chatgpt.com", "*.chatgpt.com", "*.oaistatic.com", "*.oaiusercontent.com"],
    "longcat": ["longcat.chat", "*.longcat.chat", "meituan.com", "*.meituan.com",
                "meituan.net", "*.meituan.net", "sankuai.com", "*.sankuai.com"],
    "zhipu": ["chatglm.cn", "*.chatglm.cn", "bigmodel.cn", "*.bigmodel.cn"],
    "doubao": ["doubao.com", "*.doubao.com", "*.byteimg.com", "*.douyinvod.com",
               "*.bytetos.com"],
    "jimeng": ["jimeng.jianying.com", "jianying.com", "*.jianying.com",
               "*.zjcdn.com", "*.bytedance.com"],
    "gemini": [],   # 默认走代理
    "gmail": [],    # 默认走代理
    "github": [],   # 默认走代理
    "groq": [],     # 默认走代理
    "openrouter": [],
    "siliconflow": [],  # 直连
    "openmusic": [],    # 默认走代理
    "mureka": ["mureka.cn", "*.mureka.cn", "mureka.ai", "*.mureka.ai"],
    "sunoapiorg": [],   # 纯 API，不进浏览器；apibox 国内服务，直连
}


def _normalize(value):
    value = (value or "").strip()
    if not value:
        return ""
    if ";" in value or "=" in value:
        parts = {}
        for item in value.split(";"):
            if "=" in item:
                key, addr = item.split("=", 1)
                parts[key.strip().lower()] = addr.strip()
        value = parts.get("https") or parts.get("http") or parts.get("socks") or ""
    if value and "://" not in value:
        value = "http://" + value
    return value


def system_proxy():
    """Live proxy from the environment, then the Windows system proxy."""
    for name in ("HTTPS_PROXY", "HTTP_PROXY", "ALL_PROXY",
                 "https_proxy", "http_proxy", "all_proxy"):
        found = _normalize(os.environ.get(name))
        if found:
            return found
    if os.name != "nt":
        return ""
    try:
        import winreg
        with winreg.OpenKey(
            winreg.HKEY_CURRENT_USER,
            r"Software\Microsoft\Windows\CurrentVersion\Internet Settings",
        ) as key:
            enabled, _ = winreg.QueryValueEx(key, "ProxyEnable")
            server, _ = winreg.QueryValueEx(key, "ProxyServer")
    except OSError:
        return ""
    if not enabled:
        return ""
    return _normalize(server)


def load():
    data = {s: DEFAULTS.get(s, False) for s in SITES}
    data["proxy"] = DEFAULTS.get("proxy", "")
    try:
        with open(PATH, encoding="utf-8") as handle:
            raw = json.load(handle)
    except (OSError, ValueError):
        raw = {}
    if isinstance(raw, dict):
        for site in SITES:
            if site in raw:
                data[site] = bool(raw[site])
        if isinstance(raw.get("proxy"), str):
            data["proxy"] = raw["proxy"].strip()
    return data


def view():
    data = load()
    system = system_proxy()
    data["system_proxy"] = system
    data["effective"] = data["proxy"] or system
    data["labels"] = dict(LABELS)
    return data


def save(states, proxy):
    """只改请求里真正带了的站点，其余保持原样（别把没提到的站点悄悄关掉）。"""
    data = dict(load())
    for site in SITES:
        if site in (states or {}):
            data[site] = bool(states.get(site))
    if proxy is not None:
        data["proxy"] = str(proxy).strip()
    os.makedirs(os.path.dirname(PATH), exist_ok=True)
    tmp = PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as handle:
        json.dump(data, handle, ensure_ascii=False, indent=2)
        handle.write("\n")
    os.replace(tmp, PATH)
    return view()


def url_for(site):
    """Proxy URL when this site's switch is on.

    A saved address wins. An empty address follows the live system proxy.
    """
    data = view()
    if not data.get(site):
        return ""
    return data.get("effective") or ""


def browser_proxy():
    """桌面浏览器全局代理：任一浏览器标签站点开着代理就用。"""
    for site in BROWSER_DOMAINS:
        if url_for(site):
            return view().get("effective") or ""
    return ""


def bypass_domains():
    """浏览器里「不走代理」的站点域名合集（desk 生成 bypass 列表用）。"""
    data = load()
    out = ["<-loopback>"]
    for site, domains in BROWSER_DOMAINS.items():
        if not data.get(site):
            out.extend(domains)
    return out


_GEO = {"time": 0.0, "proxy": {}, "direct": {}}


def geo():
    """出口地理位置：分别经代理、直连查询（ip-api.com 免费接口，5 分钟缓存）。"""
    import requests
    now = time.time()
    if now - _GEO["time"] < 300:
        return {"proxy": _GEO["proxy"], "direct": _GEO["direct"]}
    data = view()
    proxy_addr = data.get("effective") or ""
    out = {}
    for name, proxies in (("proxy", {"http": proxy_addr, "https": proxy_addr} if proxy_addr else None),
                          ("direct", None)):
        row = {}
        try:
            r = requests.get("http://ip-api.com/json/?fields=status,country,countryCode,city,query,isp",
                             proxies=proxies, timeout=10)
            j = r.json()
            if j.get("status") == "success":
                row = {"country": j.get("country") or "", "code": j.get("countryCode") or "",
                       "city": j.get("city") or "", "ip": j.get("query") or "", "isp": j.get("isp") or ""}
            else:
                row = {"error": "查询失败"}
        except Exception as exc:  # noqa: BLE001
            row = {"error": str(exc)[:60]}
        out[name] = row
    _GEO.update({"time": now, "proxy": out["proxy"], "direct": out["direct"]})
    return out
