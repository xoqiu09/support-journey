"""Command-line entry point for the support journey."""

import argparse
import json
import re
import sys
from decimal import Decimal
from pathlib import Path

from .deps import DEPS, MissingDependencies, locked_commits
from .journal import jsonl


STEP_LABELS = {
    "memory": "记忆", "retrieve": "检索", "draft": "起草", "check": "质检",
    "act": "办理", "watch": "监控",
}


def parser():
    cli = argparse.ArgumentParser(prog="python3 -m supportjourney", description="离线客服演示")
    commands = cli.add_subparsers(dest="command", required=True)
    commands.add_parser("run", help="运行一个场景").add_argument("scenario_id", type=int)
    trace = commands.add_parser("trace", help="按场景或调用编号追查记录")
    trace.add_argument("id", metavar="TRACE_ID|REQUEST_ID")
    trace.add_argument("--out", type=Path, required=True, metavar="DIR")
    commands.add_parser("export", help="导出九个场景").add_argument(
        "--out", type=Path, required=True, metavar="FILE",
    )
    return cli


def print_run(scenario):
    rows = scenario["steps"]
    print(f"场景 {scenario['id']}｜{scenario['title']}（轨迹 {rows[0]['trace_id']}）")
    for row in rows:
        step = STEP_LABELS[row["step"]]
        summary = row["summary"]
        if row["step"] == "check" and "reply" in row:
            summary += "。" + " ".join(row["reply"].splitlines())
        print(f"{step}｜{summary}")
        if row["step"] == "watch":
            for alert in scenario["alerts"]:
                request_ids = "、".join(alert["request_ids"])
                if alert["type"] == "slow_call":
                    seconds = Decimal(str(alert["latency_ms"])) / 1000
                    threshold = Decimal(str(alert["threshold_ms"])) / 1000
                    print(f"告警｜模型答复成功，用时 {seconds.normalize():f} 秒，"
                          f"超过 {threshold.normalize():f} 秒提醒门槛。调用编号 {request_ids}。")
                else:
                    print(f"告警｜{alert['type']}，调用 {request_ids}")
    final = scenario["final"]
    address = "改址已办理" if final["address_change_completed"] else "地址未改"
    outcome = {
        "done": "已完成", "passed": "已通过", "blocked": "已拦截", "refused": "已拒绝",
        "failed": "失败", "pending_approval": "待审批",
    }[final["outcome"]]
    approved = final["approved_refund_count"]
    refunded = final["refund_count"]
    refunds = (f"批准了 {approved} 笔退款，实际退了 {refunded} 笔"
               if approved != refunded else f"退款 {refunded} 笔")
    print(f"停在{STEP_LABELS[final['stop_step']]}（{outcome}）。{address}，"
          f"{refunds}（{final['refunded_cents']} 分）。")


def write_output(path, contents):
    if path.resolve().is_relative_to(DEPS.resolve()):
        raise ValueError("输出位置须在 .deps 之外")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(contents, encoding="utf-8", newline="\n")


def print_trace(journey, identifier, directory):
    match = re.fullmatch(r"sj-([1-9][0-9]*)(?:-r[0-9]{2,})?", identifier)
    if not match:
        raise ValueError(f"找不到轨迹或调用：{identifier}")

    steps = journey.run(int(match[1]))["steps"]
    if identifier == steps[0]["trace_id"]:
        selected = steps
    else:
        by_id = {row["request_id"]: row for row in steps}
        row = by_id.get(identifier)
        if row is None:
            raise ValueError(f"找不到轨迹或调用：{identifier}")
        parent = row
        while parent["kind"] != "step":
            parent = by_id[parent["parent_request_id"]]
        selected = [parent, row] if parent is not row else [row]

    output = jsonl(selected)
    write_output(directory / f"{identifier}.jsonl", output)
    print(output, end="")


def main():
    args = parser().parse_args()
    try:
        locked_commits()
        from .journey import Journey

        journey = Journey()
        if args.command == "run":
            print_run(journey.run(args.scenario_id))
        elif args.command == "trace":
            print_trace(journey, args.id, args.out)
        else:
            write_output(args.out, json.dumps(journey.export(), ensure_ascii=False, indent=2) + "\n")
            print(f"已导出 {len(journey.scenarios)} 个场景到 {args.out}")
    except (MissingDependencies, ValueError, OSError) as error:
        print(error, file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
