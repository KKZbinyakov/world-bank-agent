"""Conversation state and multi-turn recomputation tests."""

from __future__ import annotations

from test_agent_orchestrator import (
    FakeAIClient,
    FakeGateway,
    ResolutionGateway,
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
    assert updated.resolved_countries == ()
    assert updated.state_revision == state.state_revision + 1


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
    ai = FakeAIClient(
        [
            ResponsesTurnResult(response_id="first-final", draft_validation_failed=True),
            ResponsesTurnResult(response_id="second-final", draft_validation_failed=True),
        ]
    )
    gateway = ResolutionGateway()
    store = InMemoryConversationStore()
    orchestrator = AgentOrchestrator(
        ai_client=ai,
        gateway=gateway,
        conversation_store=store,
    )

    first = orchestrator.respond(
        AgentRequest(
            message="Compare Russia and Kazakhstan by GDP per capita.",
            conversation_id="conv-1",
        )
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
                "metric": "2:NY.GDP.PCAP.CD",
                "descending": True,
            },
        ),
        (
            "compare_countries_v1",
            {
                "countries": ["RUS", "KAZ", "TUR"],
                "metric": "2:NY.GDP.PCAP.CD",
                "descending": True,
            },
        ),
    ]
    assert all(request.previous_response_id is None for request in ai.requests)
    assert all(request.tools == () for request in ai.requests)
    assert all(request.tool_choice == "none" for request in ai.requests)
    assert first.product_success
    assert second.product_success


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
