"""The lost-response proof ends by giving the hold back through the Gateway."""

import json

import pytest

from backend.agents.phase_05_workflow.governed_hold import HOLD_TOOL, HoldOutcomeUnknown
from scripts import lost_response_proof as proof
from scripts.lost_response_proof import check_release
from tests.phase5_support import GatewayFake

HOLD = {"hold_request_id": "hrq_1", "booking_id": "bk_1"}


class Client:
    def __init__(self, status):
        self._status = status

    async def execute(self, sql, params):
        return [{"status": self._status}]


def call_tool(name, arguments):
    body = {"release": {"status": "released", "replayed": False}}
    return {"result": {"content": [{"type": "text", "text": json.dumps(body)}]}}


async def test_the_step_passes_when_aurora_shows_the_booking_released():
    await check_release(Client("released"), "jrn_1", HOLD, call_tool)


async def test_the_step_fails_when_aurora_still_shows_the_booking_held():
    with pytest.raises(AssertionError, match="Aurora still shows"):
        await check_release(Client("held"), "jrn_1", HOLD, call_tool)


async def test_the_step_fails_when_the_gateway_does_not_accept_the_release():
    def refused(name, arguments):
        return {"result": {"isError": True, "content": [
            {"type": "text", "text": "Tool Execution Denied: no policy"}]}}

    with pytest.raises(AssertionError, match="not accepted"):
        await check_release(Client("released"), "jrn_1", HOLD, refused)


@pytest.mark.parametrize("journey", ["jrn_1", "jrn_other"])
async def test_worker_only_discards_a_receipt_for_its_paused_journey(monkeypatch, capsys, journey):
    async def identity():
        pass

    async def run(thread, *, resume, gateway_wrapper=None):
        if not resume:
            return {"workflow_status": "paused", "journey_id": "jrn_1"}
        gateway = gateway_wrapper(GatewayFake(journey_id=journey))
        try:
            gateway(HOLD_TOOL, {
                "bookingId": "bk_1", "holdRequestId": "hrq_1", "journeyRef": thread,
                "travelers": 1, "packageId": "pkg_1", "duration": "3 nights",
                "travelerConfirmed": True, "totalCents": 10000, "budgetCeilingCents": 20000,
            })
        except TimeoutError as exc:
            raise HoldOutcomeUnknown() from exc

    monkeypatch.setattr(proof, "report_worker_identity", identity)
    monkeypatch.setattr(proof, "_run_workflow", run)
    code = await proof.worker("loss-test")
    output = capsys.readouterr().out
    if journey == "jrn_1":
        assert code == proof.EXPECTED_LOSS_EXIT
        assert json.loads(output) == {"event": "reply_lost", "booking_id": "bk_1"}
    else:
        assert code == 1
        assert not output
