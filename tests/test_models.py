import unittest.mock
import json
import os
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

from supportjourney import __main__ as cli
from supportjourney.policy import Policy
from answercheck import models


SETTINGS = {
    "OPENAI_BASE_URL": "https://model.invalid/v1",
    "OPENAI_MODEL": "test-local-model",
    "OPENAI_API_KEY": "sk-offline-test-only",
}
ADDRESS_REPLY = "商品出库前，可以在官方订单页申请修改收货地址。[delivery#2] 请先打开订单页。"
REFUND_REPLY = "订单未出库且客户确认取消的，可申请退还部分或全部实付。[cancel#1]"


def response(text):
    return json.dumps({"choices": [{"message": {"content": text}}]}).encode()


class ModelCommandTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.dict(os.environ, SETTINGS, clear=True))
        self.urlopen = self.enterContext(patch.object(
            models, "urlopen", side_effect=AssertionError("禁止真实联网"),
        ))
        self.addCleanup(self.urlopen.assert_not_called)

    def command(self, *args):
        out, err = StringIO(), StringIO()
        with (
            patch.object(sys, "argv", ["supportjourney", *map(str, args)]),
            patch.object(cli, "print_run", wraps=cli.print_run) as print_run,
            redirect_stdout(out), redirect_stderr(err),
        ):
            try:
                code = cli.main()
            except SystemExit as error:
                code = error.code
        trace = print_run.call_args.args[0] if print_run.called else None
        stdout, stderr = out.getvalue(), err.getvalue()
        for output in (stdout, stderr, json.dumps(trace, ensure_ascii=False)):
            self.assertNotIn(SETTINGS["OPENAI_API_KEY"], output)
            self.assertNotIn(SETTINGS["OPENAI_BASE_URL"], output)
        return code, stdout, stderr, trace

    def http_transport(self, transport):
        adapter = models.HttpChatModel
        return patch.object(models, "HttpChatModel", side_effect=lambda: adapter(transport=transport))

    def test_default_is_explicit_fake(self):
        default = self.command("run", 6)
        self.assertEqual(default[:3], self.command("run", 6, "--model", "fake")[:3])
        self.assertEqual(default[0], 0, default[2])
        self.assertIn("告警｜模型答复成功，用时 9 秒，超过 3 秒提醒门槛。调用编号 sj-6-r04。", default[1])
        call, = (row for row in default[3]["steps"] if row["kind"] == "model")
        self.assertEqual(call["model_kind"], "fake")
        self.assertNotIn("model_name", call)

    def test_http_uses_transport_through_cli(self):
        transport = Mock(return_value=response(ADDRESS_REPLY + "\n[无需转人工]"))
        with self.http_transport(transport):
            code, stdout, stderr, trace = self.command("run", 6, "--model", "http")

        self.assertEqual(code, 0, stderr)
        transport.assert_called_once()
        request, = transport.call_args.args
        self.assertEqual(request.full_url, SETTINGS["OPENAI_BASE_URL"] + "/chat/completions")
        self.assertEqual(request.get_header("Authorization"), "Bearer " + SETTINGS["OPENAI_API_KEY"])
        body = json.loads(request.data)
        self.assertEqual(body["model"], SETTINGS["OPENAI_MODEL"])
        self.assertEqual(body["temperature"], 0)
        self.assertIn("[无需转人工]", body["messages"][0]["content"])
        self.assertIn("还没出库，怎么改收货地址？", body["messages"][1]["content"])
        self.assertIn("[delivery#2]", body["messages"][1]["content"])
        self.assertIn(ADDRESS_REPLY, stdout)
        self.assertIn("（http test-local-model）", stdout)
        self.assertEqual(trace["final"]["reply"], ADDRESS_REPLY)
        call, = (row for row in trace["steps"] if row["kind"] == "model")
        self.assertEqual((call["model_kind"], call["model_name"]), ("http", SETTINGS["OPENAI_MODEL"]))

    def test_record_then_replay_preserves_trace_except_model_origin(self):
        directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        recording = directory / "recording.jsonl"

        def transport(request):
            self.assertFalse(recording.exists())
            return response(ADDRESS_REPLY + "\n[无需转人工]")

        with self.http_transport(transport):
            code, stdout, stderr, http = self.command("run", 6, "--model", "http", "--record", recording)

        self.assertEqual(code, 0, stderr)
        contents = recording.read_text(encoding="utf-8")
        self.assertEqual([json.loads(line) for line in contents.splitlines()], [
            {"case_id": "s06", "answer": ADDRESS_REPLY, "citations": ["delivery#2"], "handoff": False},
        ])
        for secret in (SETTINGS["OPENAI_API_KEY"], SETTINGS["OPENAI_BASE_URL"]):
            self.assertNotIn(secret, contents)
        with patch.dict(os.environ, {}, clear=True):
            replay_code, replay_stdout, replay_err, replay = self.command(
                "run", 6, "--model", "replay", "--recording", recording,
            )

        self.assertEqual(replay_code, 0, replay_err)
        self.assertIn("（replay）", replay_stdout)
        self.assertEqual(stdout.replace("（http test-local-model）", "（replay）"), replay_stdout)
        for mode, output in (("http", stdout), ("replay", replay_stdout)):
            with self.subTest(mode=mode):
                self.assertIn(
                    "告警｜按场景设定计时 9 秒，触发慢调用告警。超过 3 秒提醒门槛。调用编号 sj-6-r04。",
                    output,
                )
        replay_call, = (row for row in replay["steps"] if row["kind"] == "model")
        self.assertEqual(replay_call["model_kind"], "replay")
        self.assertNotIn("model_name", replay_call)
        for scenario in (http, replay):
            for row in scenario["steps"]:
                if row["kind"] == "model":
                    del row["model_kind"]
                    row.pop("model_name", None)
        self.assertEqual(http, replay)

    def test_record_then_replay_keeps_each_turn_that_shares_a_check_case(self):
        directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        recording = directory / "recording.jsonl"
        replies = [f"{REFUND_REPLY} 已记录第 {turn} 次请求。" for turn in range(1, 4)]
        transport = Mock(side_effect=[response(reply + "\n[无需转人工]") for reply in replies])
        with self.http_transport(transport):
            code, _, stderr, http = self.command("run", 9, "--model", "http", "--record", recording)
        self.assertEqual(code, 0, stderr)
        self.assertEqual(transport.call_count, 3)
        rows = [json.loads(line) for line in recording.read_text(encoding="utf-8").splitlines()]
        self.assertEqual([row["case_id"] for row in rows], ["s09", "s09@2", "s09@3"])
        self.assertEqual([row["answer"] for row in rows], replies)

        code, _, stderr, replay = self.command("run", 9, "--model", "replay", "--recording", recording)
        self.assertEqual(code, 0, stderr)
        self.assertEqual([row["reply"] for row in replay["steps"] if row["step"] == "check"], replies)
        self.assertEqual(replay["final"], http["final"])
        self.assertEqual((replay["final"]["approved_refund_count"], replay["final"]["refund_count"]), (3, 2))

    def test_failed_transport_keeps_previous_recording_and_hides_key(self):
        directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        recording = directory / "recording.jsonl"
        recording.write_text("original\n", encoding="utf-8")
        transport = Mock(side_effect=[
            response(ADDRESS_REPLY + "\n[无需转人工]"),
            OSError("connection failed with " + SETTINGS["OPENAI_API_KEY"]),
        ])
        with self.http_transport(transport):
            code, stdout, stderr, trace = self.command("run", 1, "--model", "http", "--record", recording)

        self.assertEqual(code, 1)
        self.assertEqual(transport.call_count, 2)
        self.assertIn("用例 s01-change 的模型请求失败", stderr)
        self.assertEqual(stdout, "")
        self.assertIsNone(trace)
        self.assertEqual(recording.read_text(encoding="utf-8"), "original\n")

    def test_rejects_sensitive_model_reply_before_recording(self):
        directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        recording = directory / "recording.jsonl"
        for field in ("OPENAI_API_KEY", "OPENAI_BASE_URL"):
            with self.subTest(field=field):
                transport = Mock(return_value=response(ADDRESS_REPLY + SETTINGS[field] + "\n[无需转人工]"))
                with self.http_transport(transport):
                    code, stdout, stderr, trace = self.command("run", 6, "--model", "http", "--record", recording)
                self.assertEqual(code, 1)
                self.assertIn("已拒绝", stderr)
                self.assertEqual(stdout, "")
                self.assertIsNone(trace)
                self.assertFalse(recording.exists())

    def test_http_rejects_interface_address_in_invalid_citation_before_logging(self):
        directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        recording = directory / "recording.jsonl"
        recording.write_text("original\n", encoding="utf-8")
        text = f"{ADDRESS_REPLY} [{SETTINGS['OPENAI_BASE_URL']}#1]\n[无需转人工]"
        transport = Mock(return_value=response(text))
        with self.http_transport(transport), self.assertNoLogs(models.__name__, level="WARNING"):
            code, stdout, stderr, trace = self.command("run", 6, "--model", "http", "--record", recording)

        transport.assert_called_once()
        self.assertEqual(code, 1)
        self.assertIn("已拒绝", stderr)
        self.assertEqual(stdout, "")
        self.assertIsNone(trace)
        self.assertEqual(recording.read_text(encoding="utf-8"), "original\n")

    def test_replay_rejects_sensitive_reply_before_output(self):
        directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        recording = directory / "recording.jsonl"
        for field in ("OPENAI_API_KEY", "OPENAI_BASE_URL"):
            with self.subTest(field=field):
                row = {
                    "case_id": "s06", "answer": f"{ADDRESS_REPLY} {SETTINGS[field]}",
                    "citations": ["delivery#2"], "handoff": False,
                }
                contents = json.dumps(row, ensure_ascii=False) + "\n"
                recording.write_text(contents, encoding="utf-8")
                with patch.dict(os.environ, {field: SETTINGS[field]}, clear=True):
                    code, stdout, stderr, trace = self.command("run", 6, "--model", "replay", "--recording", recording)
                self.assertEqual(code, 1)
                self.assertIn("已拒绝", stderr)
                self.assertEqual(stdout, "")
                self.assertIsNone(trace)
                self.assertEqual(recording.read_text(encoding="utf-8"), contents)

    def test_replay_error_hides_sensitive_duplicate_case_id(self):
        directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        recording = directory / "recording.jsonl"
        row = {
            "case_id": SETTINGS["OPENAI_API_KEY"], "answer": ADDRESS_REPLY,
            "citations": ["delivery#2"], "handoff": False,
        }
        recording.write_text((json.dumps(row, ensure_ascii=False) + "\n") * 2, encoding="utf-8")

        code, stdout, stderr, trace = self.command("run", 6, "--model", "replay", "--recording", recording)

        self.assertEqual(code, 1)
        self.assertIn("已拒绝", stderr)
        self.assertEqual(stdout, "")
        self.assertIsNone(trace)

    def test_missing_http_settings_exit_two_with_upstream_error(self):
        with patch.dict(os.environ, {}, clear=True):
            code, stdout, stderr, _ = self.command("run", 6, "--model", "http")

        self.assertEqual(code, 2)
        self.assertEqual(stdout, "")
        self.assertEqual(stderr.strip(),
                         "数据处理失败。使用 http 需要设置环境变量：OPENAI_BASE_URL, OPENAI_MODEL, OPENAI_API_KEY")

    def test_export_rejects_even_the_fake_model_option(self):
        directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        target = directory / "export.json"
        code, _, stderr, _ = self.command("export", "--out", target, "--model", "fake")
        self.assertEqual(code, 2)
        self.assertIn("--model", stderr)
        self.assertFalse(target.exists())

    def test_record_options_require_matching_model(self):
        for options, error in (
            (("--model", "replay"), "使用 replay 需要指定 --recording FILE"),
            (("--recording", "x"), "--recording 仅用于 replay"),
            (("--record", "x"), "--record 仅用于 http"),
        ):
            with self.subTest(options=options):
                code, _, stderr, _ = self.command("run", 6, *options)
                self.assertEqual(code, 2)
                self.assertIn(error, stderr)

    def test_policy_accepts_a_model_with_just_answer(self):
        draft = {"case_id": "s06", "answer": ADDRESS_REPLY, "citations": ["delivery#2"], "handoff": False}
        model = Mock(spec=["answer"])
        model.answer.return_value = draft
        passages = {"delivery#2": "出库前可以申请改址。"}

        answer = Policy(model).draft("s06", "如何改址？", passages, "short")

        model.answer.assert_called_once_with({"id": "s06", "question": "如何改址？"}, passages)
        self.assertEqual(answer, draft)
        self.assertIsNot(answer, draft)

