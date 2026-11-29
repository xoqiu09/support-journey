"""Command-line entry point for the support journey."""

import argparse
import json
import logging
import os
import re
import sys
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory

from .deps import DEPS, MissingDependencies, dependency_imports, locked_commits
from .journal import jsonl
from .sensitive import configured_sensitive_values, contains_sensitive_value


STEP_LABELS = {
    "memory": "记忆", "retrieve": "检索", "draft": "起草", "check": "质检",
    "act": "办理", "watch": "监控",
}


def parser():
    cli = argparse.ArgumentParser(prog="python3 -m supportjourney", description="客服流程演示")
    commands = cli.add_subparsers(dest="command", required=True)
    run = commands.add_parser("run", help="运行一个场景")
    run.add_argument("scenario_id", type=int)
    run.add_argument("--model", choices=("fake", "http", "replay"), default="fake",
                     help="草稿来源，默认 fake")
    run.add_argument("--recording", type=Path, metavar="FILE", help="replay 读取的回答记录")
    run.add_argument("--record", type=Path, metavar="FILE", help="http 场景结束后保存回答")
    run.add_argument("--judge", choices=("none", "http", "replay"), default="none",
                     help="答复质检方式，默认关键词规则（none）")
    run.add_argument("--judge-recording", type=Path, metavar="FILE", help="模型判定回放读取的记录")
    run.add_argument("--judge-record", type=Path, metavar="FILE", help="场景结束后保存 HTTP 判定")
    trace = commands.add_parser("trace", help="按场景或调用编号追查记录")
    trace.add_argument("id", metavar="TRACE_ID|REQUEST_ID")
    trace.add_argument("--out", type=Path, required=True, metavar="DIR")
    commands.add_parser("export", help="导出九个场景").add_argument(
        "--out", type=Path, required=True, metavar="FILE",
    )
    return cli


