# -*- coding: utf-8 -*-
"""Unit test for the two IPDEEP copy formats.

Runs without the panel, without the network and without touching the real
data/chain.env: the write path is exercised against a temporary file.

    python tools/_ipdeep_format_test.py
"""
import json
import os
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

import core  # noqa: E402

FAILURES = []

CASES = [
    # (说明, 粘贴内容, 期望字段)
    ("主机:端口:用户名:密码",
     "1.2.3.4:1080:ipdeep-abc:xyz",
     {"format": "host-port-user-pass", "host": "1.2.3.4", "port": "1080",
      "user": "ipdeep-abc", "password": "xyz"}),
    ("用户名:密码@主机:端口",
     "ipdeep-abc:xyz@1.2.3.4:1080",
     {"format": "user-pass-host-port", "host": "1.2.3.4", "port": "1080",
      "user": "ipdeep-abc", "password": "xyz"}),
    ("带 socks5:// 前缀（@ 格式）",
     "socks5://ipdeep-abc:xyz@1.2.3.4:1080",
     {"format": "user-pass-host-port", "host": "1.2.3.4", "port": "1080",
      "user": "ipdeep-abc", "password": "xyz"}),
    ("带 socks5:// 前缀（四段格式）",
     "socks5://1.2.3.4:1080:ipdeep-abc:xyz",
     {"format": "host-port-user-pass", "host": "1.2.3.4", "port": "1080",
      "user": "ipdeep-abc", "password": "xyz"}),
    ("密码里带 ':'",
     "1.2.3.4:1080:ipdeep-abc:pa:ss",
     {"format": "host-port-user-pass", "host": "1.2.3.4", "port": "1080",
      "user": "ipdeep-abc", "password": "pa:ss"}),
    ("密码里带 '@'",
     "ipdeep-abc:p@ss@1.2.3.4:1080",
     {"format": "user-pass-host-port", "host": "1.2.3.4", "port": "1080",
      "user": "ipdeep-abc", "password": "p@ss"}),
    ("首尾空白与引号",
     "  \"1.2.3.4:1080:ipdeep-abc:xyz\"  ",
     {"format": "host-port-user-pass", "host": "1.2.3.4", "port": "1080",
      "user": "ipdeep-abc", "password": "xyz"}),
    ("IPv6 主机（方括号）",
     "[2001:db8::1]:1080:ipdeep-abc:xyz",
     {"format": "host-port-user-pass", "host": "2001:db8::1", "port": "1080",
      "user": "ipdeep-abc", "password": "xyz"}),
]

BAD_CASES = [
    ("空内容", ""),
    ("只有主机和端口", "1.2.3.4:1080"),
    ("缺密码", "1.2.3.4:1080:ipdeep-abc"),
    ("端口不是数字", "1.2.3.4:http:ipdeep-abc:xyz"),
    ("端口越界", "1.2.3.4:99999:ipdeep-abc:xyz"),
    ("主机为空", ":1080:ipdeep-abc:xyz"),
    ("用户名为空", "1.2.3.4:1080::xyz"),
]


def check(name, cond, detail=""):
    mark = "PASS" if cond else "FAIL"
    print("[%s] %-44s %s" % (mark, name, detail))
    if not cond:
        FAILURES.append(name)


def test_formats():
    for name, text, want in CASES:
        got = core._parse_ipdeep_fields(text)
        ok = got.get("ok") and all(got.get(k) == v for k, v in want.items())
        check(name, ok, "got=%s" % json.dumps(
            {k: got.get(k) for k in want}, ensure_ascii=False))


def test_bad_input():
    for name, text in BAD_CASES:
        got = core._parse_ipdeep_fields(text)
        check("拒绝：" + name, got.get("ok") is False,
              "msg=%s" % got.get("message"))


def test_preview_masks():
    got = core.parse_ipdeep_proxy("1.2.3.4:1080:ipdeep-abc:supersecret")
    check("预览不返回密码", "password" not in got and "supersecret" not in json.dumps(got),
          "keys=%s" % sorted(got))
    check("预览给出格式标签", got.get("format_label") == "主机:端口:用户名:密码",
          "label=%s" % got.get("format_label"))
    check("预览给出口令掩码", "supersecret" not in json.dumps(got, ensure_ascii=False))


def test_write_path():
    """apply 写盘 + 读回：临时文件，不动真实的 data/chain.env。"""
    tmpdir = tempfile.mkdtemp(prefix="ipdeep-test-")
    tmp_env = os.path.join(tmpdir, "chain.env")
    original = core.CHAIN_ENV
    core.CHAIN_ENV = tmp_env
    try:
        with open(tmp_env, "w", encoding="utf-8") as fh:
            fh.write("CHAIN_LISTEN=127.0.0.1:17891\n"
                     "CHAIN_HTTP_PROXY=http://127.0.0.1:7890\n"
                     "CHAIN_SOCKS_HOST=old-host\n"
                     "CHAIN_SOCKS_PORT=1080\n"
                     "CHAIN_SOCKS_USER=old-user\n"
                     "CHAIN_SOCKS_PASS=old-pass\n")
        res = core.apply_ipdeep_proxy("ipdeep-new:newpass@9.9.9.9:1081", restart=False)
        check("写入成功", res.get("ok") and res.get("applied") is True,
              "msg=%s" % res.get("message"))
        cfg = core._chain_cfg()
        check("主机已更新", cfg.get("CHAIN_SOCKS_HOST") == "9.9.9.9",
              "host=%s" % cfg.get("CHAIN_SOCKS_HOST"))
        check("端口已更新", cfg.get("CHAIN_SOCKS_PORT") == "1081",
              "port=%s" % cfg.get("CHAIN_SOCKS_PORT"))
        check("用户名已更新", cfg.get("CHAIN_SOCKS_USER") == "ipdeep-new",
              "user=%s" % cfg.get("CHAIN_SOCKS_USER"))
        check("密码已更新", cfg.get("CHAIN_SOCKS_PASS") == "newpass")
        check("其它键保留", cfg.get("CHAIN_LISTEN") == "127.0.0.1:17891"
              and cfg.get("CHAIN_HTTP_PROXY") == "http://127.0.0.1:7890",
              "listen=%s" % cfg.get("CHAIN_LISTEN"))
        status = core.ipdeep_status()
        check("状态接口已配置", status.get("configured") is True)
        check("状态接口不回显口令", "newpass" not in json.dumps(status, ensure_ascii=False),
              "keys=%s" % sorted(status))
    finally:
        core.CHAIN_ENV = original


def main():
    print("IPDEEP format unit test\n")
    test_formats()
    test_bad_input()
    test_preview_masks()
    test_write_path()
    print("\n%d checks failed" % len(FAILURES))
    if FAILURES:
        for name in FAILURES:
            print("   - %s" % name)
        return 1
    print("ALL OK")
    return 0


if __name__ == "__main__":
    sys.exit(main())
