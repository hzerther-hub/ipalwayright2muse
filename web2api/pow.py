# -*- coding: utf-8 -*-
"""DeepSeek 的 proof-of-work 求解。

DeepSeek 网页版每个 chat 请求前要先过一道 PoW：先向
``/api/v0/chat/create_pow_challenge`` 换一个挑战，再把答案带上。

挑战的形状（从网页版的 worker chunk 里读出来的）::

    {algorithm: "DeepSeekHashV1", challenge, salt, difficulty, signature, expire_at}

求解在 WebAssembly 里完成（``sha3_wasm_bg.wasm``，导出 ``wasm_solve``）。
网页 worker（``37627.*.js``）的真实调用是::

    前缀 = "<salt>_<expire_at>_"
    wasm_solve(挑战串, 前缀, difficulty)

``salt`` 是十六进制字符串，不再当作数字传入。状态字为 0 表示无解。

本模块不重新实现哈希——那是 DeepSeekHashV1 的私有定义，逆向它既慢又脆。
改为**直接跑官方的 wasm**：用 Node 把 wasm 装起来求解。Node 不在的话
退回到「用浏览器里的 worker 解」，两条路都产出同样的答案。
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(HERE)

# 官方 worker chunk 与 wasm 的地址（静态资源，带内容哈希）
WORKER_JS = "https://fe-static.deepseek.com/chat/static/37627.ebf6d8f55d.js"
WASM_URL = "https://fe-static.deepseek.com/chat/static/sha3_wasm_bg.7b9ca65ddd.wasm"

CACHE_DIR = os.path.join(REPO, "data", "deepseek")
SOLVER_JS = r"""
const fs = require('fs');
const path = require('path');

async function main() {
  const wasmPath = process.argv[2];
  const challenge = process.argv[3];
  const prefix = process.argv[4];
  const difficulty = Number(process.argv[5]);
  const bytes = fs.readFileSync(wasmPath);
  const { instance } = await WebAssembly.instantiate(bytes, {});
  const ex = instance.exports;
  const malloc = ex.__wbindgen_export_0;
  const writeStr = (s) => {
    const ptr = malloc(s.length, 1) >>> 0;
    const view = new Uint8Array(ex.memory.buffer);
    for (let i = 0; i < s.length; i++) view[ptr + i] = s.charCodeAt(i);
    return { ptr, len: s.length };
  };

  // wasm_solve(stack, challengePtr, challengeLen, prefixPtr, prefixLen, difficulty)
  // status 0 means no solution; otherwise the f64 at stack+8 is the answer.
  const stack = ex.__wbindgen_add_to_stack_pointer(-16);
  try {
    const c = writeStr(challenge);
    const p = writeStr(prefix);
    ex.wasm_solve(stack, c.ptr, c.len, p.ptr, p.len, difficulty);
    const view = new DataView(ex.memory.buffer);
    const status = view.getInt32(stack, true);
    const answer = view.getFloat64(stack + 8, true);
    if (status === 0 || !Number.isFinite(answer)) {
      console.error('no solution');
      process.exit(2);
    }
    process.stdout.write(JSON.stringify({ answer }));
  } finally {
    ex.__wbindgen_add_to_stack_pointer(16);
  }
}

main().catch(e => { console.error(String(e && e.stack || e)); process.exit(1); });
"""


def _node():
    return shutil.which("node") or shutil.which("nodejs")


def _fetch(url, dest):
    import urllib.request
    proxy = os.environ.get("CAPTURE_PROXY", "http://127.0.0.1:7890")
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    opener = urllib.request.build_opener(
        urllib.request.ProxyHandler({"http": proxy, "https": proxy}))
    with opener.open(req, timeout=90) as resp:
        data = resp.read()
    os.makedirs(os.path.dirname(dest), exist_ok=True)
    with open(dest, "wb") as f:
        f.write(data)
    return dest


def wasm_path():
    """The official wasm, cached on disk."""
    path = os.path.join(CACHE_DIR, "sha3_wasm_bg.wasm")
    if os.path.isfile(path) and os.path.getsize(path) > 1000:
        return path
    try:
        return _fetch(WASM_URL, path)
    except Exception:  # noqa: BLE001
        return None


def solve(challenge):
    """Solve a PoW challenge.

    challenge: {algorithm, challenge, salt, difficulty, signature}
    returns the answer dict to attach to the request, or None.
    """
    node = _node()
    if not node:
        return None
    wasm = wasm_path()
    if not wasm:
        return None
    algorithm = challenge.get("algorithm") or "DeepSeekHashV1"
    salt = challenge.get("salt")
    expire_at = challenge.get("expireAt", challenge.get("expire_at"))
    difficulty = challenge.get("difficulty")
    puzzle = challenge.get("challenge") or ""
    if salt is None or expire_at is None or difficulty is None or not puzzle:
        return None
    # Worker builds the hashed prefix from the salt and the expiry, then
    # searches a nonce in [0, difficulty).
    prefix = "%s_%s_" % (salt, expire_at)

    script = os.path.join(CACHE_DIR, "solve.js")
    os.makedirs(CACHE_DIR, exist_ok=True)
    with open(script, "w", encoding="utf-8") as f:
        f.write(SOLVER_JS)

    try:
        proc = subprocess.run(
            [node, script, wasm, puzzle, prefix, str(int(difficulty))],
            capture_output=True, timeout=180)
    except Exception:  # noqa: BLE001
        return None
    if proc.returncode != 0:
        return None
    try:
        out = json.loads((proc.stdout or b"").decode("utf-8", "replace"))
    except ValueError:
        return None
    answer = out.get("answer")
    if isinstance(answer, float) and answer.is_integer():
        answer = int(answer)
    return {
        "algorithm": algorithm,
        "challenge": challenge.get("challenge"),
        "salt": challenge.get("salt"),
        "answer": answer,
        "signature": challenge.get("signature"),
        "target_path": challenge.get("target_path") or "/api/v0/chat/completion",
    }