def print_run(scenario):
    rows = scenario["steps"]
    scenario_timing = any(row.get("model_kind") in ("http", "replay") for row in rows)
    print(f"场景 {scenario['id']}｜{scenario['title']}（轨迹 {rows[0]['trace_id']}）")
    for row in rows:
        if row["step"] == "memory":
            turn = row["turn"]
            print(f"客户｜第 {turn} 轮，{scenario['messages'][turn - 1]}")
        step = STEP_LABELS[row["step"]]
        summary = row["summary"]
        if row["step"] == "check":
            if "reply" in row:
                summary += "。" + " ".join(row["reply"].splitlines())
            if "judge_kind" in row:
                why = " ".join(row["judge_why"].splitlines())
                summary += f"（模型判定 {row['judge_kind']}，{why}）"
        if row["kind"] == "model" and row.get("model_kind") in ("http", "replay"):
            model = " ".join(filter(None, (row["model_kind"], row.get("model_name"))))
            summary += f"（{model}）"
        print(f"{step}｜{summary}")
        if row["step"] == "watch":
            for alert in scenario["alerts"]:
                request_ids = "、".join(alert["request_ids"])
                if alert["type"] == "slow_call":
                    seconds = Decimal(str(alert["latency_ms"])) / 1000
                    threshold = Decimal(str(alert["threshold_ms"])) / 1000
                    if scenario_timing:
                        timing = f"按场景设定计时 {seconds.normalize():f} 秒，触发慢调用告警。"
                    else:
                        timing = f"模型答复成功，用时 {seconds.normalize():f} 秒，"
                    print(f"告警｜{timing}"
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


def validate_output_path(path):
    resolved = path.resolve()
    if any(parent.exists() and parent.samefile(DEPS) for parent in (resolved, *resolved.parents)):
        raise ValueError("输出位置须在 .deps 之外")


def existing_ancestor(path):
    for candidate in (path, *path.parents):
        if candidate.exists():
            return candidate
    raise FileNotFoundError("找不到记录文件所在的目录")


def same_recording_target(draft, judge, *, probe_missing):
    draft, judge = draft.resolve(), judge.resolve()
    if draft == judge:
        return True
    draft_anchor, judge_anchor = existing_ancestor(draft), existing_ancestor(judge)
    if not draft_anchor.samefile(judge_anchor):
        return False
    if draft == draft_anchor or judge == judge_anchor:
        return draft == draft_anchor and judge == judge_anchor
    if not probe_missing:
        return False

    # Neither target exists. Let the destination filesystem compare the names,
    # including any missing parent directories, inside an isolated directory.
    with TemporaryDirectory(dir=draft_anchor) as directory:
        probe = Path(directory)
        draft_probe = probe / draft.relative_to(draft_anchor)
        draft_probe.parent.mkdir(parents=True, exist_ok=True)
        draft_probe.touch(exist_ok=False)
        return (probe / judge.relative_to(judge_anchor)).is_file()


def write_output(path, contents, *, atomic=False):
    validate_output_path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    if atomic:
        from .watch import atomic_output

        with atomic_output(path) as target:
            target.write(contents)
    else:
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


class CheckedDraft:
    def __init__(self, model, sensitive_values, *, record=False):
        self.model = model
        self.sensitive_values = sensitive_values
        self.answers = [] if record else None

    def answer(self, case, passages):
        # The HTTP parser can log invalid citations before it returns the answer.
        logger = logging.getLogger("answercheck.models")

        def safe_log(record):
            return not any(contains_sensitive_value(text, self.sensitive_values)
                           for text in (record.getMessage(), *record.args) if isinstance(text, str))

        logger.addFilter(safe_log)
        try:
            answer = self.model.answer(case, passages)
        finally:
            logger.removeFilter(safe_log)

        text_fields = (answer["case_id"], answer["answer"], *answer["citations"], *answer.get("retrieved", ()))
        if any(contains_sensitive_value(text, self.sensitive_values) for text in text_fields):
            raise ValueError("草稿包含已配置的密钥或接口地址，已拒绝")
        if self.answers is not None:
            self.answers.append(answer)
        return answer


def run_scenario(args):
    from .journey import Journey

    with dependency_imports():
        from answercheck.models import HttpChatModel, ReplayModel
        if args.judge != "none":
            from answercheck.judge import HttpJudge, ReplayJudge

    draft_file = args.record or args.recording
    judge_file = args.judge_record or args.judge_recording
    if draft_file and judge_file:
        for output in (args.record, args.judge_record):
            if output is not None:
                validate_output_path(output)
        both_outputs = args.record is not None and args.judge_record is not None
        if same_recording_target(draft_file, judge_file, probe_missing=both_outputs):
            raise ValueError("草稿和模型判定须使用不同的记录文件")

    model = None
    model_name = None
    sensitive_values = configured_sensitive_values() if args.model != "fake" else ()
    if args.model == "http":
        try:
            adapter = HttpChatModel()
            model_name = os.environ["OPENAI_MODEL"].strip()
            if contains_sensitive_value(model_name, sensitive_values):
                raise ValueError("OPENAI_MODEL 须为模型名称")
        except ValueError as error:
            print(f"数据处理失败。{error}", file=sys.stderr)
            return 2
        model = CheckedDraft(adapter, sensitive_values, record=args.record is not None)
    elif args.model == "replay":
        try:
            adapter = ReplayModel(args.recording)
        except (OSError, ValueError) as error:
            if contains_sensitive_value(str(error), sensitive_values):
                raise ValueError("回放记录包含已配置的密钥或接口地址，已拒绝") from None
            raise
        model = CheckedDraft(adapter, sensitive_values)

    judge = None
    if args.judge == "http":
        try:
            judge = HttpJudge()
        except ValueError as error:
            print(f"数据处理失败。{error}", file=sys.stderr)
            return 2
    elif args.judge == "replay":
        judge = ReplayJudge(args.judge_recording)

    journey = Journey(model, model_kind=args.model, model_name=model_name,
                      judge=judge, judge_kind=args.judge, record_judgements=args.judge_record is not None)
    result = journey.run(args.scenario_id)
    if args.record is not None:
        write_output(args.record, jsonl(model.answers), atomic=True)
    if args.judge_record is not None:
        write_output(args.judge_record, jsonl(journey.judgements), atomic=True)
    print_run(result)
    return 0


def main():
    cli = parser()
    args = cli.parse_args()
    if args.command == "run":
        if args.model == "replay" and args.recording is None:
            cli.error("使用 replay 需要指定 --recording FILE")
        if args.model != "replay" and args.recording is not None:
            cli.error("--recording 仅用于 replay")
        if args.model != "http" and args.record is not None:
            cli.error("--record 仅用于 http")
        if args.judge == "replay" and args.judge_recording is None:
            cli.error("使用 --judge replay 需要指定 --judge-recording FILE")
        if args.judge != "replay" and args.judge_recording is not None:
            cli.error("--judge-recording 仅用于 --judge replay")
        if args.judge != "http" and args.judge_record is not None:
            cli.error("--judge-record 仅用于 --judge http")
    try:
        locked_commits()
        if args.command == "run":
            return run_scenario(args)

        from .journey import Journey

        journey = Journey()
        if args.command == "trace":
            print_trace(journey, args.id, args.out)
        else:
            write_output(args.out, json.dumps(journey.export(), ensure_ascii=False, indent=2) + "\n")
            print(f"已导出 {len(journey.scenarios)} 个场景到 {args.out}")
    except (MissingDependencies, ValueError, OSError) as error:
        message = str(error)
        if (args.command == "run" and args.judge != "none"
                and contains_sensitive_value(message, configured_sensitive_values())):
            message = "模型判定遇到包含已配置密钥或接口地址的内容，已拒绝"
        print(message, file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
