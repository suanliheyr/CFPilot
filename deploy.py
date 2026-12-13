#!/usr/bin/env python3
"""
CFPilot 部署 / 更新脚本（单文件最终版）

用途：
  - 首次部署：建 KV → 拉上游 kernel-latest 内核 → 部署数据面+控制面 Worker
               → 绑自定义域 → 确认可用后关闭 workers.dev → 写部署清单到 KV
  - 后续更新：同一条命令重新跑即可跟随上游项目更新（内核走 kernel-latest 滚动通道）

关键顺序（与上游 CLI 一致）：
  1) 先上传脚本（workers.dev 此时可用，作为回退）
  2) 再绑自定义域名
  3) 等自定义域真的可访问（DNS + 证书 + HTTPS）后才关闭 workers.dev
  —— 反过来做会在证书未就绪时把节点全切断。

用法：
  python deploy.py            # 部署 + 更新（幂等）
  python deploy.py --check    # 只做连通性/版本自检，不改动
  python deploy.py --status   # 只打印当前部署状态
"""
import argparse
import hashlib
import json
import os
import ssl
import sys
import time
import urllib.parse

import requests

HERE = os.path.dirname(os.path.abspath(__file__))
CFG_PATH = os.path.join(HERE, "config.json")
ASSET_DIR = os.path.join(HERE, "assets")
API = "https://api.cloudflare.com/client/v4"
KERNEL_BASE = "https://github.com/xmwengxing/CFPilot/releases/download/kernel-latest"
KERNEL_FILES = {
    "control": "cfpilot-kernel-control.js",
    "dataplane": "cfpilot-kernel-dataplane.js",
}
SUM_FILE = "cfpilot-kernel-SHA256SUMS"
VER_FILE = "cfpilot-kernel-VERSION"
COMPAT_DATE = "2026-10-01"   # 上游 CLI 固定值（可复现）
MANIFEST_KEY = "CFP_DEPLOY_MANIFEST"


def log(*a):
    print(*a, flush=True)


def die(msg, code=1):
    print("❌ " + msg, flush=True)
    sys.exit(code)


class CF:
    def __init__(self, token, account_id):
        self.token = token
        self.account = account_id
        self.s = requests.Session()
        self.s.headers.update({"Authorization": f"Bearer {token}",
                               "Content-Type": "application/json"})

    def _url(self, path):
        return f"{API}/accounts/{self.account}{path}"

    def get(self, path, **kw):
        r = self.s.get(self._url(path), timeout=60, **kw)
        return self._check(r)

    def post(self, path, body=None, **kw):
        r = self.s.post(self._url(path), json=body, timeout=60, **kw)
        return self._check(r)

    def put(self, path, body=None, **kw):
        r = self.s.put(self._url(path), json=body, timeout=60, **kw)
        return self._check(r)

    def patch(self, path, body=None, **kw):
        r = self.s.patch(self._url(path), json=body, timeout=60, **kw)
        return self._check(r)

    def delete(self, path, **kw):
        r = self.s.delete(self._url(path), timeout=60, **kw)
        return self._check(r)

    @staticmethod
    def _check(r):
        try:
            d = r.json()
        except Exception:
            die(f"API 非 JSON 响应 {r.status_code}: {r.text[:300]}")
        if not d.get("success"):
            errs = d.get("errors") or []
            die(f"API {r.status_code} 失败: {json.dumps(errs, ensure_ascii=False)[:500]}")
        return d.get("result")

    # ---- KV ----
    def list_kv(self):
        return self.get("/storage/kv/namespaces") or []

    def create_kv(self, title):
        return self.post("/storage/kv/namespaces", {"title": title})

    def kv_put(self, ns_id, key, value):
        url = self._url(f"/storage/kv/namespaces/{ns_id}/values/{urllib.parse.quote(key, safe='')}")
        r = self.s.put(url, data=value.encode("utf-8"),
                       headers={"Content-Type": "text/plain; charset=utf-8"}, timeout=60)
        return self._check(r)

    def kv_get(self, ns_id, key):
        url = self._url(f"/storage/kv/namespaces/{ns_id}/values/{urllib.parse.quote(key, safe='')}")
        r = self.s.get(url, timeout=60)
        if r.status_code == 404:
            return None
        return self._check(r) if r.text else None

    # ---- Workers ----
    def upload_worker(self, name, code, bindings):
        meta = {"main_module": "worker.js",
                "compatibility_date": COMPAT_DATE,
                "bindings": bindings}
        files = {
            "metadata": ("metadata.json", json.dumps(meta), "application/json"),
            "worker.js": ("worker.js", code, "application/javascript+module"),
        }
        url = self._url(f"/workers/scripts/{urllib.parse.quote(name)}")
        # 注意：不能用 self.s（session 默认头带 Content-Type: application/json，
        # 会覆盖 requests 为 multipart 自动生成的 boundary → CF 返回 415）
        headers = {"Authorization": f"Bearer {self.token}"}
        r = requests.put(url, files=files, headers=headers, timeout=180)
        return self._check(r)

    def set_subdomain(self, name, enabled, previews=False):
        return self.post(f"/workers/scripts/{urllib.parse.quote(name)}/subdomain",
                         {"enabled": enabled, "previews_enabled": previews})

    def list_domains(self):
        res = self.get("/workers/domains")
        return res if isinstance(res, list) else []

    def put_domain(self, host, service, zone_id):
        return self.put("/workers/domains", {
            "hostname": host, "service": service,
            "zone_id": zone_id, "environment": "production"})

    def delete_script(self, name):
        return self.delete(f"/workers/scripts/{urllib.parse.quote(name)}")