class RecordedLocalModelScenarioTests(unittest.TestCase):
    def test_recorded_local_model_runs_replay_to_the_documented_outcomes(self):
        import contextlib, io
        from supportjourney.__main__ import main as journey_main
        root = Path(__file__).resolve().parents[1]
        expected = {1: "停在质检（已拦截）", 4: "停在质检（已拦截）", 8: "停在办理（已完成）", 9: "停在办理（已拒绝）"}
        for number, stop in expected.items():
            recording = root / "data/recordings/qwen-local" / f"s0{number}.jsonl"
            out = io.StringIO()
            with self.subTest(scenario=number), contextlib.redirect_stdout(out), \
                    unittest.mock.patch("sys.argv", ["supportjourney", "run", str(number), "--model", "replay", "--recording", str(recording)]):
                try:
                    journey_main()
                except SystemExit as exit:
                    self.assertIn(exit.code, (0, None))
                self.assertIn(stop, out.getvalue())

class RecordedLocalJudgeScenarioTests(unittest.TestCase):
    def test_recorded_judge_runs_replay_to_the_documented_outcomes(self):
        import contextlib, io
        from supportjourney.__main__ import main as journey_main
        root = Path(__file__).resolve().parents[1]
        expected = {1: "停在质检（已拦截）", 4: "停在质检（已拦截）", 5: "停在办理（已拒绝）", 6: "停在质检（已通过）",
                    8: "停在办理（已完成）", 9: "停在质检（已拦截）"}
        for number, stop in expected.items():
            argv = ["supportjourney", "run", str(number), "--model", "replay",
                    "--recording", str(root / "data/recordings/qwen-local" / f"s0{number}.jsonl"),
                    "--judge", "replay", "--judge-recording", str(root / "data/recordings/qwen-local-judge" / f"s0{number}.jsonl")]
            out = io.StringIO()
            with self.subTest(scenario=number), contextlib.redirect_stdout(out), unittest.mock.patch("sys.argv", argv):
                try:
                    journey_main()
                except SystemExit as exit:
                    self.assertIn(exit.code, (0, None))
                self.assertIn(stop, out.getvalue())
