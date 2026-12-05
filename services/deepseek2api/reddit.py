# -*- coding: utf-8 -*-
"""OpenMusic 社媒推广助手：从已登录标签抓「专属推广链接」，供生成 Reddit 帖子。

社媒推广流程：平台发你一条专属推广链接 → 你把它写进公开的 Reddit 帖子 →
把帖子 URL 粘回 OpenMusic 校验（首次 6 积分，之后 6 天每天 4 积分）。
这里只负责从礼包弹窗里把链接抓出来；文案生成走 /v1/chat/completions
（前端直接调 deepseek-chat），发帖和回填校验由用户手动完成。
"""
from __future__ import annotations

import json
import time

import checkin

GEN_URL = "https://www.openmusic.ai/ai-music-generator"

_PROMO_JS = r"""
(async function(){
  const sleep = (ms) => new Promise(r => setTimeout(r, ms));
  const vis = (el) => el && el.offsetParent !== null;
  const txt = (el) => (el.innerText || '').trim();
  let dialog = [...document.querySelectorAll('div')]
    .find(d => vis(d) && /每日签到|社媒推广/.test(txt(d)) && txt(d).length < 1200);
  if (!dialog) {
    const opener = [...document.querySelectorAll(
      'button, [role="button"], div, img, svg, span')]
      .filter(el => vis(el)
        && /gift|礼包|福利|签到|奖励|reward|赚积分|🎁|活动/i.test(
          txt(el) + ' ' + (el.getAttribute('aria-label') || ''))
        || /gift|reward|suspension|welfare|activity/i.test(el.className || ''))[0];
    if (!opener) return JSON.stringify({ok: false, message: 'no-entry'});
    opener.click();
    await sleep(1800);
    dialog = [...document.querySelectorAll('div')]
      .find(d => vis(d) && /每日签到|社媒推广/.test(txt(d)) && txt(d).length < 1200);
    if (!dialog) return JSON.stringify({ok: false, message: 'no-dialog'});
  }
  // 推广链接在「社媒推广」标签里，是纯文本不是 <a>：先切标签，再全页搜特征
  const tab = [...dialog.querySelectorAll('button, div, span')]
    .filter(el => vis(el) && txt(el) === '社媒推广')[0];
  if (tab) { tab.click(); await sleep(900); }
  const body = document.body.innerText || '';
  // 弹窗范围内的链接/输入框，加上全页文本里的推广特征地址
  const urls = [];
  for (const a of dialog.querySelectorAll('a[href]')) {
    if (/^https?:/.test(a.href)) urls.push(a.href);
  }
  for (const inp of dialog.querySelectorAll('input, textarea')) {
    const v = String(inp.value || '');
    if (/^https?:\/\//.test(v)) urls.push(v);
  }
  for (const m of body.matchAll(/https?:\/\/[^\s"'<>\\)]+/g)) urls.push(m[0]);
  const pref = /invite_code=|share_source=promo|[?&](ref|invite|promo|refer)=/i;
  const skip = /reddit\.com|cdn-media|google|apple|privacy|terms|\.svg|\.png|\.css|\.js|javascript:|^https?:\/\/[^\/]*openmusic\.ai\/?(zh|en|ja|ko)?\/?(login|ai-music|pricing|open-api)/i;
  const good = [...new Set(urls.map(u => u.replace(/&amp;/g, '&')))].filter(u => !skip.test(u));
  const best = good.find(u => pref.test(u)) || good[0];
  if (!best) return JSON.stringify({ok: false, message: '弹窗里没抓到推广链接：手动复制后粘贴到输入框'});
  return JSON.stringify({ok: true, url: best});
})
"""


def promo_link():
    """从桌面壳的 OpenMusic 标签抓专属推广链接。返回 {"ok", "url"/"message"}。

    当前页找不到礼包入口时，自动切到生成器页再试一次（和 openmusic.py 同款导航）。
    """
    page = None
    try:
        cdp = checkin._load_cdp()
        site = next((t for t in checkin._tabs() if "openmusic" in t["host"]), None)
        if not site:
            return {"ok": False, "message": "桌面壳里没有 OpenMusic 标签，先把右侧标签切到 OpenMusic"}
        page = cdp.CDP(site["ws"], timeout=30)
        page.send("Runtime.enable")
        data = _run_promo_js(page)
        message = str(data.get("message") or "") if isinstance(data, dict) else ""
        if isinstance(data, dict) and not data.get("ok") and message == "no-entry":
            page.send("Page.navigate", {"url": GEN_URL})
            time.sleep(6)
            data = _run_promo_js(page)
            message = str(data.get("message") or "") if isinstance(data, dict) else ""
        if isinstance(data, dict) and not data.get("ok"):
            # 把内部代号翻成人话
            hints = {"no-entry": "页面上没找到礼包/签到入口：先在右侧手动打开 社媒推广 弹窗，再点一次「抓链接」",
                     "no-dialog": "入口点了但弹窗没出现：手动打开弹窗后重试"}
            data["message"] = hints.get(message, message or "未知情况")
        return data
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "message": "抓取失败：%s" % str(exc)[:80]}
    finally:
        if page is not None:
            try:
                page.close()
            except Exception:  # noqa: BLE001
                pass


def _run_promo_js(page):
    raw = page.js("(%s)()" % _PROMO_JS, await_promise=True, timeout=40)
    if isinstance(raw, dict):
        # 页面脚本抛异常时 js() 会把整个 evaluate 结果兜底返回
        desc = str((raw.get("exceptionDetails") or {}).get("exception")
                   or raw.get("result") or raw)[:160]
        return {"ok": False, "message": "页面脚本出错：%s" % desc}
    try:
        data = json.loads(raw or "{}")
    except ValueError:
        return {"ok": False, "message": "页面脚本返回异常"}
    return data if isinstance(data, dict) else {"ok": False, "message": "页面脚本返回异常"}
