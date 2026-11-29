"""Use agent-watch's rules and add a once-per-request slow-call alert."""

import json

from .deps import DEPS, dependency_imports

with dependency_imports():
    from agentwatch.alerts import atomic_output, process_records, read_config, read_state, upgrade_state
    from agentwatch.logread import read_log


SLOW_CALL_MS = 3000


class AlertMonitor:
    def __init__(self, state_path):
        self.state_path = state_path
        self.config = read_config(DEPS / "agent-watch" / "config.json")

    def process(self, log_path):
        log = read_log(log_path)
        if log.bad_lines:
            raise ValueError("模型调用日志包含无效记录")
        log.index_requests()
        state = upgrade_state(read_state(self.state_path), log.records, self.config)
        alerts = process_records(log.records, self.config, state)
        alerted = set(state.get("slow_request_ids", []))
        for record in log.records:
            if record.line_number <= state["processed_lines"]:
                continue
            call = record.call
            request_id = call["request_id"]
            latency = call["latency_ms"]
            if call["status"] == "ok" and latency > SLOW_CALL_MS and request_id not in alerted:
                alerts.append({
                    "type": "slow_call", "ts": call["ts"], "model": call["model"],
                    "request_id": request_id, "request_ids": [request_id],
                    "latency_ms": latency if isinstance(latency, int) else float(latency),
                    "threshold_ms": SLOW_CALL_MS,
                })
                alerted.add(request_id)

        state["slow_request_ids"] = sorted(alerted)
        state["processed_lines"] = log.line_count
        with atomic_output(self.state_path) as target:
            json.dump(state, target, ensure_ascii=False)
        return alerts
