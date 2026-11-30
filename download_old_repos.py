#!/usr/bin/env python3
"""
批量下载 old.csv 中列出的 GitHub 仓库到 old/ 目录。

规则：
1. 目录名默认使用项目名（仓库名）
2. 若仓库名重复，则目录名改为 "作者名-项目名"
3. 使用 --depth 1 浅克隆，不下载历史提交记录（更快）

用法：
    python download_old_repos.py                  # 下载全部
    python download_old_repos.py --jobs 8         # 指定并发数
    python download_old_repos.py --retry-only     # 只重试失败的
    python download_old_repos.py --dry-run        # 只打印计划，不下载
"""

import argparse
import os
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

PROJECT_DIR = Path(__file__).parent
CSV_FILE = PROJECT_DIR / "old.csv"
OLD_DIR = PROJECT_DIR / "old"
REPORT_FILE = OLD_DIR / "_download_report.csv"

# git 通用配置：不弹交互式认证、不走交互式凭证助手
# GIT_CONFIG_GLOBAL=/dev/null 用于忽略全局配置里的
#   url.git@github.com:.insteadOf=https://github.com/
# 该重写会把 HTTPS 换成 SSH，而 SSH 不经过 HTTP(S)_PROXY，直连 GitHub 极慢/卡死。
GIT_ENV = {
    **os.environ,
    "GIT_TERMINAL_PROMPT": "0",
    "GIT_ASKPASS": "echo",
    "GCM_INTERACTIVE": "never",
    "GIT_CONFIG_GLOBAL": "/dev/null",
}


def parse_urls(csv_file: Path) -> list[tuple[str, str, str]]:
    """从 CSV 读取 URL，返回 (url, owner, repo) 列表（去重、保持顺序）"""
    items = []
    seen = set()
    with open(csv_file, "r", encoding="utf-8") as f:
        for line in f:
            url = line.strip()
            if not url or url.startswith("#") or not url.startswith("https://github.com/"):
                continue
            parts = [p for p in url.split("/") if p]
            if len(parts) < 4:
                continue
            owner, repo = parts[2], parts[3]
            repo = repo.removesuffix(".git")
            if url in seen:
                continue
            seen.add(url)
            items.append((url, owner, repo))
    return items


def build_plan(items: list[tuple[str, str, str]]) -> list[dict]:
    """根据重名情况计算每个仓库的目标目录名"""
    counts: dict[str, int] = {}
    for _, _, repo in items:
        counts[repo] = counts.get(repo, 0) + 1

    plan = []
    for url, owner, repo in items:
        # 仓库名重复 -> 用 "作者-项目名" 区分
        dirname = f"{owner}-{repo}" if counts[repo] > 1 else repo
        plan.append({
            "url": url,
            "owner": owner,
            "repo": repo,
            "dirname": dirname,
            "renamed": counts[repo] > 1,
        })
    return plan


def is_downloaded(target: Path) -> bool:
    """目录已存在且是完整的克隆 -> 认为已下载。

    完整性判断：.git/HEAD 存在，且没有遗留的 shallow.lock / index.lock
    （中断的克隆会留下这些锁文件，且 HEAD 往往缺失）。
    """
    if not target.is_dir():
        return False
    git_dir = target / ".git"
    if not git_dir.is_dir():
        return False
    if not (git_dir / "HEAD").exists():
        return False
    for lock in ("shallow.lock", "index.lock", "config.lock"):
        if (git_dir / lock).exists():
            return False
    return any(target.iterdir())


def clone_repo(job: dict, retries: int = 2) -> tuple[bool, str]:
    """浅克隆单个仓库，返回 (成功, 信息)"""
    target = OLD_DIR / job["dirname"]
    url = job["url"]

    if is_downloaded(target):
        return True, "已存在，跳过"

    for attempt in range(1, retries + 1):
        if target.exists():
            subprocess.run(["rm", "-rf", str(target)], check=False)
        cmd = [
            "git", "clone",
            "--depth", "1",          # 不下载历史提交记录
            "--single-branch",
            "--quiet",
            url,
            str(target),
        ]
        try:
            proc = subprocess.run(cmd, env=GIT_ENV, capture_output=True, text=True, timeout=600)
        except subprocess.TimeoutExpired:
            msg = f"超时({600}s)"
            if attempt < retries:
                time.sleep(2)
                continue
            return False, msg

        if proc.returncode == 0:
            return True, "成功"

        err = (proc.stderr or "").strip().splitlines()
        msg = err[-1] if err else f"exit {proc.returncode}"
        if attempt < retries:
            time.sleep(2 * attempt)
            continue
        return False, msg

    return False, "未知错误"


def main():
    parser = argparse.ArgumentParser(description="批量下载 old.csv 中的 GitHub 仓库")
    parser.add_argument("--jobs", type=int, default=8, help="并发下载数（默认 8）")
    parser.add_argument("--retry-only", action="store_true", help="只下载之前失败的仓库")
    parser.add_argument("--dry-run", action="store_true", help="只显示下载计划")
    args = parser.parse_args()

    if not CSV_FILE.exists():
        print(f"❌ 找不到 {CSV_FILE}")
        return 1

    items = parse_urls(CSV_FILE)
    plan = build_plan(items)
    OLD_DIR.mkdir(exist_ok=True)

    renamed = [p for p in plan if p["renamed"]]
    print(f"📋 共 {len(plan)} 个仓库待处理")
    if renamed:
        print(f"   重名需加作者名 ({len(renamed)} 个):")
        for p in renamed:
            print(f"     {p['repo']} -> {p['dirname']}")

    if args.dry_run:
        print("\n📝 下载计划:")
        for p in plan:
            print(f"   {p['url']}  ->  old/{p['dirname']}")
        return 0

    if args.retry_only and REPORT_FILE.exists():
        import csv
        failed = set()
        with open(REPORT_FILE, "r", encoding="utf-8") as f:
            for row in csv.DictReader(f):
                if row.get("status") == "失败":
                    failed.add(row["url"])
        if failed:
            plan = [p for p in plan if p["url"] in failed]
            print(f"🔁 仅重试 {len(plan)} 个失败仓库")
        else:
            print("✅ 没有失败的仓库")
            return 0

    results = []
    start = time.time()
    done = 0
    lock_out = print

    with ThreadPoolExecutor(max_workers=args.jobs) as ex:
        futures = {ex.submit(clone_repo, p): p for p in plan}
        for fut in as_completed(futures):
            job = futures[fut]
            ok, msg = fut.result()
            done += 1
            results.append({**job, "status": "成功" if ok else "失败", "message": msg})
            flag = "✅" if ok else "❌"
            lock_out(f"  [{done}/{len(plan)}] {flag} {job['owner']}/{job['repo']} — {msg}")

    elapsed = time.time() - start

    import csv
    with open(REPORT_FILE, "w", encoding="utf-8", newline="") as f:
        w = csv.DictWriter(f, fieldnames=["url", "owner", "repo", "dirname", "status", "message"])
        w.writeheader()
        for r in sorted(results, key=lambda x: x["url"]):
            w.writerow({k: r[k] for k in w.fieldnames})

    success = sum(1 for r in results if r["status"] == "成功")
    failed = len(results) - success
    print(f"\n{'=' * 50}")
    print(f"✅ 成功: {success}    ❌ 失败: {failed}    ⏱️  用时: {elapsed:.1f}s")
    print(f"📄 报告: {REPORT_FILE}")

    if failed:
        print("\n失败的仓库:")
        for r in results:
            if r["status"] == "失败":
                print(f"   - {r['owner']}/{r['repo']}: {r['message']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