# ---------------- 内核资产 ----------------

def fetch_kernel():
    """从上游 kernel-latest 滚动通道拉内核，并校验 SHA256。"""
    os.makedirs(ASSET_DIR, exist_ok=True)
    out = {}
    for key, fname in KERNEL_FILES.items():
        path = os.path.join(ASSET_DIR, fname)
        url = f"{KERNEL_BASE}/{fname}"
        r = requests.get(url, timeout=120)
        if r.status_code != 200:
            die(f"拉取内核失败 {fname} HTTP {r.status_code}")
        with open(path, "wb") as f:
            f.write(r.content)
        out[key] = path
    # 摘要校验
    sums_path = os.path.join(ASSET_DIR, SUM_FILE)
    r = requests.get(f"{KERNEL_BASE}/{SUM_FILE}", timeout=60)
    if r.status_code == 200:
        with open(sums_path, "wb") as f:
            f.write(r.content)
        expect = {}
        for line in r.text.splitlines():
            parts = line.split()
            if len(parts) == 2:
                expect[parts[1]] = parts[0]
        for key, fname in KERNEL_FILES.items():
            if fname in expect:
                h = hashlib.sha256(open(out[key], "rb").read()).hexdigest()
                if h != expect[fname]:
                    die(f"内核摘要不匹配 {fname}: 期望 {expect[fname]} 实际 {h}")
                log(f"  ✓ {fname} SHA256 校验通过")
    # 版本清单
    ver = ""
    r = requests.get(f"{KERNEL_BASE}/{VER_FILE}", timeout=60)
    if r.status_code == 200:
        with open(os.path.join(ASSET_DIR, VER_FILE), "wb") as f:
            f.write(r.content)
        ver = r.text.strip()
    return out, ver


def http_probe(url, timeout=20):
    # 注意：requests 的 verify 只接受 bool 或 CA bundle 路径，不能传 SSLContext
    try:
        r = requests.get(url, timeout=timeout, allow_redirects=False)
        return r.status_code, r.headers.get("content-type", ""), r.text[:400]
    except Exception as e:
        return None, "", str(e)[:200]


def wait_domain(host, timeout_s=420):
    """等自定义域真的能访问（HTTPS + 有响应）。"""
    url = f"https://{host}/"
    deadline = time.time() + timeout_s
    last = ""
    while time.time() < deadline:
        code, ctype, body = http_probe(url, timeout=15)
        last = f"{code} {ctype[:30]} {body[:80]!r}"
        if code is not None and code < 500:
            log(f"  · {host} 可访问 → HTTP {code} {ctype}")
            return True
        time.sleep(12)
    log(f"  ✗ {host} 超时未就绪（最后：{last}）")
    return False


