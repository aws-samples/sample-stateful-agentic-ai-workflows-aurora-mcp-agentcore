"""Each chat phase receives only the verified traveler and its own turn options."""

from unittest.mock import AsyncMock, Mock

import pytest

import backend.routers.chat as route
from backend.activity import Product
from backend.http_auth import HttpPrincipal


@pytest.mark.parametrize(("phase", "operation", "result", "identity_key"), [
    (1, "sql_search", ([], []), None),
    (2, "mcp_search", ([], [], "Tool answer"), "traveler_id"),
    (3, "retrieval_agent_search", ([], [], "Retrieval answer", None), "traveler_id"),
    (4, "production_search", ([], [], "Concierge answer", "thread", []), "customer_id"),
    (5, "run_workflow_turn", ([], [], "Workflow answer", "thread", "paused", False, None),
     "traveler_id"),
])
async def test_a_turn_resolves_identity_and_reports_completion_once(
    monkeypatch, phase, operation, result, identity_key,
):
    principal = HttpPrincipal(
        subject_id="subject", traveler_id="traveler", authentication="cognito",
    )
    execute, complete = AsyncMock(return_value=result), Mock()
    monkeypatch.setattr(route, operation, execute)
    monkeypatch.setattr(route, "log_turn_complete", complete)
    request = route.ChatRequest(phase=phase, message="Tokyo", customer_id="me")
    response = await route.chat(request, principal)
    execute.assert_awaited_once()
    kwargs = execute.await_args.kwargs
    if identity_key:
        assert kwargs[identity_key] == principal.traveler_id
    if phase == 4:
        assert kwargs["authorization_subject"] == principal.subject_id
    if phase == 5:
        assert response.follow_ups == ["Resume workflow from the saved step"]
    complete.assert_called_once()
    assert complete.call_args.args == (phase,) and not response.failed
    assert request.customer_id == "me"


@pytest.mark.parametrize(("first", "second", "suggestion"), [
    ("Family Trips", "City Breaks", "Theme park vacation with kids"),
    ("City Breaks", "Family Trips", "Romantic weekend in Europe"),
])
def test_follow_ups_keep_the_category_of_the_highest_ranked_result(first, second, suggestion):
    products = [
        Product(product_id=category, name="Trip", brand="Brand", category=category,
                price=1, description="", image_url="")
        for category in (first, second)
    ]
    assert route.generate_follow_ups("Find trips", products, 3)[0] == suggestion
