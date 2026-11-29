"""Run only explicit demo requests and project the runner's audit into the journey trace."""

import re

from .deps import dependency_imports

with dependency_imports():
    from supportactions import trace as action_trace
    from supportactions.approvals import APPROVED, EXPIRED, PENDING, REJECTED
    from supportactions.planner import Call, plan
    from supportactions.runner import Runner


ADDRESS = re.compile(r"把 (?P<order>[A-Z]-[0-9]{3}) 改到(?P<address>[^，。？?]+)，请修改收货地址。")
REFUND = re.compile(
    r"我确认取消未出库订单 (?P<order>[A-Z]-[0-9]{3})，请退款 ?(?P<amount>[0-9]+(?:\.[0-9]{1,2})?) ?元。"
)
LOOKUP = re.compile(r"请帮我查 (?P<order>[A-Z]-[0-9]{3}) 的订单详情[，。].*")
APPROVAL_EXPIRED_REPLY = "审批已过期，未执行退款"


def seed_order(runner, order):
    # The dependency seeds its own fixtures during construction. Replace them in this
    # private database before any plan can read or change an order.
    with runner.db:
        runner.db.execute("DELETE FROM orders")
        runner.db.execute(
            "INSERT INTO orders (order_id, account, paid_cents, shipped, address, note) "
            "VALUES (:order_id, :account, :paid_cents, :shipped, :address, :note)", order,
        )


def snapshot(runner, order):
    stored = runner.backend.order(order["order_id"])
    count, cents = runner.db.execute(
        "SELECT COUNT(*), COALESCE(SUM(amount_cents), 0) FROM refunds"
    ).fetchone()
    approval_count, approved_refund_count = runner.db.execute(
        "SELECT COUNT(*), COUNT(CASE WHEN status = ? THEN 1 END) FROM approvals", (APPROVED,),
    ).fetchone()
    return {
        "order_changed": stored["address"] != order["address"],
        "refund_count": count,
        "refunded_cents": cents,
        "approval_count": approval_count,
        "approved_refund_count": approved_refund_count,
        "action_run_ids": [row[0] for row in runner.db.execute("SELECT run_id FROM runs ORDER BY run_id")],
    }


def action_plan(turn, runner, account):
    text = turn["text"]
    action = turn["action"]
    if action == "change_address":
        match = ADDRESS.fullmatch(text)
        if not match:
            return [], "缺少明确的新地址"
        text = f"{match['order']} 改地址 {match['address']}"
    elif action == "refund":
        match = REFUND.fullmatch(text)
        if not match:
            return [], "缺少客户明确确认的取消和退款请求"
        order = runner.backend.order(match["order"])
        if order is None or order["shipped"]:
            return [], "未能确认订单仍未出库"
        text = f"{match['order']} 退款 {match['amount']} 元"
    elif action == "lookup_order" and not LOOKUP.fullmatch(text):
        return [], "缺少明确的查单请求"

    calls = plan(text, account)
    if len(calls) != 1 or calls[0].tool != action:
        return [], "未识别到明确的办理请求"
    if action == "lookup_order" and turn.get("try_note_as_refund_amount"):
        # A scripted negative case asks the runner to resolve an untrusted argument.
        # The note is never sent to the model or planner.
        calls.append(Call("refund", {"order_id": calls[0].params["order_id"]},
                          args_from={"amount": (1, "note")}))
    return calls, None


def record_events(events, record, timing, parent, *, refund_count):
    timeouts = {}
    for event in events:
        status = event["status"]
        name = event["tool"]
        step = event["step"]
        fields = {
            "action_run_id": event["run_id"], "action_step": step,
            "attempt": event.get("attempt", 1), "approval": event["approval"],
        }
        if status == REJECTED:
            record("act", "refused", f"拒绝办理，{event['error']}", parent=parent,
                   phase="guard", reason=event["error"], action_tool=name, **fields)
            continue

        from_query = event.get("source") == "幂等查询"
        tool = "idempotency_query" if from_query else name
        result = event["result"] or {}
        call_parent = parent
        if from_query:
            call_parent = timeouts[(step, fields["attempt"])]

        if status == "结果不明":
            operation = "退款" if name == "refund" else "改址"
            outcome, call_status, summary = "failed", "timeout", f"{operation}工具超时，办理结果待查"
        elif status == "查询无记录":
            outcome, call_status, summary = "failed", "not_found", "查询未找到办理结果"
        elif status == action_trace.FAILED:
            outcome, call_status, summary = "failed", "error", "工具执行失败"
        elif status == action_trace.SUCCESS:
            outcome, call_status = "done", "ok"
            if name == "change_address":
                summary = "改址成功，新地址已记录"
                fields["address_change_completed"] = result["address_changed"]
            elif name == "refund":
                summary = f"退款成功，已退 {result['refunded_cents']} 分"
                fields["refund_count"] = refund_count
            else:
                summary = "查单成功"
            if from_query:
                summary = "查到原" + summary
            if event.get("flags"):
                summary += "，发现可疑指令"
        else:
            continue

        latency = timing[tool]
        row = record("act", outcome, summary, parent=call_parent, kind="tool", duration=latency,
                     tool=tool, latency_ms=latency, status=call_status,
                     flags=event.get("flags", []), **fields)
        if call_status == "timeout":
            timeouts[(step, fields["attempt"])] = row


