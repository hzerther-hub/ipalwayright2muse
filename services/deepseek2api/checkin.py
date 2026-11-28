# -*- coding: utf-8 -*-
"""每日签到/领积分：扫桌面壳（CDP 9342）里所有已登录标签，逐个点签到类按钮。

各平台签到入口五花八门且常改版，所以用通用启发式：页面里找文本像
「签到/领取/claim」的可见短文本按钮点一下（排除 登录/sign in 这类词，
只点语义明确的小按钮，防误触）。OpenMusic 走专属逻辑：礼包弹窗 →
切「每日签到」标签 → 点签到 → 读结果；「社媒推广」要真人发 Reddit 帖，
不自动化。没找到入口的站如实报「无入口」，不硬猜。

结果写入 data/checkin-status.json（当天日期 + 每站结果），管理页「每日签到」
卡可手动触发，也会每天自动跑一次（桌面壳开着才有得签）。只点自己账号页面里
的签到按钮，属于正常用户操作；产物仅自用，不进商用交付链。
"""
from __future__ import annotations

import json
import os
import sys
import threading
import time

import media

PORT = 9342
STATUS_FILE = os.path.join(media.WORKSPACE_DATA, "checkin-status.json")
_LOCK = threading.Lock()

# Gmail 是收验证码的邮箱工具（无积分概念）；127.0.0.1 是自己的管理页，都跳过
SKIP_HOSTS = ("mail.google.com", "127.0.0.1", "localhost")

SITE_LABELS = {
    "chat.deepseek.com": "DeepSeek",
    "chatgpt.com": "ChatGPT",
    "longcat.chat": "LongCat",
    "chatglm.cn": "智谱清言",
    "www.doubao.com": "豆包",
    "gemini.google.com": "Gemini",
    "jimeng.jianying.com": "即梦",
    "www.openmusic.ai": "OpenMusic",
    "www.mureka.cn": "Mureka",
    "www.mureka.ai": "Mureka",
    "mureka.cn": "Mureka",
    "mureka.ai": "Mureka",
}


def _load_cdp():
    if "cdp" in sys.modules:
        return sys.modules["cdp"]
    # 兼容两种部署布局：git 工作区（repo 上级的 lib）和 services 运行拷贝（再上一级的 lib）
    here = os.path.dirname(os.path.abspath(__file__))
    cur = here
    for _ in range(4):
        for path in (os.path.join(cur, "lib"), os.path.join(cur, "deepseek2api", "lib")):
            if os.path.isfile(os.path.join(path, "cdp.py")):
                if path not in sys.path:
                    sys.path.insert(0, path)
                import cdp  # noqa: E402
                return cdp
        cur = os.path.dirname(cur)
    raise ImportError("找不到 lib/cdp.py（checkin 所在目录向上 4 级都没有）")


def _tabs():
    """桌面壳里所有 http 页面标签（按 host 去重，跳过 Gmail 和非 http 页）。"""
    cdp = _load_cdp()
    tabs = cdp.http_json("http://127.0.0.1:%d/json/list" % PORT, timeout=4)
    out, seen = [], set()
    for tab in tabs or []:
        url = str(tab.get("url") or "")
        if tab.get("type") != "page" or not url.startswith("http"):
            continue
        if not tab.get("webSocketDebuggerUrl"):
            continue
        host = url.split("://", 1)[-1].split("/", 1)[0].split(":")[0].lower()
        if not host or host in SKIP_HOSTS or host in seen:
            continue
        seen.add(host)
        out.append({"host": host, "label": SITE_LABELS.get(host, host),
                    "ws": tab["webSocketDebuggerUrl"]})
    return out


