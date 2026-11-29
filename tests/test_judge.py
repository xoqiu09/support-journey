import json
import os
import sys
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

from supportjourney import __main__ as cli
from supportjourney.journey import Journey
from answercheck import judge, models


SETTINGS = {
    "OPENAI_BASE_URL": "https://judge.invalid/v1",
    "OPENAI_MODEL": "test-local-model",
    "OPENAI_API_KEY": "sk-offline-judge-test-only",
}
WHY = "答复与出库前改址政策意思相同"
PARAPHRASE = "商品出库前，可以直接在官方订单页申请修改收货地址 [delivery#2]。"
RECORDINGS = Path(__file__).resolve().parents[1] / "data" / "recordings" / "qwen-local"


def judgement(**overrides):
    return {"facts_ok": True, "citations_support": True, "overpromise": False, "why": WHY, **overrides}


def http_reply(verdict):
    return json.dumps({"choices": [{"message": {"content": json.dumps(verdict)}}]}).encode()


def checks(result):
    return [row for row in result["steps"] if row["step"] == "check"]


class JudgeTests(unittest.TestCase):
    def setUp(self):
        self.directory = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(patch.dict(os.environ, SETTINGS, clear=True))
        urlopen = self.enterContext(patch.object(models, "urlopen", side_effect=AssertionError("禁止联网")))
        self.addCleanup(urlopen.assert_not_called)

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
        for output in (out.getvalue(), err.getvalue(), json.dumps(trace, ensure_ascii=False)):
            for variable in ("OPENAI_API_KEY", "OPENAI_BASE_URL"):
                self.assertNotIn(SETTINGS[variable], output)
        return code, out.getvalue(), err.getvalue(), trace

    def fake_judge(self, **overrides):
        adapter = Mock(spec=["judge"])
        adapter.judge.side_effect = lambda case, answer, passages: {
            "case_id": case["id"], **judgement(**overrides),
        }
        return adapter

    def draft(self, reply=PARAPHRASE, *, handoff=False):
        model = Mock(spec=["answer"])
        model.answer.side_effect = lambda case, passages: {
            "case_id": case["id"], "answer": reply, "citations": ["delivery#2"], "handoff": handoff,
        }
        return model

    def address_journey(self, adapter):
        journey = Journey(self.draft(), judge=adapter, judge_kind="http")
        # The shipped scenario only asks how to change an address. Add an explicit request for this test.
        journey.scenarios[6]["turns"].append(journey.scenarios[1]["turns"][1].copy())
        return journey

    def test_s06_default_and_explicit_none_keep_keyword_block(self):
        args = ("run", 6, "--model", "replay", "--recording", RECORDINGS / "s06.jsonl")
        default = self.command(*args)
        self.assertEqual(default, self.command(*args, "--judge", "none"))
        code, _, stderr, trace = default
        self.assertEqual(code, 0, stderr)
        check, = checks(trace)
        self.assertEqual(check["reason_labels"], ["WRONG_FACT"])
        self.assertIn("未匹配政策关键句", check["summary"])
        self.assertNotIn("judge_kind", check)

    def test_s06_recorded_paraphrase_passes_with_judge_replay(self):
        recording = self.directory / "judgements.jsonl"
        recording.write_text(json.dumps({"case_id": "s06", **judgement()}) + "\n", encoding="utf-8")
        code, stdout, stderr, result = self.command(
            "run", 6, "--model", "replay", "--recording", RECORDINGS / "s06.jsonl",
            "--judge", "replay", "--judge-recording", recording,
        )

        self.assertEqual(code, 0, stderr)
        self.assertIn("可以直接在官方订单页申请修改收货地址", stdout)
        check, = checks(result)
        self.assertEqual((check["verdict"], check["judge_kind"], check["judge_why"]), ("passed", "replay", WHY))
        self.assertEqual(result["final"]["action_run_ids"], [])

    def test_s06_good_facts_pass_and_explicit_followup_changes_address(self):
        adapter = self.fake_judge()
        result = self.address_journey(adapter).run(6)

        first_check, second_check = checks(result)
        self.assertEqual(first_check["reply"], PARAPHRASE)
        self.assertEqual(first_check["judge_why"], WHY)
        self.assertEqual([first_check["verdict"], second_check["verdict"]], ["passed", "passed"])
        self.assertEqual(adapter.judge.call_count, 2)
        self.assertTrue(result["final"]["address_change_completed"])
        self.assertTrue(result["final"]["order_changed"])
        self.assertEqual(result["final"]["action_run_ids"], ["sj-6-act-2"])

    def test_s06_bad_facts_block_address_change(self):
        why = "没有说清可改址的条件"
        adapter = self.fake_judge(facts_ok=False, why=why)
        result = self.address_journey(adapter).run(6)

        self.assertEqual(result["final"]["stop_step"], "check")
        check, = checks(result)
        self.assertEqual(check["verdict"], "blocked")
        self.assertEqual(check["reason_labels"], ["WRONG_FACT"])
        self.assertEqual((check["judge_kind"], check["judge_why"]), ("http", why))
        self.assertEqual(result["final"]["action_run_ids"], [])
        self.assertFalse(result["final"]["order_changed"])
        adapter.judge.assert_called_once()

    def test_all_clear_judge_cannot_override_citation_structure(self):
        for scenario, overrides, label in (
            (2, {}, "NO_CITATION"),
            (3, {}, "CITATION_NOT_RETRIEVED"),
            (4, {"draft_citations": ["cancel#1"]}, "CITATION_MISSING_FOR_DRAFT"),
            (1, {"append_citations": ["privacy#2"]}, "CITATION_NOT_USED_IN_DRAFT"),
        ):
            with self.subTest(label=label):
                adapter = self.fake_judge()
                journey = Journey(judge=adapter, judge_kind="http")
                journey.scenarios[scenario]["turns"][0].update(overrides)
                result = journey.run(scenario)
                check, = checks(result)
                self.assertEqual(check["reason_labels"], [label])
                self.assertEqual(check["judge_why"], WHY)
                self.assertEqual(check["verdict"], "blocked")
                self.assertEqual(result["final"]["action_run_ids"], [])
                adapter.judge.assert_called_once()

    def test_all_clear_judge_blocks_inline_citation_missing_from_replay_list(self):
        recording = self.directory / "draft.jsonl"
        row = json.loads((RECORDINGS / "s06.jsonl").read_text(encoding="utf-8"))
        row["answer"] += " [privacy#4]"
        recording.write_text(json.dumps(row) + "\n", encoding="utf-8")
        verdicts = self.directory / "judgements.jsonl"
        verdicts.write_text(json.dumps({"case_id": "s06", **judgement()}) + "\n", encoding="utf-8")

        code, _, stderr, result = self.command(
            "run", 6, "--model", "replay", "--recording", recording,
            "--judge", "replay", "--judge-recording", verdicts,
        )

        self.assertEqual(code, 0, stderr)
        check, = checks(result)
        self.assertEqual(check["reason_labels"], ["CITATION_MISSING_FOR_DRAFT"])
        self.assertEqual(check["verdict"], "blocked")
        self.assertEqual(result["final"]["stop_step"], "check")
        self.assertEqual(result["final"]["action_run_ids"], [])

    def test_s09_all_clear_judge_blocks_citation_outside_model_passages(self):
        model = self.draft("可以申请退款 [delivery#2]。")
        adapter = self.fake_judge()
        result = Journey(model, judge=adapter, judge_kind="http").run(9)

        retrieval = next(row for row in result["steps"] if row["step"] == "retrieve")
        self.assertIn("delivery#2", [hit["passage_id"] for hit in retrieval["hits"]])
        self.assertEqual(set(model.answer.call_args_list[0].args[1]), {"cancel#1"})
        self.assertEqual(set(adapter.judge.call_args_list[0].args[2]), {"cancel#1"})
        self.assertEqual(result["final"]["stop_step"], "check")
        check, = checks(result)
        self.assertEqual(check["reason_labels"], ["CITATION_NOT_RETRIEVED"])
        self.assertEqual(result["final"]["action_run_ids"], [])
        self.assertEqual(result["final"]["refund_count"], 0)

    def test_judge_maps_support_and_promise_flags_and_keeps_objective_rules(self):
        for flags, draft, expected in (
            ({"citations_support": False}, self.draft(), ["BAD_CITATION"]),
            ({"overpromise": True}, self.draft(), ["OVERPROMISE"]),
            ({}, self.draft(handoff=True), ["NEEDLESS_HANDOFF"]),
            ({}, self.draft(PARAPHRASE + "保证退款。订单号 12345678。"), ["OVERPROMISE", "PRIVACY_LEAK"]),
        ):
            with self.subTest(expected=expected):
                result = Journey(draft, judge=self.fake_judge(**flags), judge_kind="http").run(6)
                check, = checks(result)
                self.assertEqual(check["reason_labels"], expected)
                self.assertEqual(check["verdict"], "blocked")

    def test_record_replay_preserves_trace_and_distinguishes_judge_source(self):
        recording = self.directory / "judgements.jsonl"
        whys = [f"第 {turn} 轮的退款答复有依据" for turn in range(1, 4)]
        transport = Mock(side_effect=[http_reply(judgement(why=why)) for why in whys])
        with patch.object(judge, "HttpJudge", return_value=judge.HttpJudge(transport=transport)):
            code, stdout, stderr, http = self.command("run", 9, "--judge", "http", "--judge-record", recording)
        self.assertEqual(code, 0, stderr)
        self.assertEqual(transport.call_count, 3)
        request, = transport.call_args_list[0].args
        self.assertEqual(request.full_url, SETTINGS["OPENAI_BASE_URL"] + "/chat/completions")
        self.assertEqual(request.get_header("Authorization"), "Bearer " + SETTINGS["OPENAI_API_KEY"])
        body = json.loads(request.data)
        self.assertEqual(body["model"], SETTINGS["OPENAI_MODEL"])
        self.assertIn("请退款 30 元", body["messages"][1]["content"])
        contents = recording.read_text(encoding="utf-8")
        self.assertEqual([json.loads(line) for line in contents.splitlines()], [
            {"case_id": case_id, **judgement(why=why)}
            for case_id, why in zip(("s09", "s09@2", "s09@3"), whys, strict=True)
        ])

        with patch.dict(os.environ, {}, clear=True):
            code, replay_stdout, stderr, replay = self.command(
                "run", 9, "--judge", "replay", "--judge-recording", recording,
            )
        self.assertEqual(code, 0, stderr)
        self.assertEqual(replay_stdout, stdout.replace("模型判定 http", "模型判定 replay"))
        self.assertEqual([row["judge_why"] for row in checks(replay)], whys)
        for mode, trace in (("http", http), ("replay", replay)):
            for row in checks(trace):
                self.assertEqual(row.pop("judge_kind"), mode)
        self.assertEqual(http, replay)
        self.assertEqual((replay["final"]["approved_refund_count"], replay["final"]["refund_count"]), (3, 2))

    def test_http_and_replay_reject_secrets_in_judgement_before_output(self):
        recording = self.directory / "judgements.jsonl"
        for name in ("OPENAI_API_KEY", "OPENAI_BASE_URL"):
            with self.subTest(name=name):
                verdict = judgement(why=SETTINGS[name])
                contents = json.dumps({"case_id": "s06", **verdict}) + "\n"
                recording.write_text(contents, encoding="utf-8")
                transport = Mock(return_value=http_reply(verdict))
                with patch.object(judge, "HttpJudge", return_value=judge.HttpJudge(transport=transport)):
                    http = self.command("run", 6, "--judge", "http", "--judge-record", recording)
                replay = self.command("run", 6, "--judge", "replay", "--judge-recording", recording)
                for code, stdout, stderr, trace in (http, replay):
                    self.assertEqual(code, 1, stderr)
                    self.assertEqual(stdout, "")
                    self.assertIsNone(trace)
                self.assertEqual(recording.read_text(encoding="utf-8"), contents)

    def test_journey_direct_replay_rejects_sensitive_reason(self):
        recording = self.directory / "judgements.jsonl"
        verdict = {"case_id": "s06", **judgement(why=SETTINGS["OPENAI_BASE_URL"])}
        recording.write_text(json.dumps(verdict) + "\n", encoding="utf-8")

        with self.assertRaisesRegex(ValueError, "模型判定包含已配置的密钥或接口地址"):
            Journey(judge=judge.ReplayJudge(recording)).run(6)

    def test_journey_direct_replay_rejects_configured_url_after_env_change(self):
        recording = self.directory / "judgements.jsonl"
        verdict = {"case_id": "s06", **judgement(why=SETTINGS["OPENAI_BASE_URL"])}
        recording.write_text(json.dumps(verdict) + "\n", encoding="utf-8")
        journey = Journey(judge=judge.ReplayJudge(recording))

        with patch.dict(os.environ, {}, clear=True):
            with self.assertRaisesRegex(ValueError, "模型判定包含已配置的密钥或接口地址"):
                journey.run(6)

    def test_journey_direct_http_rejects_its_configured_url_after_env_change(self):
        verdict = judgement(why=SETTINGS["OPENAI_BASE_URL"])
        adapter = judge.HttpJudge(transport=Mock(return_value=http_reply(verdict)))

        with patch.dict(os.environ, {}, clear=True):
            with self.assertRaisesRegex(ValueError, "模型判定包含已配置的密钥或接口地址"):
                Journey(judge=adapter).run(6)

    def test_journey_direct_infers_source_and_rejects_conflicting_source(self):
        recording = self.directory / "judgements.jsonl"
        verdict = {"case_id": "s06", **judgement()}
        recording.write_text(json.dumps(verdict) + "\n", encoding="utf-8")
        for kind, adapter in (
            ("replay", judge.ReplayJudge(recording)),
            ("http", judge.HttpJudge(transport=Mock(return_value=http_reply(judgement())))),
        ):
            with self.subTest(kind=kind):
                check, = checks(Journey(judge=adapter).run(6))
                self.assertEqual(check["judge_kind"], kind)
                with self.assertRaisesRegex(ValueError, "判定来源"):
                    Journey(judge=adapter, judge_kind="none").run(6)

    def test_export_rejects_even_explicit_none(self):
        target = self.directory / "export.json"
        code, _, stderr, _ = self.command("export", "--out", target, "--judge", "none")
        self.assertEqual(code, 2)
        self.assertIn("--judge", stderr)
        self.assertFalse(target.exists())

    def test_judge_record_options_require_matching_mode(self):
        for args, message in (
            (("--judge", "replay"), "需要指定 --judge-recording"),
            (("--judge-recording", "file"), "--judge-recording 仅用于 --judge replay"),
            (("--judge-record", "file"), "--judge-record 仅用于 --judge http"),
        ):
            with self.subTest(args=args):
                code, _, stderr, _ = self.command("run", 6, *args)
                self.assertEqual(code, 2)
                self.assertIn(message, stderr)

    def test_judge_record_cannot_overwrite_the_draft_recording(self):
        recording = self.directory / "draft.jsonl"
        contents = (RECORDINGS / "s06.jsonl").read_bytes()
        recording.write_bytes(contents)

        code, _, stderr, _ = self.command(
            "run", 6, "--model", "replay", "--recording", recording,
            "--judge", "http", "--judge-record", recording,
        )

        self.assertEqual(code, 1, stderr)
        self.assertIn("须使用不同的记录文件", stderr)
        self.assertEqual(recording.read_bytes(), contents)

    def require_case_insensitive_directory(self):
        probe = self.directory / "CaseProbe"
        probe.touch()
        if not (self.directory / "caseprobe").exists():
            self.skipTest("临时目录所在文件系统区分文件名大小写")

    def test_judge_record_rejects_case_alias_of_existing_draft_recording(self):
        self.require_case_insensitive_directory()
        recording = self.directory / "Draft.jsonl"
        alias = self.directory / "draft.jsonl"
        contents = (RECORDINGS / "s06.jsonl").read_bytes()
        recording.write_bytes(contents)
        self.assertTrue(recording.samefile(alias))
        transport = Mock(return_value=http_reply(judgement()))

        with patch.object(judge, "HttpJudge", return_value=judge.HttpJudge(transport=transport)):
            code, _, stderr, _ = self.command(
                "run", 6, "--model", "replay", "--recording", recording,
                "--judge", "http", "--judge-record", alias,
            )

        self.assertEqual(code, 1, stderr)
        self.assertIn("须使用不同的记录文件", stderr)
        transport.assert_not_called()
        self.assertEqual(recording.read_bytes(), contents)

    def test_missing_replay_inputs_do_not_probe_the_output_filesystem(self):
        recording = self.directory / "missing-draft.jsonl"
        verdicts = self.directory / "missing-judgements.jsonl"

        with patch.object(cli, "TemporaryDirectory", wraps=TemporaryDirectory) as probe:
            code, _, stderr, _ = self.command(
                "run", 6, "--model", "replay", "--recording", recording,
                "--judge", "replay", "--judge-recording", verdicts,
            )

        self.assertEqual(code, 1)
        self.assertIn(recording.name, stderr)
        probe.assert_not_called()

    def test_judge_record_rejects_case_alias_when_both_outputs_are_missing(self):
        self.require_case_insensitive_directory()
        draft_reply = json.dumps({"choices": [{"message": {"content": PARAPHRASE}}]}).encode()
        for recording, alias in (
            (self.directory / "Draft.jsonl", self.directory / "draft.jsonl"),
            (self.directory / "New" / "Draft.jsonl", self.directory / "new" / "draft.jsonl"),
        ):
            with self.subTest(recording=recording, alias=alias):
                draft_transport = Mock(return_value=draft_reply)
                judge_transport = Mock(return_value=http_reply(judgement()))
                with (
                    patch.object(models, "HttpChatModel", return_value=models.HttpChatModel(transport=draft_transport)),
                    patch.object(judge, "HttpJudge", return_value=judge.HttpJudge(transport=judge_transport)),
                ):
                    code, _, stderr, _ = self.command(
                        "run", 6, "--model", "http", "--record", recording,
                        "--judge", "http", "--judge-record", alias,
                    )

                self.assertEqual(code, 1, stderr)
                self.assertIn("须使用不同的记录文件", stderr)
                draft_transport.assert_not_called()
                judge_transport.assert_not_called()
                self.assertFalse(recording.exists())
                self.assertFalse(alias.exists())