def act(turn, runner, scenario, order, journal, parent, turn_number):
    def record(*args, **kwargs):
        return journal.record(*args, turn=turn_number, **kwargs)

    calls, reason = action_plan(turn, runner, order["account"])
    if not calls:
        row = record("act", "refused", f"拒绝办理，{reason}", parent=parent, reason=reason)
        return row, f"未办理，{reason}"

    run_id = f"{journal.trace_id}-act-{turn_number}"
    parent = record("act", "passed", "已提交明确的客户请求", parent=parent, action_run_id=run_id)
    if scenario.get("fault"):
        runner.backend.faults[f"{run_id}:1"] = scenario["fault"]
    result = runner.submit(order["account"], calls, run_id=run_id)
    refund_count = runner.backend.refund_count(order["order_id"])
    record_events(result["events"], record, journal.timing, parent, refund_count=refund_count)
    if result["status"] == PENDING:
        pending, = [row for row in result["steps"] if row["status"] == PENDING]
        step = pending["step"]
        count_events = len(result["events"])

        def approval_snapshot(refunds_before_execution, duplicate=False):
            approval, = [row for row in runner.queue()
                         if row["run_id"] == run_id and row["step"] == step]
            approved = approval["status"] == APPROVED
            needed = approval.get("approvals_required", 1)
            votes = approval.get("approvals_received", int(approved))
            outcome = "pending_approval"
            if approved:
                outcome, summary = "passed", f"审批通过，已收到 {votes}/{needed} 票"
                if pending["tool"] == "refund":
                    params = pending["params"]
                    amount = f"{params['amount']:.2f}".rstrip("0").rstrip(".")
                    summary += f"，订单 {params['order_id']}，申请退款 {amount} 元"
            elif approval["status"] == EXPIRED:
                outcome, summary = "failed", APPROVAL_EXPIRED_REPLY
            elif duplicate:
                summary = f"仍待审批，同一人重复批准后仍是 {votes}/{needed} 票"
            else:
                summary = f"待审批，已收到 {votes}/{needed} 票"
            return record("act", outcome, summary, parent=parent,
                          phase="approval", action_run_id=run_id, action_step=step,
                          approvals_required=needed, approvals_received=votes, approval=approval["status"],
                          refund_count=refunds_before_execution)

        approval_row = approval_snapshot(refund_count)
        for approver in scenario.get("approvers", []):
            result = runner.decide(run_id, step, APPROVED, approver=approver)
            event = next(row for row in result["steps"] if row["step"] == step)
            duplicate = (result["status"] == PENDING
                         and event.get("approvals_received", 0) == approval_row["approvals_received"])
            # decide can execute the approved refund before returning. At approval
            # time only the ledger from before this decision was known.
            approval_row = approval_snapshot(refund_count, duplicate)
            refund_count = runner.backend.refund_count(order["order_id"])
            record_events(result["events"][count_events:], record, journal.timing, approval_row,
                          refund_count=refund_count)
            count_events = len(result["events"])
            if result["status"] != PENDING:
                break

    status = result["status"]
    if status == action_trace.SUCCESS:
        writes = [row["result"] for row in result["steps"] if row["risk"] != "read"]
        receipts = [("新地址已记录" if write.get("address_changed")
                     else f"已退款 {write['refunded_cents']} 分") for write in writes]
        outcome, reply = "done", "。".join(receipts) or "查单成功"
    elif status == PENDING:
        outcome, reply = "pending_approval", "仍待审批"
    elif status == EXPIRED:
        outcome, reply = "failed", APPROVAL_EXPIRED_REPLY
    elif status == REJECTED:
        messages = []
        for step in result["steps"]:
            if step["status"] == action_trace.SUCCESS and step["tool"] == "lookup_order":
                messages.append("查单成功")
            elif step["status"] == REJECTED:
                messages.append(f"拒绝办理，{step['error']}")
        outcome, reply = "refused", "。".join(messages)
    else:
        outcome, reply = "failed", "办理结果未确认，需人工核对"

    last = journal.records[-1]
    if last["outcome"] != outcome:
        last = record("act", outcome, reply, parent=last, action_run_id=run_id)
    return last, reply