# 通用：找语义明确的签到短文本按钮点一下（排除登录/注册词）
_CLICK_JS = r"""
(function(){
  const vis = (el) => el && el.offsetParent !== null;
  const txt = (el) => ((el.innerText || '') + ' ' + (el.getAttribute && (el.getAttribute('aria-label') || ''))).trim();
  const rx = /(立即签到|每日签到|点击签到|^签到$|签到领|签到有礼|立即领取|一键领取|每日领取|领取奖励|领取积分|领取.{0,4}积分|^领取$|claim (your )?(reward|bonus|credits)|daily (reward|bonus|check-?in))/i;
  const bad = /登录|注册|sign in|sign up|log ?out|register|客服|帮助|下载/i;
  const els = [...document.querySelectorAll(
    'button, [role="button"], a, span[class*="btn"], div[class*="btn"], li[role]')]
    .filter(el => vis(el) && !el.disabled);
  const hit = els.filter(el => {
    const t = txt(el);
    return t && t.length <= 14 && rx.test(t) && !bad.test(t);
  })[0];
  if (hit) { hit.click(); return 'clicked:' + txt(hit).slice(0, 20); }
  return 'none';
})
"""

_READ_JS = r"""
(function(){
  const m = (document.body.innerText || '').match(
    /签到成功[^。\n]{0,30}|已?签到[^。\n]{0,24}积分[^。\n]{0,10}|今日已签到[^。\n]{0,20}|获得\s*\d+\s*积分|\+\s*\d+\s*积分|领取成功[^。\n]{0,30}|明天再来[^。\n]{0,20}/);
  return m ? m[0] : '';
})
"""

# OpenMusic：礼包弹窗（每日签到/社媒推广两标签）专属流程
_OPENMUSIC_JS = r"""
(async function(){
  const sleep = (ms) => new Promise(r => setTimeout(r, ms));
  const vis = (el) => el && el.offsetParent !== null;
  const txt = (el) => (el.innerText || '').trim();
  let dialog = [...document.querySelectorAll('div')]
    .find(d => vis(d) && /每日签到|社媒推广/.test(txt(d)) && txt(d).length < 1200);
  if (!dialog) {
    const opener = [...document.querySelectorAll(
      'button, [role="button"], div[class*="icon"], div[class*="gift"], img, svg, span')]
      .filter(el => vis(el) && /gift|礼包|福利|签到|奖励|reward|赚积分/i.test(
        txt(el) + ' ' + (el.getAttribute('aria-label') || '') + ' ' + (el.className || ''))
        && !/reddit|推广|share/i.test(txt(el) + ' ' + (el.className || '')))[0];
    if (!opener) return 'no-entry';
    opener.click();
    await sleep(1800);
    dialog = [...document.querySelectorAll('div')]
      .find(d => vis(d) && /每日签到|社媒推广/.test(txt(d)) && txt(d).length < 1200);
    if (!dialog) return 'no-dialog';
  }
  const tab = [...dialog.querySelectorAll('button, div, span')]
    .filter(el => vis(el) && txt(el) === '每日签到')[0];
  if (tab) { tab.click(); await sleep(900); }
  const root = [...document.querySelectorAll('div')]
    .find(d => vis(d) && /每日签到|社媒推广/.test(txt(d)) && txt(d).length < 1200) || dialog;
  const btn = [...root.querySelectorAll('button, [role="button"], div[class*="btn"]')]
    .filter(el => vis(el) && /^(签到|立即签到|点我签到|领取)$/.test(txt(el)) && !el.disabled)[0];
  if (!btn) {
    const done = [...root.querySelectorAll('button, div, span')]
      .filter(el => vis(el) && /已签到|今日已|已领取/.test(txt(el)) && txt(el).length < 24)[0];
    return done ? 'already:' + txt(done).slice(0, 24) : 'none-in-dialog';
  }
  btn.click();
  await sleep(2200);
  const toast = (document.body.innerText || '').match(
    /签到成功[^。\n]{0,30}|获得\s*\d+\s*积分|\+\s*\d+\s*积分|已签到[^。\n]{0,20}/);
  return 'clicked:' + (toast ? toast[0] : 'done');
})
"""


