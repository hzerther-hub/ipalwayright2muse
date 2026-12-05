# -*- coding: utf-8 -*-
"""上游契约——每个 web2api 服务都实现这一组接口，面板据此接管它。

面板（local-panel）只认这组接口，不关心上游是谁：

  GET   {admin}/status
  POST  {admin}/accounts
  PATCH {admin}/accounts/{id}
  DELETE {admin}/accounts/{id}
  POST  {admin}/accounts/{id}/proxy/test
  POST  {admin}/accounts/{id}/test
  GET   {admin}/apikey
  POST  {admin}/apikey/rotate
  GET   {health}

只要实现这组接口，一个服务就能被面板接管：出口保证、账号池、登录、
API Key、服务启停。两个已接入的例子：muse2api（浏览器驱动生图/生视频）
与 deepseek2api（网页版内部 API，纯对话）。
"""
from __future__ import annotations

import json
import os
import secrets
import threading
import time
import uuid

from fastapi import HTTPException

_LOCK = threading.Lock()


class ContractMixin:
    """FastAPI mixin implementing the upstream contract.

    Subclasses provide:
        service_name   str   - shown in messages
        models         list  - OpenAI-shaped model list
        data_dir       str   - where accounts.json lives
        key_env        str   - env var holding the access key
        probe_account(account) -> dict   - test one account's session
        proxy_test(account) -> dict     - test one account's proxy
    """

    service_name = "web2api"
    models = [{"id": "web2api", "object": "model", "owned_by": "web2api"}]
    data_dir = "data"
    key_env = "WEB2API_KEY"

    # ---- subclass hooks -------------------------------------------------

    def probe_account(self, account):
        return {"ok": None, "message": "该服务没有实现会话检测"}

    def proxy_test(self, account):
        return {"ok": False, "proxy_configured": False, "proxy_reachable": False,
                "exit_ip": None, "session_ok": None,
                "message": "该服务没有实现代理检测"}

    # ---- shared machinery -----------------------------------------------

    @property
    def accounts_file(self):
        return os.path.join(self.data_dir, "accounts.json")

    # 子类可以显式指定 .env 的位置。data_dir 被挪到别处时（共享账号池），
    # .env 仍然在服务自己的目录里——从 data_dir 推导会找错地方。
    env_file = None

    def _env_path(self):
        if self.env_file:
            return self.env_file
        return os.path.join(os.path.dirname(self.data_dir), ".env")

    def load_accounts(self):
        try:
            with open(self.accounts_file, encoding="utf-8") as f:
                data = json.load(f)
        except (OSError, ValueError):
            return []
        # accounts.json 里存的是列表。存坏了（写成对象）时不能把 dict
        # 当列表迭代——那会让每个调用方在 a.get(...) 上炸掉。
        return data if isinstance(data, list) else []

    def save_accounts(self, accounts):
        os.makedirs(os.path.dirname(self.accounts_file) or ".", exist_ok=True)
        tmp = self.accounts_file + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(accounts, f, ensure_ascii=False, indent=1)
        os.replace(tmp, self.accounts_file)

    def _read_env_key(self):
        """从 .env 里读 key。取**最后**一条匹配行——旧版本是往文件末尾追加，
        取第一条会让「重新生成」永远不生效。"""
        try:
            with open(self._env_path(), encoding="utf-8") as f:
                value = ""
                for line in f:
                    line = line.strip()
                    if line.startswith(self.key_env + "="):
                        value = line.split("=", 1)[1].strip().strip("'\"")
        except OSError:
            return ""
        return value

    def _write_env_key(self, value):
        """把 key 写回 .env，替换掉已有的同名行（不追加）。"""
        env_path = self._env_path()
        os.makedirs(os.path.dirname(env_path) or ".", exist_ok=True)
        prefix = self.key_env + "="
        kept = []
        replaced = False
        if os.path.exists(env_path):
            with open(env_path, encoding="utf-8") as f:
                for line in f:
                    if line.strip().startswith(prefix):
                        if replaced:
                            continue  # 重复行只留第一条
                        kept.append("%s=%s\n" % (prefix, value))
                        replaced = True
                    else:
                        kept.append(line)
        if not replaced:
            kept.append("%s=%s\n" % (prefix, value))
        tmp = env_path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            f.writelines(kept)
        os.replace(tmp, env_path)

    def api_key(self):
        value = os.environ.get(self.key_env, "").strip()
        if not value:
            value = self._read_env_key()
        if not value:
            # 没有配置就现生成一个，**存下来并读回来**——以前只写不读，
            # 每调一次 api_key() 就换一个 key，客户端永远 401。
            generated = os.path.join(self.data_dir, ".generated_key")
            try:
                os.makedirs(self.data_dir, exist_ok=True)
                with open(generated, encoding="utf-8") as f:
                    value = f.read().strip()
            except OSError:
                value = ""
            if not value:
                value = "m2a_" + secrets.token_hex(24)
                try:
                    with open(generated, "w", encoding="utf-8") as f:
                        f.write(value)
                except OSError:
                    pass
        return value

    def rotate_key(self):
        """重新生成 API Key。旧 Key 立即失效。

        写 .env 是替换同名行，不是追加——追加的话读的时候取第一条，
        等于什么都没换。
        """
        new = "m2a_" + secrets.token_hex(24)
        try:
            self._write_env_key(new)
        except OSError:
            pass
        message = "已生成新 Key 并立即生效；旧 Key 已失效"
        if os.environ.get(self.key_env, "").strip():
            # 环境变量盖过 .env：这个进程重启后又会用回旧值。
            message += ("（注意：环境变量 %s 仍然优先于 .env，"
                        "要让新 Key 长期有效请同步更新它或去掉它）"
                        % self.key_env)
        # 不回显旧 Key——那正是操作者以为已经作废的东西，
        # 也可能进浏览器 devtools 和终端日志。
        return {"ok": True, "api_key": new, "message": message}

    # ---- contract endpoints ---------------------------------------------

    @staticmethod
    def _mask_proxy(proxy):
        """回传代理配置时把口令打码。

        代理口令是凭据。这个接口的响应会进浏览器 devtools、面板 UI 和
        任何 HTTP 代理日志——明文口令不该出现在那里。
        """
        if not isinstance(proxy, dict):
            return proxy
        masked = dict(proxy)
        secret = masked.get("password") or masked.get("pass") or ""
        if secret:
            masked["password"] = "***"
            masked["has_password"] = True
        return masked

    def contract_status(self):
        accounts = self.load_accounts()
        return {
            "accounts": [{
                "id": a.get("id"),
                "label": a.get("label") or a.get("id"),
                "enabled": a.get("enabled", True),
                "ok": a.get("ok"),
                "expires_at": a.get("expires_at"),
                "cookies_exp": a.get("cookies_exp") or {},
                "proxy": self._mask_proxy(a.get("proxy")),
                "quota": a.get("quota") or {},
                "essential_ok": bool(a.get("cookies") or a.get("token")),
                "cookie_count": len(a.get("cookies") or {}),
                "proxy_status": a.get("proxy_status") or {},
                "created_at": a.get("created_at"),
                "last_used": a.get("last_used"),
                "use_count": a.get("use_count", 0),
                "note": a.get("note", ""),
            } for a in accounts],
            "browser_running": False,
            "base_url": "",
            "service": self.service_name,
        }

    def contract_add_account(self, label="", cookies=None, expires=None,
                             proxy=None, token=None, extra=None):
        accounts = self.load_accounts()
        aid = uuid.uuid4().hex[:12]
        now = int(time.time())
        account = {
            "id": aid,
            "label": label or aid,
            "cookies": cookies or {},
            "token": token or "",
            "cookies_exp": expires or {},
            "proxy": proxy or {},
            "enabled": True,
            "ok": None,
            "created_at": now,
            "last_used": None,
            "use_count": 0,
            "note": "",
        }
        if extra:
            account.update(extra)
        accounts.append(account)
        self.save_accounts(accounts)
        return {"ok": True, "account": account}

    def contract_patch_account(self, aid, label=None, enabled=None, proxy=None):
        accounts = self.load_accounts()
        for a in accounts:
            if a.get("id") != aid:
                continue
            if label is not None:
                a["label"] = label
            if enabled is not None:
                a["enabled"] = enabled
            if proxy is not None:
                a["proxy"] = proxy
                a["proxy_status"] = {}
                a["ok"] = None
            self.save_accounts(accounts)
            return {"ok": True, "account": a}
        raise HTTPException(404, "账号不存在")

    def contract_delete_account(self, aid):
        accounts = self.load_accounts()
        kept = [a for a in accounts if a.get("id") != aid]
        if len(kept) == len(accounts):
            raise HTTPException(404, "账号不存在")
        self.save_accounts(kept)
        return {"ok": True, "id": aid}

    def contract_probe_account(self, aid):
        accounts = self.load_accounts()
        account = next((a for a in accounts if a.get("id") == aid), None)
        if not account:
            raise HTTPException(404, "账号不存在")
        result = self.probe_account(account)
        ok = result.get("ok")
        for a in accounts:
            if a.get("id") == aid:
                if ok is not None:
                    a["ok"] = ok
                a["note"] = (result.get("message") or "")[:200]
                a["checked_at"] = int(time.time())
                self.save_accounts(accounts)
        return result

    def contract_proxy_test(self, aid):
        accounts = self.load_accounts()
        account = next((a for a in accounts if a.get("id") == aid), None)
        if not account:
            raise HTTPException(404, "账号不存在")
        result = self.proxy_test(account)
        recorded = {**result, "checked_at": int(time.time())}
        for a in accounts:
            if a.get("id") == aid:
                a["proxy_status"] = recorded
                self.save_accounts(accounts)
        return result
