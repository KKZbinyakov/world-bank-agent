"""Conversation state and multi-turn recomputation tests."""

from __future__ import annotations

from test_agent_orchestrator import (
    FakeAIClient,
    FakeGateway,
    _tool_call,
    _valid_draft_from_output,
)
from wb_insight.agent.models import (
    AgentRequest,
    AgentState,
    DraftSection,
    ResolvedCountry,
    ResponsesTurnResult,
    StructuredDraft,
)
from wb_insight.agent.orchestrator import AgentOrchestrator, InMemoryConversationStore


def test_active_run_change_invalidates_response_chain_and_evidence_refs() -> None:
    state = AgentState(
        conversation_id="conv-1",
        active_run_id="run-old",
        previous_response_id="response-old",
        previous_tool_result_refs=("ev-old",),
        resolved_countries=(ResolvedCountry(country_code="KAZ", country_name="Kazakhstan"),),
    )

    updated = state.for_run("run-new")

    assert updated.active_run_id == "run-new"
    assert updated.previous_response_id is None
    assert updated.previous_tool_result_refs == ()
    assert updated.resolved_countries == state.resolved_countries


def test_selection_change_invalidates_analytical_references() -> None:
    state = AgentState(
        conversation_id="conv-1",
        active_run_id="run-1",
        previous_tool_result_refs=("ev-old",),
        resolved_countries=(ResolvedCountry(country_code="KAZ", country_name="Kazakhstan"),),
    )

    updated = state.with_selections(
        countries=(
            *state.resolved_countries,
            ResolvedCountry(country_code="TUR", country_name="Türkiye"),
        )
    )

    assert [item.country_code for item in updated.resolved_countries] == ["KAZ", "TUR"]
    assert updated.previous_tool_result_refs == ()


def test_in_memory_store_retains_typed_state_not_assistant_prose() -> None:
    store = InMemoryConversationStore()
    state = AgentState(conversation_id="conv-1", active_run_id="run-1")

    store.put(state)

    assert store.get("conv-1") == state
    assert not hasattr(store.get("conv-1"), "answer")


def test_multiturn_country_change_recomputes_analytical_tool() -> None:
    first_call = _tool_call(
        name="compare_countries_v1",
        arguments={
            "countries": ["RUS", "KAZ"],
            "metric": "gdp_per_capita_current_usd",
        },
        response_id="response-call-1",
    )
    second_call = _tool_call(
        name="compare_countries_v1",
        arguments={
            "countries": ["RUS", "KAZ", "TUR"],
            "metric": "gdp_per_capita_current_usd",
        },
        response_id="response-call-2",
    )
    ai = FakeAIClient(
        [
            first_call,
            _valid_draft_from_output,
            second_call,
            _valid_draft_from_output,
        ]
    )
    gateway = FakeGateway()
    store = InMemoryConversationStore()
    orchestrator = AgentOrchestrator(
        ai_client=ai,
        gateway=gateway,
        conversation_store=store,
    )

    first = orchestrator.respond(
        AgentRequest(message="Compare Russia and Kazakhstan.", conversation_id="conv-1")
    )
    second = orchestrator.respond(
        AgentRequest(message="Now add Türkiye.", conversation_id="conv-1")
    )

    assert first.conversation_id == second.conversation_id == "conv-1"
    assert gateway.calls == [
        (
            "compare_countries_v1",
            {
                "countries": ["RUS", "KAZ"],
                "metric": "gdp_per_capita_current_usd",
                "descending": True,
            },
        ),
        (
            "compare_countries_v1",
            {
                "countries": ["RUS", "KAZ", "TUR"],
                "metric": "gdp_per_capita_current_usd",
                "descending": True,
            },
        ),
    ]
    assert ai.requests[2].previous_response_id == first.response_id
    assert '"country_code":"RUS"' in ai.requests[2].instructions
    assert '"country_code":"KAZ"' in ai.requests[2].instructions
    assert '"country_code":"TUR"' in ai.requests[3].instructions
    assert "context only, not quantitative evidence" in ai.requests[3].instructions


def test_run_change_does_not_send_stale_previous_response_id() -> None:
    store = InMemoryConversationStore()
    store.put(
        AgentState(
            conversation_id="conv-1",
            active_run_id="run-old",
            previous_response_id="response-old",
        )
    )
    ai = FakeAIClient(
        [
            ResponsesTurnResult(
                response_id="response-new",
                draft=StructuredDraft(
                    sections=(DraftSection(text="Run changed; request resolved again."),),
                    claims=(),
                ),
            )
        ]
    )
    gateway = FakeGateway(run_id="run-new")

    AgentOrchestrator(ai_client=ai, gateway=gateway, conversation_store=store).respond(
        AgentRequest(
            message="Continue.",
            conversation_id="conv-1",
            previous_response_id="response-old-from-client",
        )
    )

    assert ai.requests[0].previous_response_id is None