# ---------------- 主流程 ----------------

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--check", action="store_true", help="只自检，不改动")
    ap.add_argument("--status", action="store_true", help="只打印状态")
    ap.add_argument("--keep-workers-dev", action="store_true", help="不关闭 workers.dev（调试用）")
    ap.add_argument("--source", default=None,
                    help="用本地已构建的内核目录（如 upstream/packages/worker-core/dist），"
                         "不从 kernel-latest 下载 —— 用于「从上游源码构建后部署」")
    ap.add_argument("--build", default=None, help="本次部署的源码构建标识（通常是上游 commit sha）")
    args = ap.parse_args()

    cfg = json.load(open(CFG_PATH, encoding="utf-8"))
    # Token 优先取环境变量（GitHub Actions 用 secrets 注入），回退到 config.json
    env_token = os.environ.get("CLOUDFLARE_API_TOKEN")
    if env_token:
        cfg["api_token"] = env_token
    if not cfg.get("api_token"):
        die("缺少 Cloudflare API Token：设环境变量 CLOUDFLARE_API_TOKEN 或写入 config.json")
    cf = CF(cfg["api_token"], cfg["account_id"])
    acct = cfg["account_id"]

    # 1) KV
    log("① 准备 KV 命名空间…")
    kv_title = cfg.get("kv_title") or "cfpilot"
    ns_id = cfg.get("kv_namespace_id")
    if not ns_id:
        for ns in cf.list_kv():
            if ns.get("title") == kv_title:
                ns_id = ns["id"]
                break
        if not ns_id:
            ns_id = cf.create_kv(kv_title)["id"]
        cfg["kv_namespace_id"] = ns_id
        json.dump(cfg, open(CFG_PATH, "w", encoding="utf-8"), ensure_ascii=False, indent=2)
    log(f"  · KV = {kv_title} ({ns_id})")

    if args.status or args.check:
        doms = cf.list_domains()
        log("当前 Worker 自定义域绑定：")
        for d in doms:
            log(f"  · {d.get('hostname')} → {d.get('service')} enabled={d.get('enabled')} "
                f"zone={d.get('zone_id')}")
        for label, host, worker in (("数据面", cfg["dp_host"], cfg["dp_worker"]),
                                    ("控制面", cfg["cp_host"], cfg["cp_worker"])):
            code, ctype, body = http_probe(f"https://{host}{cfg['ws_path']}")
            log(f"  · {label} https://{host}{cfg['ws_path']} → HTTP {code} {ctype[:40]}")
        if args.check:
            return
        return

    # 2) 内核
    if args.source:
        log(f"② 使用本地已构建内核（源码构建产物）：{args.source}")
        src = os.path.abspath(args.source)
        assets = {"control": os.path.join(src, "control.js"),
                  "dataplane": os.path.join(src, "dataplane.js")}
        for k, p in assets.items():
            if not os.path.isfile(p):
                die(f"本地内核产物缺失: {p}")
        ver = ""
        build = args.build or ""
        log(f"  · control.js={os.path.getsize(assets['control'])}B  "
            f"dataplane.js={os.path.getsize(assets['dataplane'])}B  build={build}")
    else:
        log("② 拉取上游内核（kernel-latest 滚动通道）…")
        assets, ver = fetch_kernel()
        build = ""
        for line in ver.splitlines():
            if line.startswith("build="):
                build = line.split("=", 1)[1].strip()
        log(f"  · 内核版本清单：{ver.replace(chr(10), ' | ')}")

    kv_binding = {"type": "kv_namespace", "name": "KV", "namespace_id": ns_id}

    def txt(name, value):
        return {"type": "plain_text", "name": name, "text": value}

    # 3) 数据面 Worker
    log(f"③ 部署数据面 Worker「{cfg['dp_worker']}」…")
    dp_bindings = [
        kv_binding,
        txt("UUID", cfg["uuid"]),
        txt("WS_PATH", cfg["ws_path"]),
        txt("ENABLE_TROJAN", cfg.get("enable_trojan", "false")),
        txt("ENABLE_XHTTP", cfg.get("enable_xhttp", "false")),
    ]
    cf.upload_worker(cfg["dp_worker"], open(assets["dataplane"], encoding="utf-8").read(), dp_bindings)
    log(f"  · 已上传 {cfg['dp_worker']}")

    # 4) 控制面 Worker
    log(f"④ 部署控制面 Worker「{cfg['cp_worker']}」…")
    cp_bindings = [
        kv_binding,
        txt("UUID", cfg["uuid"]),
        txt("WS_PATH", cfg["ws_path"]),
        txt("DATA_HOST", cfg["dp_host"]),
        txt("PANEL_PATH", cfg["panel_path"]),
        txt("PANEL_PASSWORD", cfg["panel_password"]),
    ]
    cf.upload_worker(cfg["cp_worker"], open(assets["control"], encoding="utf-8").read(), cp_bindings)
    log(f"  · 已上传 {cfg['cp_worker']}")

    # 5) 自定义域（幂等）
    log("⑤ 绑定自定义域…")
    existing = {d.get("hostname", "").lower(): d for d in cf.list_domains()}
    for label, host, worker in (("数据面", cfg["dp_host"], cfg["dp_worker"]),
                                ("控制面", cfg["cp_host"], cfg["cp_worker"])):
        cur = existing.get(host.lower())
        if cur and cur.get("service") == worker:
            log(f"  · {label} {host} 已绑定")
        else:
            if cur:
                die(f"{host} 已绑定在别的 Worker（{cur.get('service')}），需先解绑")
            cf.put_domain(host, worker, cfg["zone_id"])
            log(f"  · {label} {host} → {worker} 已提交绑定")

    # 6) 等域名就绪（必须在关 workers.dev 之前）
    log("⑥ 等待自定义域生效（DNS + 证书）…")
    ok_dp = wait_domain(cfg["dp_host"])
    ok_cp = wait_domain(cfg["cp_host"])
    if not (ok_dp and ok_cp):
        die("自定义域未就绪 —— 已保留 workers.dev 作为回退，未执行关闭")

    # 7) 关闭 workers.dev
    if not args.keep_workers_dev:
        log("⑦ 关闭 workers.dev 原生域…")
        for worker in (cfg["dp_worker"], cfg["cp_worker"]):
            try:
                cf.set_subdomain(worker, False, False)
                log(f"  · {worker}.workers.dev 已禁用")
            except SystemExit:
                log(f"  ✗ {worker} 关闭 workers.dev 失败")
                raise
    else:
        log("⑦ --keep-workers-dev：保留 workers.dev")

    # 8) 部署清单 → KV（供面板版本检查 / 实例归属识别）
    manifest = {
        "v": 1,
        "kvNamespaceId": ns_id,
        "controlProject": cfg["cp_worker"],
        "dataProject": cfg["dp_worker"],
        "controlSubdomain": cfg["cp_host"],
        "dataSubdomain": cfg["dp_host"],
        "dataCustomDomain": cfg["dp_host"],
        "controlCustomDomain": cfg["cp_host"],
        "dataPlaneMode": "workers",
        "phase": "ready",
        "build": build,
        "kernelVersion": cfg.get("kernel_version", ""),
        "at": time.strftime("%Y-%m-%dT%H:%M:%S.000Z", time.gmtime()),
        "credentials": {
            "panelPath": cfg["panel_path"],
            "panelPassword": cfg["panel_password"],
            "uuid": cfg["uuid"],
            "trojanPassword": cfg.get("trojan_password", ""),
            "wsPath": cfg["ws_path"],
        },
    }
    cf.kv_put(ns_id, MANIFEST_KEY, json.dumps(manifest, ensure_ascii=False))
    log(f"  · 部署清单已写入 KV ({MANIFEST_KEY})")

    # 9) 验证
    log("⑨ 验证…")
    results = []
    for label, url in (
        ("数据面 WS 路径", f"https://{cfg['dp_host']}{cfg['ws_path']}"),
        ("控制面 面板路径", f"https://{cfg['cp_host']}{cfg['panel_path']}"),
        ("控制面 版本端点", f"https://{cfg['cp_host']}/__cfp_version"),
    ):
        code, ctype, body = http_probe(url)
        results.append((label, url, code, ctype, body))
        log(f"  · {label}: HTTP {code} {ctype[:40]}")

    for label, host, worker in (("数据面", cfg["dp_host"], cfg["dp_worker"]),
                                ("控制面", cfg["cp_host"], cfg["cp_worker"])):
        code, _, _ = http_probe(f"https://{worker}.workers.dev/")
        log(f"  · {worker}.workers.dev → HTTP {code}（期望 404/403 = 已禁用）")

    log("")
    log("✅ 部署完成")
    return results


if __name__ == "__main__":
    main()
