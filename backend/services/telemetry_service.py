"""
Structured Production Trace Telemetry Service.

Logs every LLM inference, RAG retrieval, guardrail check, and scanner run
to an append-only JSONL telemetry stream (and optionally Postgres/SQLite)
so pilot operators can inspect real failures, latencies, and token costs.
"""

import json
import os
import uuid
from datetime import datetime, timezone
from typing import Dict, Any, List, Optional


TELEMETRY_LOG_PATH = os.path.join(
    os.path.dirname(os.path.dirname(os.path.dirname(__file__))),
    "storage",
    "pilot_traces.jsonl",
)


class TelemetryService:
    def __init__(self, log_path: str = TELEMETRY_LOG_PATH):
        self.log_path = log_path
        self._recent: List[Dict[str, Any]] = []

    def record_trace(
        self,
        operation: str,
        investment_id: Optional[str] = None,
        org_id: str = "org_sequoia_apex",
        model_name: str = "mock",
        latency_ms: float = 0.0,
        prompt_tokens: int = 0,
        completion_tokens: int = 0,
        guardrail_passed: bool = True,
        metadata: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        entry = {
            "trace_id": str(uuid.uuid4()),
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "operation": operation,
            "investment_id": investment_id,
            "org_id": org_id,
            "model_name": model_name,
            "latency_ms": round(latency_ms, 2),
            "prompt_tokens": prompt_tokens,
            "completion_tokens": completion_tokens,
            "guardrail_passed": guardrail_passed,
            "metadata": metadata or {},
        }
        self._recent.insert(0, entry)
        if len(self._recent) > 500:
            self._recent = self._recent[:500]

        try:
            os.makedirs(os.path.dirname(self.log_path), exist_ok=True)
            with open(self.log_path, "a", encoding="utf-8") as f:
                f.write(json.dumps(entry) + "\n")
        except Exception:
            pass

        return entry

    def get_recent_traces(self, limit: int = 50, org_id: Optional[str] = None) -> List[Dict[str, Any]]:
        traces = self._recent
        if org_id:
            traces = [t for t in traces if t.get("org_id") == org_id]
        return traces[:limit]


telemetry_service = TelemetryService()
