"""研发经理执行合并的唯一入口。

用法（研发经理会话里只允许跑这一条）：

    python app/merge_task.py --token <一次性令牌>

它只做三件事：把令牌发给本机看板服务、打印结果、用退出码表达成功/失败。
真正的 diff 复核、只暂存认领文件、commit 都由服务端完成。
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import urllib.error
import urllib.request


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="执行一次已审批的合并")
    parser.add_argument("--token", required=True, help="BOSS 审批后签发的一次性令牌")
    parser.add_argument(
        "--url",
        default=os.environ.get("VC_URL") or "http://127.0.0.1:8850",
        help="看板服务地址（默认取 VC_URL 或 127.0.0.1:8850）",
    )
    args = parser.parse_args(argv)

    payload = json.dumps({"token": args.token}).encode("utf-8")
    request = urllib.request.Request(
        args.url.rstrip("/") + "/api/merge/execute",
        payload,
        {"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=120) as response:
            result = json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        try:
            error = json.loads(exc.read().decode("utf-8"))
        except ValueError:
            error = {"error": f"HTTP {exc.code}", "message": ""}
        print(f"MERGE_FAILED: {error.get('error')} {error.get('message')}", file=sys.stderr)
        return 2
    except Exception as exc:  # noqa: BLE001 - CLI 兜底
        print(f"MERGE_FAILED: {exc}", file=sys.stderr)
        return 3

    if result.get("conflict"):
        print("MERGE_CONFLICT: " + ", ".join(result.get("files") or []))
        print("任务已转「冲突」：BOSS 授权后，由研发经理在主工作区解冲突，再提交复核。")
        return 4
    print(f"MERGED: sha={result.get('sha')}")
    print("files: " + ", ".join(result.get("files") or []))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
