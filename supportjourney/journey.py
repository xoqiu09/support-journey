"""Run the M1 scripted pipeline with fresh state for each scenario."""

import json
import sqlite3
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory

from .actions import ADDRESS, LOOKUP, REFUND, Runner, act, seed_order, snapshot
from .deps import DEPS, ROOT, dependency_imports, locked_commits
from .journal import Journal, jsonl
from .policy import Policy
from .sensitive import configured_sensitive_values, contains_sensitive_value
from .watch import AlertMonitor

with dependency_imports():
    from answercheck.checks import INLINE_CITATION
    from answercheck.judge import HttpJudge, ReplayJudge
    from supportmemory.bot import chat
    from supportmemory.history import append_turn, encode_window
    from supportmemory.prefs import extract_preferences
    from supportmemory.store import forget, initialize, read_history, read_preferences


CHECK_MESSAGES = {
    "NO_CITATION": "草稿未引用政策（NO_CITATION）",
    "CITATION_MISSING_FOR_DRAFT": "草稿引用未覆盖正文使用的政策段落（CITATION_MISSING_FOR_DRAFT）",
    "CITATION_NOT_RETRIEVED": "引用不在本轮检索结果中（CITATION_NOT_RETRIEVED）",
}


class Journey:
    def __init__(self, model=None, *, model_kind="fake", model_name=None,
                 judge=None, judge_kind=None, record_judgements=False):
        self._locked_commits = locked_commits()
        data = ROOT / "data"
        playable = json.loads((data / "scenarios.json").read_text(encoding="utf-8"))
        self.scenarios = {scenario["id"]: scenario for scenario in playable["scenarios"]}
        self.timing = playable["timing_ms"]
        self.order = json.loads((data / "order.json").read_text(encoding="utf-8"))
        if not isinstance(self.order.get("shipped"), bool):
            raise ValueError("无法确认出库状态")
        self.policy = Policy(model)
        self.model_kind = model_kind
        self.model_name = model_name
        self.judge = judge
        self.judgements = [] if record_judgements else None
        self._judge_sensitive_values = configured_sensitive_values() if judge is not None else ()
        if isinstance(judge, HttpJudge):
            inferred_kind = "http"
            # The pinned adapter retains its original endpoint if the environment changes.
            base_url = judge._url.removesuffix("/chat/completions")
            if base_url:
                self._judge_sensitive_values += (base_url,)
        elif isinstance(judge, ReplayJudge):
            inferred_kind = "replay"
        elif judge is None:
            inferred_kind = "none"
        else:
            inferred_kind = judge_kind if judge_kind in ("http", "replay") else "custom"
        if judge_kind is not None and judge_kind != inferred_kind:
            raise ValueError("模型判定来源与使用的判定器不一致")
        self.judge_kind = inferred_kind

    def run(self, scenario_id, *, work_dir=None):
        if scenario_id not in self.scenarios:
            raise ValueError(f"没有场景 {scenario_id}，请选择 1–{len(self.scenarios)}。")
        scenario = self.scenarios[scenario_id]
        if "fault" in scenario and scenario["fault"] not in ("unknown", "failure", "timeout_after_success"):
            raise ValueError(f"场景 {scenario_id} 的故障名称无效：{scenario['fault']!r}")
        approvers = scenario.get("approvers", [])
        if not isinstance(approvers, list) or any(
            not isinstance(approver, str) or not approver.strip() for approver in approvers
        ):
            raise ValueError(f"场景 {scenario_id} 的审批人名单格式有误")
        if work_dir is None:
            with TemporaryDirectory(prefix="support-journey-") as directory:
                return self._run(scenario, Path(directory))
        return self._run(scenario, Path(work_dir))

    def export(self):
        return {
            "policy_version": self.policy.version,
            "deps": self._locked_commits.copy(),
            "scenarios": [self.run(scenario_id) for scenario_id in self.scenarios],
        }

    def _run(self, scenario, directory):
        journal = Journal(scenario["id"], {**self.timing, **scenario.get("timing_ms", {})})
        order = self.order
        account = order["account"]
        order_dir = directory.resolve() / "actions"
        if order_dir.is_relative_to(DEPS.resolve()):
            raise ValueError("动作状态目录须在 .deps 之外")
        order_dir.mkdir()  # Never reuse a previous scenario's database.
        cap = scenario.get("refund_cap_cents", 50_000)
        messages = []
        with (
            Runner(order_dir, clock=journal.clock, refund_cap_cents=cap) as runner,
            closing(sqlite3.connect(":memory:")) as memory,
        ):
            seed_order(runner, order)
            last = None
            for number, turn in enumerate(scenario["turns"], 1):
                message = turn["text"]
                preference_request = message.strip().rstrip("。！!")
                forgetting = preference_request == "忘掉我的偏好"
                updates = extract_preferences(message)
                address_request = ADDRESS.fullmatch(message)
                case_question = self.policy.cases.get(turn.get("case"), {}).get("question", "")
                if forgetting:
                    summary = "请求清除偏好"
                elif preference_request == "不要忘掉我的偏好":
                    summary = "保留偏好"
                elif address_request:
                    summary = f"明确要求为 {address_request['order']} 改址"
                elif turn.get("action") == "change_address":
                    summary = "涉及修改收货地址"
                elif turn.get("action") == "refund":
                    refund_request = REFUND.fullmatch(message)
                    if refund_request:
                        summary = (f"确认取消未出库订单 {refund_request['order']}，"
                                   f"申请退款 {refund_request['amount']} 元")
                    else:
                        summary = "涉及取消订单和退款"
                elif turn.get("action") == "lookup_order":
                    lookup_request = LOOKUP.fullmatch(message)
                    if lookup_request:
                        summary = f"请客服查 {lookup_request['order']} 的订单详情"
                    else:
                        summary = "涉及查询订单详情"
                elif any(phrase in message or phrase in case_question
                         for phrase in ("改收货地址", "改地址", "改址")):
                    summary = "询问修改收货地址"
                    if "还没出库" in message or "出库前" in message:
                        summary = "询问出库前如何改址"
                    if updates.get("brevity") == "short":
                        summary += "，希望答复简短"
                elif scenario["id"] == 7:
                    if "order_filter" in updates and updates["order_filter"] is None:
                        summary = "取消订单筛选"
                    elif {"order_filter", "brevity"} <= updates.keys():
                        summary = "设置订单筛选和答复长度偏好"
                    elif updates:
                        summary = "更新偏好"
                    else:
                        summary = "未识别到偏好变更"
                else:
                    summary = turn["summary"]
                messages.append(summary)

                initialize(memory)
                history = read_history(memory, account, journal.session_id)
                memory_record_index = len(journal.records)
                last, reply = self._handle_turn(
                    turn, number, scenario, journal, memory, runner, last, forgetting=forgetting,
                )
                # Reapply the history limit to the pre-turn window with the actual reply.
                append_turn(history, message, reply, updates)
                with memory:
                    memory.execute(
                        "UPDATE activity.history SET window = ? WHERE account = ? AND session = ?",
                        (encode_window(history), account, journal.session_id),
                    )
                journal.records[memory_record_index]["history_turn_count"] = len(history["turns"])
                if last["outcome"] in ("blocked", "failed", "refused", "pending_approval"):
                    break
            final = {
                "stop_step": last["step"], "outcome": last["outcome"], "reply": reply,
                "address_change_completed": any(
                    row.get("address_change_completed") for row in journal.records
                ),
                **snapshot(runner, order),
            }

        models = [row for row in journal.records if row["kind"] == "model"]
        alerts = []
        if models:
            model_log = directory / "calls.jsonl"
            model_log.write_text(jsonl(models), encoding="utf-8")
            alerts = AlertMonitor(directory / "alerts.json").process(model_log)
            slow = [alert for alert in alerts if alert["type"] == "slow_call"]
            if slow and final["outcome"] in ("passed", "done"):
                summary = "答复成功，耗时超标"
            elif slow:
                summary = "模型调用成功，耗时超标"
            else:
                summary = "已检查模型调用，没有触发告警" if not alerts else f"监控发现 {len(alerts)} 条告警"
            journal.record("watch", "done", summary, parent=last, alert_count=len(alerts))

        return {
            "id": scenario["id"], "title": scenario["title"],
            "messages": messages,
            "steps": journal.records, "alerts": alerts, "final": final,
        }

    def _handle_turn(self, turn, number, scenario, journal, memory, runner, last, *, forgetting):
        order = self.order
        account = order["account"]
        session = journal.session_id
        message = turn["text"]
        timestamp = journal.clock().isoformat()
        memory_orders = {account: [{
            "id": order["order_id"], "status": "shipped" if order["shipped"] else "unshipped",
            "product": order["product"],
        }]}
        chat(memory, memory_orders, account, message, timestamp, session)
        if forgetting:
            forget(memory, account, None, timestamp)
        preferences = read_preferences(memory, account, session, timestamp)
        if forgetting:
            reply = "已清除偏好，历史仍保留"
        else:
            reply = "已读取订单和偏好" if preferences else "已读取订单"
        last = journal.record(
            "memory", "done", reply, parent=last, turn=number, account=account,
            preference_keys=sorted(preferences), order_id=order["order_id"],
            history_turn_count=None,
        )
        if forgetting or "case" not in turn:
            return last, reply

        passages, hits = self.policy.retrieve(message)
        model_passages = passages
        if turn["case"] == "s09":
            facts = self.policy.cases[turn["case"]]["expect"]["facts"]
            required_passages = {fact["passage"] for fact in facts}
            model_passages = {key: value for key, value in passages.items() if key in required_passages}
            if model_passages.keys() != required_passages:
                model_passages = {}
        last = journal.record(
            "retrieve", "passed" if model_passages else "blocked",
            f"找到 {len(hits)} 个政策段落" if model_passages else "已拦截，缺少依据",
            parent=last, turn=number, policy_version=self.policy.version, hits=hits,
        )
        if not model_passages:
            return last, "缺少依据，需人工核实"

        case = self.policy.cases[turn["case"]]
        brevity = preferences.get("brevity", {}).get("value")
        latency = journal.timing["model"]
        fake = self.model_kind == "fake"
        last = journal.record(
            "draft", "done", "已生成模拟草稿" if fake else "已生成草稿",
            parent=last, turn=number, brevity=brevity,
        )
        case_id = case["id"]
        turn_case_id = case_id
        if any(previous.get("case") == case_id for previous in scenario["turns"][:number - 1]):
            # Recordings take one row per ID, even when several turns share a check case.
            turn_case_id = f"{case_id}@{number}"
        draft = self.policy.draft(case_id if fake else turn_case_id, message, model_passages, brevity)
        draft_passages = tuple(draft["citations"])
        inline_citations = INLINE_CITATION.findall(draft["answer"]) if self.judge is not None else ()
        if "draft_citations" in turn:
            draft["citations"] = turn["draft_citations"]
        draft["citations"] = draft["citations"] + turn.get("append_citations", [])
        call_summary = (f"模拟模型调用成功，耗时 {latency} 毫秒" if fake
                        else f"草稿已取得，场景计时 {latency} 毫秒")
        model_call = journal.record(
            "draft", "done", call_summary, parent=last, turn=number, kind="model",
            duration=latency, user=account, model="careful" if fake else "chat",
            model_kind=self.model_kind,
            latency_ms=latency, status="ok", simulated=True,  # Uses the scenario's clock.
            tokens_in=len(message) + sum(map(len, model_passages.values())),
            tokens_out=len(draft["answer"]),
            **({"model_name": self.model_name} if self.model_kind == "http" else {}),
        )

        judgement = None
        judge_fields = {}
        if self.judge is not None:
            judge_case = {**case, "id": turn_case_id, "question": message}
            sensitive_values = self._judge_sensitive_values + configured_sensitive_values()
            judgement = self.judge.judge(judge_case, draft, model_passages)
            if any(contains_sensitive_value(judgement.get(field, ""), sensitive_values)
                   for field in ("case_id", "why")):
                raise ValueError("模型判定包含已配置的密钥或接口地址，已拒绝")
            if self.judgements is not None:
                self.judgements.append(judgement)
            judge_fields = {"judge_kind": self.judge_kind, "judge_why": judgement["why"]}
        gate_passages = model_passages if self.judge is not None else passages
        labels = self.policy.check(case, draft, gate_passages, judgement=judgement)
        if "NO_CITATION" not in labels and (
            any(passage_id not in draft_passages for passage_id in inline_citations)
            or any(passage_id not in draft["citations"] for passage_id in draft_passages)
        ):
            labels.append("CITATION_MISSING_FOR_DRAFT")
        reasons = [CHECK_MESSAGES.get(label, label) for label in labels]
        if judgement is not None and "CITATION_NOT_RETRIEVED" in labels:
            reasons[labels.index("CITATION_NOT_RETRIEVED")] = "引用超出本轮可用的政策段落（CITATION_NOT_RETRIEVED）"
        if judgement is None and case_id == "s06" and "WRONG_FACT" in labels:
            policy_lines = "、".join(
                f"「{fact['evidence']}」（{fact['passage']}）" for fact in case["expect"]["facts"]
            )
            reasons[labels.index("WRONG_FACT")] = f"草稿未匹配政策关键句{policy_lines}"
        unused_citations = [
            passage_id for passage_id in draft["citations"]
            if passage_id in gate_passages and passage_id not in draft_passages
        ]
        if unused_citations:
            label = "CITATION_NOT_USED_IN_DRAFT"
            labels.append(label)
            reasons.append(f"{'、'.join(unused_citations)} 未用于答复（{label}）")
        allowed = not labels and not draft["handoff"]
        evidence = [fact["evidence"] for fact in case["expect"]["facts"]
                    if fact["passage"] in draft["citations"] and fact["passage"] in gate_passages]
        fields = {"reply": draft["answer"]} if allowed else {}
        refusal = "、".join(reasons) or "需要转人工"
        last = journal.record(
            "check", "passed" if allowed else "blocked",
            "质检通过，引用 " + "、".join(draft["citations"]) if allowed
            else f"质检拦截，{refusal}",
            parent=model_call, turn=number, case_id=case_id, citations=draft["citations"],
            verdict="passed" if allowed else "blocked", reason_labels=labels,
            handoff=draft["handoff"], evidence=evidence,
            order_changed=runner.backend.order(order["order_id"])["address"] != order["address"],
            **fields, **judge_fields,
        )
        if not allowed:
            return last, "草稿已拦截，需人工核实"
        if "action" not in turn:
            return last, draft["answer"]
        return act(turn, runner, scenario, order, journal, last, number)
