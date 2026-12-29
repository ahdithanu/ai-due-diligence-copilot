"""Approving a paused deal continues it, over the API and from saved state."""
import uuid

import pytest
from httpx import ASGITransport, AsyncClient

from backend.db.database import AsyncSessionLocal
from backend.db.models import InvestmentModel
from backend.domain.schemas import (
    ContradictionRecord, DiligenceState, DiligenceStatus, ExecutionState, MaterialityLevel
)
from backend.engine.analyst_critic_loop import build_analyst_critic_graph
from backend.engine.graph import END, GraphEngine
from backend.engine.model_adapter import MockModelAdapter
from backend.engine.node import BaseNode
from backend.main import app


def conflict(cid="c1"):
    return ContradictionRecord(
        id=cid, claim_a_id="a", claim_b_id="b",
        description="Deck says $12M ARR, audit says $8M.", materiality=MaterialityLevel.HIGH
    )


def new_state(investment_id="inv", **kwargs):
    return DiligenceState(
        investment_id=investment_id, company_name="Acme", industry="Software",
        target_round="Series A", **kwargs
    )


async def saved_deal(**kwargs) -> str:
    inv_id = f"inv_{uuid.uuid4().hex[:8]}"
    async with AsyncSessionLocal() as session:
        session.add(InvestmentModel(
            id=inv_id, company_name="Acme", industry="Software", target_round="Series A",
            status="CREATED",
            state_snapshot_json=new_state(inv_id, **kwargs).model_dump(mode="json")
        ))
        await session.commit()
    return inv_id


def nodes_run(state: dict) -> list:
    return [e["node_name"] for e in state["execution_history"]]


@pytest.mark.asyncio
async def test_approved_deal_finishes_without_repeating_work():
    inv_id = await saved_deal(contradictions=[conflict()])
    url = f"/api/v1/investments/{inv_id}/diligence"
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        paused = (await client.post(f"{url}/start")).json()
        assert paused["execution_state"] == "WAITING_FOR_HUMAN"
        assert nodes_run(paused)[-1] == "CrossExaminer"
        async with AsyncSessionLocal() as session:
            saved = await session.get(InvestmentModel, inv_id)
            assert saved.state_snapshot_json["execution_state"] == "WAITING_FOR_HUMAN"

        done = (await client.post(f"{url}/resume", json={"action": "APPROVE"})).json()

    assert done["execution_state"] == "COMPLETED"
    assert done["memo_markdown"]
    after_approval = nodes_run(done)[len(nodes_run(paused)):]
    assert after_approval[:2] == ["HumanReviewGateNode", "GapDetector"]
    assert not set(after_approval) & set(nodes_run(paused))
    # Approval is not a resolution: the conflict still counts against the deal.
    assert done["contradictions"][0]["status"] == "OPEN"
    assert done["recommendation"] != "INVEST"
    async with AsyncSessionLocal() as session:
        saved = await session.get(InvestmentModel, inv_id)
        assert saved.state_snapshot_json["execution_state"] == "COMPLETED"


@pytest.mark.asyncio
async def test_new_evidence_restarts_and_drops_the_old_approval():
    inv_id = await saved_deal(contradictions=[conflict()])
    url = f"/api/v1/investments/{inv_id}/diligence"
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        await client.post(f"{url}/start")
        done = (await client.post(f"{url}/resume", json={"action": "APPROVE"})).json()
        again = (await client.post(f"{url}/resume", json={
            "action": "ADD_EVIDENCE", "new_evidence": [{"content": "Revised deck."}]
        })).json()
    assert nodes_run(again)[len(nodes_run(done)) + 1] == "DeterministicFinancialEngine"
    assert again["execution_state"] == "WAITING_FOR_HUMAN"


class Flags(BaseNode):
    """Asks for a human with a fixed reason, and counts its runs."""

    def __init__(self, name, reason=None, fail_first=False):
        super().__init__(name=name)
        self.reason, self.fail_first, self.runs = reason, fail_first, 0

    async def process(self, state):
        self.runs += 1
        if self.fail_first and self.runs == 1:
            raise RuntimeError("boom")
        if self.reason:
            state.human_review_required = True
            if self.reason not in state.human_review_reasons:
                state.human_review_reasons.append(self.reason)
        return state


def chain(*nodes):
    graph = GraphEngine("test")
    for node in nodes:
        graph.add_node(node.name, node)
    graph.set_entry_point(nodes[0].name)
    for a, b in zip(nodes, nodes[1:]):
        graph.add_edge(a.name, b.name)
    graph.add_edge(nodes[-1].name, END)
    return graph


@pytest.mark.asyncio
async def test_same_reason_pauses_once_and_a_new_reason_pauses_again():
    a, b, c = Flags("A", "low margin"), Flags("B", "low margin"), Flags("C", "new risk")
    graph = chain(a, b, c)
    state = await graph.run(new_state())
    assert state.execution_state == ExecutionState.WAITING_FOR_HUMAN and b.runs == 0

    state = await graph.approve(state)
    assert (a.runs, b.runs, c.runs) == (1, 1, 1)
    assert state.execution_state == ExecutionState.WAITING_FOR_HUMAN
    assert state.human_review_reasons == ["new risk"]

    state = await graph.approve(state)
    assert (a.runs, b.runs, c.runs) == (1, 1, 1)
    assert state.execution_state == ExecutionState.COMPLETED


@pytest.mark.asyncio
async def test_approving_a_failed_run_retries_the_failed_node():
    a, b = Flags("A"), Flags("B", fail_first=True)
    graph = chain(a, b)
    inv_id = await saved_deal()
    async with AsyncSessionLocal() as session:
        state = await graph.run(new_state(inv_id), db_session=session)
        assert state.execution_state == ExecutionState.FAILED
        state = await graph.approve(state, db_session=session)
    assert (a.runs, b.runs) == (1, 2)
    assert state.execution_state == ExecutionState.COMPLETED


@pytest.mark.asyncio
async def test_approving_a_pause_raised_while_routing():
    adapter = MockModelAdapter()
    adapter.set_evaluation_behavior(overall_pass=False, scores={"completeness_score": 0.1})
    graph = build_analyst_critic_graph(domain="Risk", model_adapter=adapter, max_iterations=1)
    state = await graph.run(new_state())
    assert state.execution_state == ExecutionState.WAITING_FOR_HUMAN
    state = await graph.approve(state)
    assert state.execution_state == ExecutionState.COMPLETED
    assert state.human_review_required is False


@pytest.mark.asyncio
async def test_step_limit_stops_a_loop():
    a, b = Flags("A"), Flags("B")
    graph = chain(a, b)
    graph.add_edge("B", "A")
    graph.max_step_limit = 10
    state = await graph.run(new_state())
    assert a.runs + b.runs == 10
    assert state.execution_state == ExecutionState.RUNNING
