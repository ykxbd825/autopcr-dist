"""从上游 cc004/autopcr 源码构建手机端代码包（GitHub Actions 与本地通用，只用标准库）。

产物（默认 dist/）：
  autopcr_code.zip        代码包（文件名固定，配合 releases/latest/download 使用）
  autopcr_update.json     清单：commit / file / sha256 / size / content_sha256 / notes
  notes.md                这次更新的提交说明（给发布用）

做三件事：
  1. 把上游源码里手机端用不到的部分裁掉（网页前端、jjc 推理、onnx、字体）；
  2. 注入手机端必需的三处补丁（patch_source.py，锚点缺失会直接失败而不是打出坏包）；
  3. 计算内容指纹 content_sha256 —— App 用它判断本地代码是不是同一份。

用法：
  python build_dist.py --src <上游仓库根目录> --out dist --notes "本次更新说明"
  python build_dist.py --src ../autopcr/app --bridge bridge/mobile_main.py --out dist
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import subprocess
import sys
import zipfile

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from patch_source import PATCHES, apply_all  # noqa: E402

HERE = os.path.dirname(os.path.abspath(__file__))

SKIP_DIRS = {"__pycache__", ".git", "cache", "result", "log", "node_modules"}
SKIP_SUFFIX = (".pyc", ".pyo")
# 手机端不用的东西：网页前端、jjc 推理（onnx 模型）
DROP_PATHS = {
    "autopcr/http_server/web",
    "autopcr/jjc_server",
    "autopcr/http_server/ClientApp",
    "autopcr/http_server/client_version",
}
# data/ 里只有这两个是运行时必需的：constdata.py 在 import 期就读 extraDrops.json，
# rainbow.json 由 db/dbmgr.py 用。字体（15MB）只服务「生成战报图」，jjc/*.onnx 只服务 JJC 建议。
DATA_FILES = ("extraDrops.json", "rainbow.json")


def sha256_file(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


TEXT_SUFFIX = (".py", ".json", ".txt", ".md", ".html", ".js", ".css", ".yml", ".yaml")


def read_for_zip(path: str) -> bytes:
    """读文件字节；文本类统一成 LF，避免 git autocrlf 让同一份源码算出不同指纹。"""
    with open(path, "rb") as f:
        data = f.read()
    if path.lower().endswith(TEXT_SUFFIX):
        data = data.replace(b"\r\n", b"\n")
    return data


def should_drop(rel: str) -> bool:
    for d in DROP_PATHS:
        if rel == d or rel.startswith(d + "/"):
            return True
    return False


def git_commit(src: str) -> str:
    """上游版本号。注意：src 常常是另一个 git 仓库里的子目录（CI 里就是），
    直接 `git -C src rev-parse` 会顺着父目录找到错的仓库，所以必须先确认 src 自己是仓库。"""
    if os.path.isdir(os.path.join(src, ".git")):
        try:
            return subprocess.check_output(
                ["git", "-C", src, "rev-parse", "--short", "HEAD"], text=True, stderr=subprocess.DEVNULL
            ).strip()
        except Exception:
            pass
    # tarball 解压出来的目录名通常就是 autopcr-<sha>
    name = os.path.basename(os.path.abspath(src))
    if name.startswith("autopcr-"):
        return name[len("autopcr-"):][:7]
    return "unknown"


def build(src: str, bridge: str, out: str, notes: str, commit: str | None) -> int:
    if not os.path.isdir(os.path.join(src, "autopcr")):
        print(f"{src} 里没有 autopcr/ 目录，--src 要指向上游仓库根目录", file=sys.stderr)
        return 1

    # 1) 先铺我们自己的文件（上游没有的：纯 Python 求解器）
    overlay = os.path.join(HERE, "overlay")
    copied = 0
    if os.path.isdir(overlay):
        for root, _dirs, files in os.walk(overlay):
            for fn in files:
                full = os.path.join(root, fn)
                rel = os.path.relpath(full, overlay)
                dst = os.path.join(src, rel)
                os.makedirs(os.path.dirname(dst), exist_ok=True)
                shutil.copyfile(full, dst)
                copied += 1
    print(f"overlay 文件: {copied}")

    # 2) 再注入源码补丁（锚点缺失会抛 PatchError，宁可失败也不出坏包）
    applied = apply_all(src)
    print("源码补丁:", ", ".join(applied) if applied else "（已就位）")

    os.makedirs(out, exist_ok=True)
    target = os.path.join(out, "autopcr_code.zip")
    revision = commit or git_commit(src)
    count = 0
    total = 0
    content = hashlib.sha256()  # 代码内容指纹：文件名 + 每个文件的 sha256

    def add(z: zipfile.ZipFile, full: str, rel: str) -> None:
        nonlocal count, total
        data = read_for_zip(full)
        z.writestr(rel, data)
        content.update(rel.encode("utf-8") + b"\0")
        content.update(hashlib.sha256(data).hexdigest().encode("ascii") + b"\n")
        count += 1
        total += len(data)

    with zipfile.ZipFile(target, "w", zipfile.ZIP_DEFLATED, compresslevel=9) as z:
        pkg = os.path.join(src, "autopcr")
        for root, dirs, files in os.walk(pkg):
            dirs[:] = sorted(d for d in dirs if d not in SKIP_DIRS)
            for fn in sorted(files):
                if fn.endswith(SKIP_SUFFIX):
                    continue
                full = os.path.join(root, fn)
                rel = "autopcr/" + os.path.relpath(full, pkg).replace("\\", "/")
                if should_drop(rel):
                    continue
                add(z, full, rel)
        if os.path.isfile(bridge):
            add(z, bridge, "mobile_main.py")
        else:
            print(f"找不到 {bridge}（手机端入口）", file=sys.stderr)
            return 1
        for name in DATA_FILES:
            full = os.path.join(src, "data", name)
            if not os.path.exists(full):
                print(f"警告: 上游缺少 data/{name}", file=sys.stderr)
                continue
            add(z, full, f"data/{name}")
        meta = {
            "source_commit": revision,
            "files": count,
            "raw_bytes": total,
            "content_sha256": content.hexdigest(),
            "patches": [name for name, _ in PATCHES],
        }
        z.writestr("BUILD_INFO.json", json.dumps(meta, ensure_ascii=False, indent=2))

    manifest = {
        "commit": revision,
        "file": "autopcr_code.zip",
        "sha256": sha256_file(target),
        "size": os.path.getsize(target),
        "content_sha256": content.hexdigest(),
        "notes": notes or f"autopcr {revision}",
    }
    with open(os.path.join(out, "autopcr_update.json"), "w", encoding="utf-8") as f:
        json.dump(manifest, f, ensure_ascii=False, indent=2)
    with open(os.path.join(out, "notes.md"), "w", encoding="utf-8") as f:
        f.write(f"autopcr {revision}\n\n{manifest['notes']}\n")
    with open(os.path.join(out, "version.txt"), "w", encoding="utf-8") as f:
        f.write(f"{revision} {manifest['content_sha256']}\n")

    print(f"构建完成: {target}")
    print(f"  commit={revision} files={count} 原始={total/1e6:.1f}MB -> zip={manifest['size']/1e6:.2f}MB")
    print(f"  sha256={manifest['sha256'][:16]}… content_sha256={manifest['content_sha256'][:16]}…")
    print(f"  清单: {os.path.join(out, 'autopcr_update.json')}")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--src", required=True, help="上游仓库根目录（含 autopcr/ 与 data/）")
    ap.add_argument("--bridge", default=os.path.join(HERE, "bridge", "mobile_main.py"))
    ap.add_argument("--out", default=os.path.join(HERE, "dist"))
    ap.add_argument("--notes", default="")
    ap.add_argument("--commit", default=None)
    args = ap.parse_args()
    return build(os.path.abspath(args.src), os.path.abspath(args.bridge),
                 os.path.abspath(args.out), args.notes, args.commit)


if __name__ == "__main__":
    raise SystemExit(main())