# Mureka：金币/签到入口专属流程（入口待登录后核对，先按 金币/签到/领取 文本找，
# 语义像"赚金币/做任务"的入口不自动点，避免误触充值/任务页）
_MUREKA_JS = r"""
(async function(){
  const sleep = (ms) => new Promise(r => setTimeout(r, ms));
  const vis = (el) => el && el.offsetParent !== null;
  const txt = (el) => ((el.innerText || '') + ' ' + (el.getAttribute && (el.getAttribute('aria-label') || ''))).trim();
  const btn = [...document.querySelectorAll('button, [role="button"], a, div[class*="btn"], span[class*="btn"]')]
    .filter(el => vis(el) && !el.disabled
                 && /^(立即签到|每日签到|点击签到|签到领金币|领取金币|^签到$|^领取$|领取奖励)$/i
                     .test((el.innerText || '').trim()))[0];
  if (!btn) {
    const done = [...document.querySelectorAll('button, div, span')]
      .filter(el => vis(el) && /已签到|今日已领|明日再来/.test((el.innerText || '').trim())
                   && (el.innerText || '').trim().length < 24)[0];
    return done ? 'already:' + (done.innerText || '').trim().slice(0, 24) : 'no-entry';
  }
  const label = (btn.innerText || '').trim();
  btn.click();
  await sleep(2200);
  const toast = (document.body.innerText || '').match(
    /签到成功[^。\n]{0,30}|获得\s*\d+\s*金币|\+\s*\d+\s*金币|领取成功[^。\n]{0,30}/);
  return 'clicked:' + label + (toast ? ' | ' + toast[0] : '');
})
"""


def _checkin_site(site):
    cdp = _load_cdp()
    page = None
    try:
        page = cdp.CDP(site["ws"], timeout=30)
        page.send("Runtime.enable")
        label = site["label"]
        if "openmusic" in site["host"]:
            result = str(page.js("(%s)()" % _OPENMUSIC_JS, await_promise=True,
                                 timeout=40) or "")
            if result in ("no-entry", "no-dialog"):
                result += "（页面上没找到礼包/签到入口，可手动点一次确认入口位置）"
            return result
        if "mureka" in site["host"]:
            result = str(page.js("(%s)()" % _MUREKA_JS, await_promise=True,
                                 timeout=40) or "")
            if result in ("no-entry", "no-dialog"):
                result += "（没找到签到按钮；Mureka 金币可能靠每日任务/新人礼发放，登录后确认入口位置再补逻辑）"
            return result
        result = str(page.js("(%s)()" % _CLICK_JS, timeout=15) or "")
        if result == "none":
            return "无入口（本页没有签到类按钮）"
        time.sleep(2.5)
        toast = str(page.js("(%s)()" % _READ_JS, timeout=10) or "")
        return result + (" | " + toast if toast else "")
    except Exception as exc:  # noqa: BLE001
        return "失败：%s" % str(exc)[:60]
    finally:
        if page is not None:
            try:
                page.close()
            except Exception:  # noqa: BLE001
                pass


def load_status():
    try:
        with open(STATUS_FILE, encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _save_status(data):
    os.makedirs(os.path.dirname(STATUS_FILE), exist_ok=True)
    tmp = STATUS_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=1)
    os.replace(tmp, STATUS_FILE)


def run_all(force=False):
    """跑一遍全部标签的签到。force=True 忽略当天已跑标记（管理页手动按钮）。"""
    with _LOCK:
        today = time.strftime("%Y-%m-%d")
        status = load_status()
        if not force and status.get("date") == today and status.get("results"):
            return {"date": today, "skipped": True, "results": status["results"]}
        results = {}
        try:
            tabs = _tabs()
        except Exception as exc:  # noqa: BLE001
            return {"date": today, "error": "桌面壳没开或 CDP 连不上：%s" % str(exc)[:60]}
        for site in tabs:
            results[site["label"]] = _checkin_site(site)
            time.sleep(1.5)
        if results:
            _save_status({"date": today, "ts": int(time.time()), "results": results})
        return {"date": today, "results": results}


def start_scheduler(interval=1800):
    """每天自动签一次：桌面壳开着才会找到标签；当天已签就跳过。"""
    def loop():
        while True:
            try:
                run_all(force=False)
            except Exception:  # noqa: BLE001
                pass
            time.sleep(interval)
    thread = threading.Thread(target=loop, daemon=True, name="checkin-scheduler")
    thread.start()
    return thread
