#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""无 Docker 环境下从 Docker Hub (或镜像加速器) 拉取指定架构镜像并打包为 docker save 格式 tar.

背景: 部分执行机 (离线/网络受限) 需要用离线镜像包部署; 本机没有安装 Docker
时, 用 Registry HTTP API 直接下载指定平台 (如 linux/arm64) 的镜像层,
组装成与 `docker save` 输出一致的 tar (manifest.json + config + 未压缩层),
执行机 `docker load -i` 即可导入, 也可直接用 UCMObsDeploy 的离线镜像包模式。

用法:
    python tools/fetch_image_tar.py grafana/grafana:11.6.0 --arch arm64
    python tools/fetch_image_tar.py grafana/grafana:12.0.0 -o dist/grafana-12.0.0-arm64.tar

特性:
- 多镜像源自动回退 (官方 + daocloud/1ms/1panel 等公共加速器);
- 下载中断自动重试并按 Range 断点续传;
- 每层解压后校验 sha256 == config.rootfs.diff_ids (与 docker save 一致);
- 打包结果可用仓库内 peek_tar / docker load 校验导入。
"""
import argparse
import gzip
import hashlib
import json
import os
import shutil
import sys
import tarfile
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request

# 依次尝试的镜像源 (官方源在国内网络常被重置, 公共加速器在前)
ENDPOINTS = [
    "https://docker.m.daocloud.io",
    "https://docker.1ms.run",
    "https://docker.1panel.live",
    "https://hub.rat.dev",
    "https://registry-1.docker.io",
]

ACCEPT = (
    "application/vnd.oci.image.index.v1+json,"
    "application/vnd.docker.distribution.manifest.list.v2+json,"
    "application/vnd.oci.image.manifest.v1+json,"
    "application/vnd.docker.distribution.manifest.v2+json"
)

CHUNK = 256 * 1024


class RegistryError(Exception):
    pass


def human(num):
    value = float(num or 0)
    for unit in ("B", "KB", "MB", "GB"):
        if value < 1024.0 or unit == "GB":
            return ("%.0f B" % value) if unit == "B" else ("%.1f %s" % (value, unit))
        value /= 1024.0
    return "%.1f GB" % value


class Registry:
    """极简 Docker Registry v2 客户端: 匿名 pull, 自动处理 Bearer 认证与重定向."""

    def __init__(self, endpoint, repo):
        self.endpoint = endpoint.rstrip("/")
        self.repo = repo
        self.token = None
        self._realm = None
        self._service = None

    # ---- 认证 ----
    def _discover_auth(self):
        try:
            urllib.request.urlopen(
                urllib.request.Request(self.endpoint + "/v2/"), timeout=15
            ).close()
        except urllib.error.HTTPError as e:
            www = e.headers.get("WWW-Authenticate", "")
            if www.startswith("Bearer "):
                params = dict(
                    kv.split("=", 1) for kv in www[7:].split(",") if "=" in kv
                )
                self._realm = params.get("realm", "").strip('"')
                self._service = params.get("service", "").strip('"')
                return
            raise
        # 无认证要求的镜像源 (401 都不返回): 用 Docker Hub 标准端点兜底
        self._realm = "https://auth.docker.io/token"
        self._service = "registry.docker.io"

    def _refresh_token(self):
        if self._realm is None:
            self._discover_auth()
        url = self._realm + "?" + urllib.parse.urlencode({
            "service": self._service or "registry.docker.io",
            "scope": "repository:%s:pull" % self.repo,
        })
        with urllib.request.urlopen(url, timeout=30) as r:
            data = json.loads(r.read().decode("utf-8"))
        self.token = data.get("token") or data.get("access_token")
        return bool(self.token)

    # ---- 请求 ----
    def request(self, path, headers=None, method="GET"):
        url = self.endpoint + path
        base_headers = {"User-Agent": "fetch-image-tar/1.0"}
        if self.token:
            base_headers["Authorization"] = "Bearer " + self.token
        if headers:
            base_headers.update(headers)
        last = None
        for attempt in range(4):
            try:
                req = urllib.request.Request(url, headers=base_headers,
                                              method=method)
                return urllib.request.urlopen(req, timeout=60)
            except urllib.error.HTTPError as e:
                if e.code == 401 and self._refresh_token():
                    base_headers["Authorization"] = "Bearer " + self.token
                    continue
                if e.code in (500, 502, 503, 504) and attempt < 3:
                    last = e
                    time.sleep(1.5 * (attempt + 1))
                    continue
                raise
            except (urllib.error.URLError, ConnectionError, TimeoutError) as e:
                last = e
                if attempt >= 3:
                    raise
                time.sleep(1.5 * (attempt + 1))
        raise last


def get_manifest(reg, ref):
    r = reg.request("/v2/%s/manifests/%s" % (reg.repo, ref),
                    headers={"Accept": ACCEPT})
    return json.loads(r.read().decode("utf-8"))


def select_platform(index_doc, want_os, want_arch):
    """从 manifest list / OCI index 中选取目标平台的 manifest digest."""
    for m in index_doc.get("manifests", []):
        p = m.get("platform") or {}
        if p.get("os") == "unknown":        # attestation manifest, 跳过
            continue
        if p.get("os") == want_os and p.get("architecture") == want_arch:
            return m["digest"]
    raise RegistryError("镜像清单中没有 %s/%s 条目" % (want_os, want_arch))


def download_blob(reg, digest, dest, expect_size=None):
    """下载 blob 到文件; 连接被重置时按 Range 断点续传 (最多 8 轮)."""
    done = os.path.getsize(dest) if os.path.exists(dest) else 0
    for attempt in range(8):
        try:
            headers = {"Range": "bytes=%d-" % done} if done else None
            r = reg.request("/v2/%s/blobs/%s" % (reg.repo, digest),
                            headers=headers)
            if r.status == 200 and done:
                done = 0    # 服务端忽略 Range, 从头下载
            total = done
            with open(dest, "ab" if done else "wb") as f:
                while True:
                    buf = r.read(CHUNK)
                    if not buf:
                        break
                    f.write(buf)
                    total += len(buf)
            if expect_size is not None and total != expect_size:
                raise RegistryError("blob 大小不符: %s != %s"
                                    % (total, expect_size))
            return total
        except urllib.error.HTTPError as e:
            if e.code == 416 and expect_size is not None \
                    and os.path.exists(dest) \
                    and os.path.getsize(dest) == expect_size:
                return expect_size        # 已是完整文件
            if e.code == 404:
                raise
            done = os.path.getsize(dest) if os.path.exists(dest) else 0
            if attempt >= 7:
                raise
            time.sleep(2 * (attempt + 1))
        except (urllib.error.URLError, ConnectionError, TimeoutError,
                RegistryError) as e:
            done = os.path.getsize(dest) if os.path.exists(dest) else 0
            if attempt >= 7:
                raise
            wait = min(20, 2 * (attempt + 1))
            print("  下载中断 (%s), %.0fs 后从 %s 处续传 ..."
                  % (type(e).__name__, wait, human(done)))
            time.sleep(wait)
    raise RegistryError("下载重试用尽: %s" % digest)


def materialize_layer(raw_path, out_path):
    """原始 blob (可能 gzip) -> 未压缩层 tar; 返回 (size, sha256hex)."""
    hasher = hashlib.sha256()
    size = 0
    with open(raw_path, "rb") as raw:
        head = raw.read(2)
        raw.seek(0)
        src = gzip.GzipFile(fileobj=raw) if head == b"\x1f\x8b" else raw
        with open(out_path, "wb") as out:
            while True:
                buf = src.read(CHUNK)
                if not buf:
                    break
                hasher.update(buf)
                out.write(buf)
                size += len(buf)
    return size, hasher.hexdigest()


def add_bytes(tar, name, data):
    info = tarfile.TarInfo(name)
    payload = data.encode("utf-8")
    info.size = len(payload)
    import io
    tar.addfile(info, io.BytesIO(payload))


def main():
    parser = argparse.ArgumentParser(
        description="无 Docker 环境下拉取指定平台镜像并打包为 docker save tar")
    parser.add_argument("image", help="镜像名[:tag], 如 grafana/grafana:11.6.0")
    parser.add_argument("-o", "--output", default=None, help="输出 tar 路径")
    parser.add_argument("--os", dest="os_name", default="linux",
                        help="目标平台 os (默认 linux)")
    parser.add_argument("--arch", default="arm64",
                        help="目标平台架构 (默认 arm64)")
    args = parser.parse_args()

    if ":" in args.image:
        repo, tag = args.image.rsplit(":", 1)
    else:
        repo, tag = args.image, "latest"

    print("== 拉取 %s:%s (%s/%s) ==" % (repo, tag, args.os_name, args.arch))

    reg = None
    last_err = None
    for endpoint in ENDPOINTS:
        try:
            candidate = Registry(endpoint, repo)
            candidate._refresh_token()
            print("尝试镜像源: %s ..." % endpoint)
            doc = get_manifest(candidate, tag)
            reg = candidate
            print("使用镜像源: %s" % endpoint)
            break
        except urllib.error.HTTPError as e:
            if e.code == 404:
                raise SystemExit("镜像 %s:%s 不存在 (404)" % (repo, tag))
            last_err = e
        except Exception as e:            # URLError / 重置等 -> 换下一个源
            last_err = e
    if reg is None:
        raise SystemExit("所有镜像源均不可用: %r" % (last_err,))

    # manifest list / OCI index -> 取目标平台的 image manifest
    if "manifests" in doc:
        digest = select_platform(doc, args.os_name, args.arch)
        doc = get_manifest(reg, digest)

    config_digest = doc["config"]["digest"]
    layers = doc["layers"]
    print("镜像清单就绪: %d 层, config %s" % (len(layers), config_digest[:19]))

    # config blob (小文件, 直接读入)
    r = reg.request("/v2/%s/blobs/%s" % (reg.repo, config_digest))
    config_bytes = r.read()
    config = json.loads(config_bytes.decode("utf-8"))
    print("镜像 architecture=%s os=%s" % (config.get("architecture"),
                                           config.get("os")))
    diff_ids = (config.get("rootfs") or {}).get("diff_ids") or []
    if len(diff_ids) != len(layers):
        raise SystemExit("config.diff_ids (%d) 与层数 (%d) 不一致"
                         % (len(diff_ids), len(layers)))

    out = args.output or "%s-%s-%s.tar" % (repo.replace("/", "_"), tag,
                                            args.arch)
    out_dir = os.path.dirname(os.path.abspath(out))
    os.makedirs(out_dir, exist_ok=True)
    tmpdir = tempfile.mkdtemp(prefix="imgtar-", dir=out_dir)
    try:
        layer_files = []
        for i, layer in enumerate(layers, 1):
            raw = os.path.join(tmpdir, "raw-%02d" % i)
            tar_path = os.path.join(tmpdir, "layer-%02d.tar" % i)
            print("下载层 %d/%d (压缩 %s) ..."
                  % (i, len(layers), human(layer.get("size"))))
            download_blob(reg, layer["digest"], raw, layer.get("size"))
            _, diff_id = materialize_layer(raw, tar_path)
            os.remove(raw)
            expect = diff_ids[i - 1]
            if "sha256:" + diff_id != expect:
                raise SystemExit(
                    "层 %d 校验失败: 期望 diff_id %s, 实际 sha256:%s"
                    % (i, expect, diff_id))
            layer_files.append((diff_id + ".tar", tar_path))
            print("  层 %d/%d 完成 (解压后 %s)"
                  % (i, len(layers), human(os.path.getsize(tar_path))))

        config_name = config_digest.split(":", 1)[1] + ".json"
        manifest = [{"Config": config_name,
                     "RepoTags": ["%s:%s" % (repo, tag)],
                     "Layers": [name for name, _ in layer_files]}]
        print("打包 %s ..." % out)
        with tarfile.open(out, "w") as tar:
            add_bytes(tar, "manifest.json",
                      json.dumps(manifest, ensure_ascii=False))
            add_bytes(tar, "repositories",
                      json.dumps({repo: {tag: config_digest.split(":", 1)[1]}},
                                ensure_ascii=False))
            add_bytes(tar, config_name, config_bytes.decode("utf-8"))
            for name, path in layer_files:
                info = tarfile.TarInfo(name)
                info.size = os.path.getsize(path)
                with open(path, "rb") as f:
                    tar.addfile(info, f)
        print("完成: %s (%s)" % (out, human(os.path.getsize(out))))
        print("RepoTags: %s:%s  (执行机 docker load -i 后即可用)"
              % (repo, tag))
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)


if __name__ == "__main__":
    main()
