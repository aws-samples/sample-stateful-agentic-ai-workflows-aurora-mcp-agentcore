"""The evidence must belong to this execution even among concurrent traveler reads."""

import pytest

from backend.db.journey_document import _authorization


@pytest.mark.asyncio
@pytest.mark.parametrize("executions", [{}, {"items": [{"access_audit_id": None}]}])
async def test_no_link_does_not_guess_from_timestamps(executions):
    async def q(sql, params):
        raise AssertionError("an unlinked execution cannot name a decision")

    evidence = await _authorization(q, "trv_1", executions)
    assert evidence["status"] == "unavailable"


def executions(audit_id="authz_admitted"):
    return {"items": [{"access_audit_id": "authz_older"}, {"access_audit_id": audit_id}]}


@pytest.mark.asyncio
async def test_the_decision_is_read_by_traveler_and_exact_claim_id():
    seen = []

    async def q(sql, params):
        assert "audit_id = %s" in sql
        assert "requested_traveler_id = %s" in sql
        seen.append(params)
        return []

    await _authorization(q, "trv_1", executions())
    assert seen == [("trv_1", "authz_admitted", "allow")]


def audit_table(rows):
    """traveler_access_audit as the evidence query reads it, with the parameters it binds."""
    async def q(sql, params):
        traveler, audit_id, decision = params
        found = [row for row in rows if row["requested_traveler_id"] == traveler
                 and row["audit_id"] == audit_id and row["decision"] == decision]
        return found

    return q


@pytest.mark.asyncio
async def test_a_cross_traveler_refusal_cannot_become_the_runs_evidence():
    """Only an allow admits a run; another caller's 403 for this traveler admitted nothing."""
    admitted = {
        "audit_id": "authz_admitted", "requested_traveler_id": "trv_1",
        "identity_provider": "aws_iam", "subject_id": "AROA",
        "principal": "arn:aws:sts::1:assumed-role/Meridian/s", "decision": "allow",
        "reason": "active identity binding", "decided_at": "2026-10-02T13:59:00+00:00",
    }
    refused = {
        "audit_id": "authz_refused", "requested_traveler_id": "trv_1",
        "identity_provider": "cognito", "subject_id": "sub-decoy",
        "principal": "traveler:trv_demo_decoy", "decision": "deny",
        "reason": "requested traveler is not the signed-in traveler",
        "decided_at": "2026-10-02T13:59:30+00:00",
    }

    profile = {**admitted, "audit_id": "profile_read"}
    q = audit_table([profile, admitted, refused])
    evidence = await _authorization(q, "trv_1", executions())
    refused = await _authorization(q, "trv_1", executions("authz_refused"))
    assert refused["status"] == "unavailable"
    assert (await _authorization(q, "trv_2", executions()))["status"] == "unavailable"

    assert evidence["audit_id"] == "authz_admitted" and evidence["decision"] == "allow"


@pytest.mark.asyncio
async def test_missing_decision_reports_unavailable():
    async def q(sql, params):
        return []

    evidence = await _authorization(q, "trv_1", executions("authz_1"))

    assert evidence["status"] == "unavailable"
    assert evidence["source"] == "traveler_access_audit"
    assert evidence["reason"]


@pytest.mark.asyncio
async def test_a_linked_decision_is_reported_as_observed():
    async def q(sql, params):
        return [{
            "audit_id": "authz_1", "identity_provider": "aws_iam", "subject_id": "AROA",
            "principal": "arn:aws:sts::1:assumed-role/Meridian/s", "decision": "allow",
            "reason": "active identity binding", "decided_at": "2026-10-01 10:00:00",
        }]

    evidence = await _authorization(q, "trv_1", executions("authz_1"))

    assert evidence["status"] == "observed"
    assert evidence["audit_id"] == "authz_1"
    assert evidence["observed_at"] == "2026-10-01T10:00:00+00:00"
