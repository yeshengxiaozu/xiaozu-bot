#!/usr/bin/env python
"""单独跑一遍 gdlevelsearch 的数据更新，不需要连 QQ、不需要起 bot。

用法（必须在仓库根目录跑，因为有几个模块用的是相对 CWD 的路径）：

    python scripts/run_updater.py            # 跑全部任务，按依赖闭包发布
    python scripts/run_updater.py --continue  # 只影响下面「指定任务」模式
    python scripts/run_updater.py nlw ids     # 只跑指定的任务

完整流水线永远跑完所有互不相关的任务：单个任务失败只跳过它的直接下游，
成功分支照常发布，失败分支保留 data/ 里的旧快照。--continue 只控制
「指定任务」模式遇错后要不要接着跑后面的任务。

跑完会打印每个任务的成败，以及 data/ 下各个 json 的大小和更新时间。
"""

import argparse
import sys
import time
from pathlib import Path

SCRIPTS_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(SCRIPTS_DIR))

# Load the updater through its real package name. Adding gdlevelsearch/ to
# sys.path and importing a top-level `updater` used to break inside
# jobs/metadata.py, whose `from ...api.http` needs a package that deep:
# `updater.jobs.metadata` is only three levels, so the import fails before any
# job is selected. _bootstrap installs the package shells so the import works
# without executing gdlevelsearch/__init__.py (which needs the whole bot).
from _bootstrap import REPO_ROOT, load_env, load_gdlevelsearch

# 必须在 import 下面的 jobs 之前：几个模块在 import 期就把 key 读进
# 模块级变量（gddlapi.apikey），读早了等于没读。
load_env()

PLUGIN_DIR = REPO_ROOT / "xiaozu_bot" / "plugins" / "gdlevelsearch"
UPDATER_PACKAGE = "xiaozu_bot.plugins.gdlevelsearch.updater"


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "jobs",
        nargs="*",
        help="只跑这些任务（不填就是全部）。可选：见 updater/runner.py 的 JOBS",
    )
    parser.add_argument(
        "--continue",
        dest="keep_going",
        action="store_true",
        help="指定任务模式下，某个任务失败也继续跑后面的",
    )
    args = parser.parse_args()

    if Path.cwd() != REPO_ROOT:
        print(f"! 请在仓库根目录运行：cd {REPO_ROOT}", file=sys.stderr)
        return 2

    import asyncio

    load_gdlevelsearch()
    from xiaozu_bot.plugins.gdlevelsearch.updater import runner
    from xiaozu_bot.plugins.gdlevelsearch.updater.paths import (
        DATA_DIR,
        STAGING_DIR,
        ensure_dirs,
        publish,
    )

    ensure_dirs()
    started = time.time()

    if args.jobs:
        unknown = [j for j in args.jobs if j not in runner.JOBS]
        if unknown:
            print(f"! 没有这些任务：{', '.join(unknown)}", file=sys.stderr)
            print(f"  可选：{', '.join(runner.JOBS)}", file=sys.stderr)
            return 2

        # 只跑指定的几个：写进 staging，跑完手动发布。
        # 注意这样可能只发布一部分文件，其余的还是上一次的。
        print(f"== 只跑 {len(args.jobs)} 个任务：{', '.join(args.jobs)}")
        print(f"   中间产物写到 {STAGING_DIR}")
        # 上一次失败留下的中间产物不能被这一轮当成自己的输出发布出去：
        # 不带 allowed 的 publish() 会搬走 staging 里所有文件。
        runner.clear_staging()
        ok, failed = [], []
        published_names: set[str] = set()
        for name in args.jobs:
            job_started = time.time()
            print(f"-- {name} ... ", end="", flush=True)
            try:
                result = runner.JOBS[name]()
                # A job that "succeeds" without writing its declared outputs
                # would otherwise be published as nothing while looking fine.
                missing = [
                    f for f in runner.OUTPUTS[name] if not (STAGING_DIR / f).exists()
                ]
                if missing:
                    raise RuntimeError(f"没有生成输出：{', '.join(missing)}")
            except Exception as e:
                failed.append((name, e))
                print(f"失败 ({time.time() - job_started:.1f}s): {type(e).__name__}: {e}")
                if not args.keep_going:
                    print("   (加 --continue 可以让它接着跑后面的任务)")
                    break
            else:
                ok.append(name)
                published_names.update(runner.OUTPUTS[name])
                if name == "getmetadata" and isinstance(result, dict):
                    # getmetadata rewrites the files it managed to enrich; the
                    # rest keep their live snapshot.
                    published_names.update(result.get("processed") or ())
                print(f"OK ({time.time() - job_started:.1f}s)")
        if failed and not args.keep_going:
            print("\n有任务失败，不发布，data/ 保持原样")
        else:
            moved = publish(allowed=published_names)
            print(f"\n已发布 {len(moved)} 个文件：{', '.join(moved) or '（无）'}")
            rejected = sorted(
                n for n in published_names - set(moved) if (STAGING_DIR / n).exists()
            )
            if rejected:
                print(f"! 这些文件被拒绝发布（旧快照保留）：{', '.join(rejected)}")
            print(f"\n已发布 {len(moved)} 个文件：{', '.join(moved) or '（无）'}")
    else:
        # 跑完整流水线：按直接依赖调度，只发布成功的闭包
        print(f"== 跑完整流水线，共 {len(runner.JOBS)} 个任务")
        for name, deps in runner.DEPS.items():
            print(f"   依赖：{name} <- {', '.join(deps)}")
        try:
            results = asyncio.run(runner.run_all_async())
        except Exception as e:
            print(f"\n== 流水线异常：{e}")
            print(f"   中间产物留在 {STAGING_DIR} 方便排查")
            return 1
        ok, failed = results["success"], results["failed"]
        skipped = results.get("skipped") or []
        print(f"\n== 成功 {len(ok)}：{', '.join(ok)}")
        if failed:
            print(f"== 失败 {len(failed)}：")
            for entry in failed:
                print(f"   - {entry['job']} [{entry['type']}] {entry['error']}")
        if skipped:
            print(f"== 跳过 {len(skipped)}：")
            for entry in skipped:
                print(f"   - {entry['job']}：{entry['reason']}"
                      f"（{', '.join(entry['missing'])}）")
        print(f"== 已发布 {len(results['published'])} 个文件："
              f"{', '.join(results['published']) or '（无）'}")
        print("   失败分支的旧快照保持不动")

    print(f"\n== 共用时 {time.time() - started:.1f}s")
    for name, e in failed if args.jobs else []:
        print(f"   ✖ {name}: {type(e).__name__}: {e}")

    print(f"\n== {DATA_DIR} 现状：")
    data_files = sorted(DATA_DIR.glob("*.json")) if DATA_DIR.exists() else []
    if not data_files:
        print("   (空的 —— 一个 json 都没有，搜索会查不到任何东西)")
    for f in data_files:
        stat = f.stat()
        age = time.time() - stat.st_mtime
        print(f"   {f.name:<28} {stat.st_size / 1024:>9.1f} KB   {age / 3600:>6.1f} 小时前")

    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
