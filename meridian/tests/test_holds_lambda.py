"""The holds Lambda authorizes its own role, steps down to meridian_app, and holds atomically."""

from __future__ import annotations

import hashlib
import json
import sys
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

import pytest
from botocore.exceptions import ClientError

TARGET = (
    Path(__file__).resolve().parents[1]
    / "meridian_agentcore"
    / "agentcore"
    / "gateway_targets"
    / "meridian_holds"
)
sys.path.insert(0, str(TARGET))

import lambda_function as holds  # noqa: E402

from backend.audit_vocabulary import CODE_CLASSES  # noqa: E402


class FakeDataApi:
    def __init__(self, rows_by_marker):
        self.rows_by_marker = rows_by_marker
        self.statements = []
        self.parameters = []
        self.tx = []

    def begin_transaction(self, **kwargs):
        self.tx.append("begin")
        return {"transactionId": "tx-1"}

    def commit_transaction(self, **kwargs):
        self.tx.append("commit")
        return {"transactionStatus": "Transaction Committed"}

    def rollback_transaction(self, **kwargs):
        self.tx.append("rollback")
        return {}

    def execute_statement(self, **kwargs):
        self.statements.append(kwargs["sql"])
        self.parameters.append(
            {p["name"]: next(iter(p["value"].values())) for p in kwargs.get("parameters", [])}
        )
        for marker, rows in self.rows_by_marker.items():
            if marker in kwargs["sql"]:
                return {"formattedRecords": json.dumps(rows)}
        return {"formattedRecords": "[]"}


@pytest.fixture
def config(monkeypatch):
    monkeypatch.setattr(
        holds, "CONFIG", holds.AuroraConfig("arn:cluster", "arn:secret", "meridian")
    )
    monkeypatch.setattr(
        holds, "SUBJECT", ("aws_iam", "AROAEXAMPLE", "arn:aws:sts::1:assumed-role/x/y")
    )


def _context(tool):
    return SimpleNamespace(
        client_context=SimpleNamespace(custom={"bedrockAgentCoreToolName": tool})
    )


def _hold_args():
    return {
        "travelerId": "trv_meridian_demo",
        "packageId": "CTY-002",
        "duration": "7 nights",
        "travelers": 2,
        "unitPriceCents": 250000,
        "totalCents": 500000,
        "holdMinutes": 720,
        "travelerConfirmed": True,
        "budgetCeilingCents": 700000,
        "journeyRef": "concierge:conv-1",
    }


def test_get_package_details_reads_availability(config, monkeypatch):
    api = FakeDataApi({
        "FROM trip_packages": [{
            "package_id": "CTY-002",
            "name": "Tokyo",
            "durations": '["7 nights"]',
            "availability": '{"7 nights": 4}',
            "highlights": '["Sushi"]',
            "price_per_person": 2500.0,
        }]
    })
    monkeypatch.setattr(holds, "RDS", api)
    result = holds.lambda_handler(
        {"packageId": "CTY-002"}, _context("MeridianHolds___get_package_details")
    )
    assert result["package"]["availability"] == {"7 nights": 4}
    assert "Tokyo" in result["summary"]
    assert "4 places" in result["summary"]
    assert "\u00b7" not in result["summary"]
    assert result["summary"].startswith("Tokyo, ")


def test_hold_refuses_when_the_workload_has_no_grant(config, monkeypatch):
    api = FakeDataApi({"FROM traveler_identity_bindings": []})
    monkeypatch.setattr(holds, "RDS", api)
    result = holds.lambda_handler(_hold_args(), _context("MeridianHolds___create_courtesy_hold"))
    assert result["error"] == "traveler_not_authorized"
    assert result["governance"]["decision"] == "deny"
    audits = [
        p
        for s, p in zip(api.statements, api.parameters, strict=True)
        if "traveler_access_audit" in s
    ]
    assert audits[-1]["decision"] == "deny"
    assert api.tx == ["begin", "rollback"]
    assert not any("create_courtesy_hold" in s for s in api.statements)


@pytest.mark.parametrize(("tool", "args"), [
    ("MeridianHolds___create_courtesy_hold", _hold_args()),
    ("MeridianHolds___confirm_booking", None),
])
def test_a_grant_refusal_names_the_deny_row_it_kept(config, monkeypatch, tool, args):
    """The audit id lets the Runtime span prove which layer refused."""
    api = FakeDataApi({"FROM traveler_identity_bindings": []})
    monkeypatch.setattr(holds, "RDS", api)
    result = holds.lambda_handler(args or _booking_args(), _context(tool))

    kept = [
        p for s, p in zip(api.statements, api.parameters, strict=True)
        if "traveler_access_audit" in s and p["decision"] == "deny"
    ][-1]
    assert result["error"] == "traveler_not_authorized"
    assert result["final"] is True
    assert "Asking again will not change the answer" in result["message"]
    assert result["governance"]["decision"] == "deny"
    assert result["governance"]["access_audit_id"] == kept["audit_id"]
    assert kept["audit_id"].startswith("authz_")


def test_the_audit_vocabulary_classifies_exactly_the_codes_this_lambda_names():
    rolled_back = {"hold_failed", "booking_failed", "release_failed"}
    assert set(CODE_CLASSES) == set(holds.BUSINESS_ERRORS) | rolled_back
    assert len(holds.BUSINESS_ERRORS) == len(set(holds.BUSINESS_ERRORS))


CATALOG_PRICE = {"FROM trip_packages": [{"unit_price_cents": 250000}]}
# Jordan-like saved facts: a $3,500 per-person cap allows $7,000 for the party of two.
SAVED_BUDGET = {"FROM traveler_preferences": [
    {"preference_key": "budget_cap", "preference_value": "Max $3,500 per person"},
]}
# The held booking a confirmation checks the saved budget against.
BOOKED_PARTY = {"FROM booking_lines bl": [{"travelers_count": 2, "status": "held"}]}

RECEIPT = [{
    "status": "held",
    "created_at": "2026-09-10 12:00:00+00",
    "hold_expires_at": "2026-09-11 00:00:00+00",
    "observed_at": "2026-09-10 12:00:01+00",
}]


def test_hold_sets_scope_steps_down_and_returns_the_row(config, monkeypatch):
    api = FakeDataApi({
        **CATALOG_PRICE,
        **SAVED_BUDGET,
        "FROM traveler_identity_bindings": [{"binding_id": "bind_1"}],
        "FROM journey_threads": [{"journey_id": "jrn_1"}],
        "FROM create_courtesy_hold": [{
            "booking_id": "HLD-1",
            "status": "held",
            "replayed": False,
            "seats_available": 4,
            "seats_reserved": 2,
            "seats_remaining": 2,
        }],
        "FROM bookings": RECEIPT,
    })
    monkeypatch.setattr(holds, "RDS", api)
    result = holds.lambda_handler(_hold_args(), _context("MeridianHolds___create_courtesy_hold"))
    assert result["hold"]["bookingId"] == "HLD-1"
    assert result["hold"]["seatsRemaining"] == 2
    assert result["hold"]["journeyId"] == "jrn_1"
    assert result["hold"]["expiresAt"] == "2026-09-11 00:00:00+00"
    assert result["hold"]["createdAt"] == "2026-09-10 12:00:00+00"
    assert result["governance"]["decision"] == "allow"
    joined = "\n".join(api.statements)
    assert "set_config('app.current_traveler_id'" in joined
    assert "set_config('app.thread_id'" in joined
    assert "SET LOCAL ROLE meridian_app" in joined
    assert joined.index("traveler_access_audit") < joined.index("SET LOCAL ROLE")
    assert joined.index("SET LOCAL ROLE") < joined.index("FROM create_courtesy_hold")
    assert joined.index("FROM create_courtesy_hold") < joined.index("FROM bookings")
    assert "journey_executions" not in joined
    assert api.tx == ["begin", "commit"]
    hold_params = api.parameters[api.statements.index(holds.HOLD_SQL)]
    assert hold_params["unit_price"] == "2500.00"
    assert hold_params["total"] == "5000.00"
    assert hold_params["request_id"].startswith("hrq_")


def test_a_workflow_caller_replays_its_saved_identity_under_its_lease(config, monkeypatch):
    api = FakeDataApi({
        **CATALOG_PRICE,
        **SAVED_BUDGET,
        "FROM traveler_identity_bindings": [{"binding_id": "bind_1"}],
        "FROM journey_threads": [{"journey_id": "jrn_1"}],
        "FROM journey_executions": [{"execution_id": "exe_1", "journey_id": "jrn_1"}],
        "FROM create_courtesy_hold": [{
            "booking_id": "HLD-CHK", "status": "held", "replayed": True,
            "seats_available": None, "seats_reserved": None, "seats_remaining": None,
        }],
        "FROM bookings": RECEIPT,
    })
    monkeypatch.setattr(holds, "RDS", api)
    args = {**_hold_args(), "journeyRef": "phase5-thread", "holdRequestId": "hrq_saved",
            "bookingId": "HLD-CHK", "executionId": "exe_1"}
    result = holds.lambda_handler(args, _context("MeridianHolds___create_courtesy_hold"))
    assert result["hold"]["replayed"] is True
    assert result["hold"]["bookingId"] == "HLD-CHK"
    assert result["hold"]["holdRequestId"] == "hrq_saved"
    hold_params = api.parameters[api.statements.index(holds.HOLD_SQL)]
    assert hold_params["request_id"] == "hrq_saved"
    assert hold_params["booking_id"] == "HLD-CHK"
    joined = "\n".join(api.statements)
    assert "FOR UPDATE" in joined and "set_config('app.execution_id'" in joined
    assert joined.index("journey_executions") < joined.index("FROM create_courtesy_hold")


def test_a_lost_lease_refuses_the_hold_before_any_write(config, monkeypatch):
    api = FakeDataApi({
        **CATALOG_PRICE,
        **SAVED_BUDGET,
        "FROM traveler_identity_bindings": [{"binding_id": "bind_1"}],
        "FROM journey_threads": [{"journey_id": "jrn_1"}],
        "FROM journey_executions": [],
    })
    monkeypatch.setattr(holds, "RDS", api)
    args = {**_hold_args(), "executionId": "exe_gone"}
    result = holds.lambda_handler(args, _context("MeridianHolds___create_courtesy_hold"))
    assert result["error"] == "execution_lease_lost"
    assert not any("create_courtesy_hold" in s for s in api.statements)
    assert api.tx == ["begin", "rollback"]


def test_new_journey_is_created_for_an_unknown_reference(config, monkeypatch):
    api = FakeDataApi({
        **CATALOG_PRICE,
        **SAVED_BUDGET,
        "FROM traveler_identity_bindings": [{"binding_id": "bind_1"}],
        "INSERT INTO journey_threads": [{"thread_id": "concierge:conv-1"}],
        "FROM create_courtesy_hold": [{
            "booking_id": "HLD-2", "status": "held", "replayed": False,
            "seats_available": 4, "seats_reserved": 1, "seats_remaining": 3,
        }],
        "FROM bookings": RECEIPT,
    })
    monkeypatch.setattr(holds, "RDS", api)
    result = holds.lambda_handler(_hold_args(), _context("MeridianHolds___create_courtesy_hold"))
    assert result["hold"]["journeyId"].startswith("jrn_")
    assert any("INSERT INTO journeys" in s for s in api.statements)
    assert any("INSERT INTO journey_threads" in s for s in api.statements)


def test_hold_reports_inventory_errors_by_name(config, monkeypatch):
    class Failing(FakeDataApi):
        def execute_statement(self, **kwargs):
            if "FROM create_courtesy_hold" in kwargs["sql"]:
                raise RuntimeError("ERROR: insufficient_inventory")
            return super().execute_statement(**kwargs)

    api = Failing({
        **CATALOG_PRICE,
        **SAVED_BUDGET,
        "FROM traveler_identity_bindings": [{"binding_id": "b"}],
        "FROM journey_threads": [{"journey_id": "jrn_1"}],
    })
    monkeypatch.setattr(holds, "RDS", api)
    result = holds.lambda_handler(_hold_args(), _context("MeridianHolds___create_courtesy_hold"))
    assert result["error"] == "insufficient_inventory"
    assert api.tx == ["begin", "rollback"]


LEAK = (
    "User: arn:aws:sts::123456789012:assumed-role/MeridianHoldsRole/session is not authorized "
    "to perform rds-data:ExecuteStatement; SELECT * FROM bookings"
)


def _leaking(marker):
    class Leaking(FakeDataApi):
        def execute_statement(self, **kwargs):
            if marker in kwargs["sql"]:
                raise ClientError({"Error": {"Code": "AccessDeniedException", "Message": LEAK}},
                                  "ExecuteStatement")
            return super().execute_statement(**kwargs)

    return Leaking


@pytest.mark.parametrize(("tool", "marker", "args", "code", "extra"), [
    ("create_courtesy_hold", "FROM create_courtesy_hold", lambda: _hold_args(), "hold_failed",
     {**CATALOG_PRICE, **SAVED_BUDGET, "FROM journey_threads": [{"journey_id": "jrn_1"}]}),
    ("confirm_booking", "FROM confirm_booking", lambda: _booking_args(), "booking_failed",
     {**BOOKED_PARTY, **SAVED_BUDGET}),
    ("release_hold", "FROM hold_requests hr", lambda: _release_args(), "release_failed", {}),
])
def test_a_failed_write_returns_a_fixed_code_and_none_of_the_exception_text(
    config, monkeypatch, capsys, tool, marker, args, code, extra
):
    api = _leaking(marker)({"FROM traveler_identity_bindings": [{"binding_id": "b"}], **extra})
    monkeypatch.setattr(holds, "RDS", api)

    result = holds.lambda_handler(args(), _context(f"MeridianHolds___{tool}"))

    assert result == {"error": code}
    assert api.tx == ["begin", "rollback"]
    records = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    failure = next(r for r in records if r.get("error_type"))
    assert failure["meridian_tool"] == tool and failure["error_type"] == "ClientError"
    assert "123456789012" not in failure["detail"] and "arn:aws" not in failure["detail"]


def test_a_business_refusal_logs_no_exception_text(config, monkeypatch, capsys):
    class Refusing(FakeDataApi):
        def execute_statement(self, **kwargs):
            if "FROM confirm_booking" in kwargs["sql"]:
                raise RuntimeError("ERROR: hold_expired; SELECT secret_column FROM role_x")
            return super().execute_statement(**kwargs)

    api = Refusing({
        "FROM traveler_identity_bindings": [{"binding_id": "b"}], **BOOKED_PARTY, **SAVED_BUDGET,
    })
    monkeypatch.setattr(holds, "RDS", api)

    result = holds.lambda_handler(_booking_args(), _context("MeridianHolds___confirm_booking"))

    assert result == {"error": "hold_expired"}
    out = capsys.readouterr().out
    assert "secret_column" not in out and "role_x" not in out
    assert not any("error_type" in json.loads(line) for line in out.splitlines())


def test_unknown_tool_is_refused(config, monkeypatch):
    monkeypatch.setattr(holds, "RDS", FakeDataApi({}))
    with pytest.raises(ValueError):
        holds.lambda_handler({}, _context("MeridianHolds___delete_everything"))


def test_fingerprint_matches_the_backend_canonical_form():
    terms = holds.normalize_terms("cty-002 ", " 7  Nights", 2, Decimal("2500.00"))
    assert terms == {
        "package_id": "cty-002",
        "duration": "7 nights",
        "quantity": 2,
        "unit_price": "2500.00",
        "total_amount": "5000.00",
    }
    from backend.agents.phase_05_workflow.hold_intent import fingerprint_terms, normalize_hold_terms

    backend_terms = normalize_hold_terms("cty-002 ", " 7  Nights", 2, Decimal("2500.00"))
    assert holds.fingerprint(terms) == fingerprint_terms(backend_terms)


def _booking_args():
    return {
        "travelerId": "trv_meridian_demo",
        "bookingId": "HLD-1",
        "totalCents": 500000,
        "travelerConfirmed": True,
        "budgetCeilingCents": 700000,
        "journeyRef": "concierge:conv-1",
    }


BOOKING_RECEIPT = [{
    "status": "confirmed",
    "created_at": "2026-09-10 12:00:00+00",
    "confirmed_at": "2026-09-10 13:00:00+00",
    "hold_expires_at": "2026-09-11 00:00:00+00",
    "total_amount": "5000.00",
    "package_id": "CTY-002",
    "duration": "7 nights",
    "travelers_count": 2,
    "observed_at": "2026-09-10 13:00:01+00",
}]


@pytest.mark.parametrize(("tool", "args", "code"), [
    ("create_courtesy_hold", _hold_args, "hold_outcome_unknown"),
    ("confirm_booking", _booking_args, "booking_outcome_unknown"),
])
def test_a_lost_commit_acknowledgement_does_not_claim_a_rollback(
    config, monkeypatch, tool, args, code
):
    class LostCommitReply(FakeDataApi):
        def commit_transaction(self, **kwargs):
            super().commit_transaction(**kwargs)
            raise TimeoutError("The server committed before the reply was lost")

    api = LostCommitReply({
        "FROM traveler_identity_bindings": [{"binding_id": "bind_1"}],
        **CATALOG_PRICE, **BOOKED_PARTY, **SAVED_BUDGET,
        "FROM journey_threads": [{"journey_id": "jrn_1"}],
        "FROM create_courtesy_hold": [{"booking_id": "HLD-1", "replayed": False}],
        "FROM confirm_booking": [{"booking_id": "HLD-1", "replayed": False}],
        "FROM bookings": BOOKING_RECEIPT if tool == "confirm_booking" else RECEIPT,
    })
    monkeypatch.setattr(holds, "RDS", api)
    result = holds.lambda_handler(args(), _context(f"MeridianHolds___{tool}"))
    assert "commit" in api.tx
    assert result == {"error": code}


class DropsOnce(FakeDataApi):
    """Fails the first call of one kind (a SQL marker, "begin" or "commit") with ``error``.

    A request that never arrived is not recorded; one that ran is recorded before it fails.
    """

    def __init__(self, rows_by_marker, *, where, error, arrived=False):
        super().__init__(rows_by_marker)
        self.where, self.error, self.arrived, self.dropped = where, error, arrived, False

    def _drop(self, kind):
        if kind == self.where and not self.dropped:
            self.dropped = True
            raise self.error

    def begin_transaction(self, **kwargs):
        self._drop("begin")
        return super().begin_transaction(**kwargs)

    def commit_transaction(self, **kwargs):
        self._drop("commit")
        return super().commit_transaction(**kwargs)

    def execute_statement(self, **kwargs):
        if self.where.startswith("FROM ") and self.where in kwargs["sql"] and not self.dropped:
            if self.arrived:
                super().execute_statement(**kwargs)
            self._drop(self.where)
        return super().execute_statement(**kwargs)


HOLD_ROWS = {
    **CATALOG_PRICE,
    **SAVED_BUDGET,
    "FROM traveler_identity_bindings": [{"binding_id": "bind_1"}],
    "FROM journey_threads": [{"journey_id": "jrn_1"}],
    "FROM create_courtesy_hold": [{"booking_id": "HLD-1", "status": "held", "replayed": False}],
    "FROM bookings": RECEIPT,
}


@pytest.fixture
def no_sleep(monkeypatch):
    monkeypatch.setattr(holds.time, "sleep", lambda _seconds: None)


@pytest.mark.parametrize("where", ["begin", "FROM create_courtesy_hold", "commit"])
def test_a_call_that_never_reached_the_data_api_is_sent_again_and_holds_once(
    config, monkeypatch, no_sleep, where
):
    """A TLS session that ended before the request went out ran nothing, inside or outside."""
    from tests.test_data_api_call_retry import tls_eof
    api = DropsOnce(HOLD_ROWS, where=where, error=tls_eof())
    monkeypatch.setattr(holds, "RDS", api)
    result = holds.lambda_handler(_hold_args(), _context("MeridianHolds___create_courtesy_hold"))
    assert api.dropped
    assert result["hold"]["bookingId"] == "HLD-1"
    assert api.tx == ["begin", "commit"]
    assert api.statements.count(holds.HOLD_SQL) == 1


def test_a_hold_statement_that_may_have_run_is_not_sent_again(config, monkeypatch, no_sleep):
    """A broken TLS record in the reply can follow a statement that ran: it rolls back instead."""
    from tests.test_data_api_call_retry import tls_broken_record
    api = DropsOnce(HOLD_ROWS, where="FROM create_courtesy_hold", error=tls_broken_record(),
                    arrived=True)
    monkeypatch.setattr(holds, "RDS", api)
    result = holds.lambda_handler(_hold_args(), _context("MeridianHolds___create_courtesy_hold"))
    assert result == {"error": "hold_failed"}
    assert api.statements.count(holds.HOLD_SQL) == 1
    assert api.tx == ["begin", "rollback"]


def test_confirm_booking_sets_scope_steps_down_and_returns_the_confirmed_row(config, monkeypatch):
    api = FakeDataApi({
        "FROM traveler_identity_bindings": [{"binding_id": "bind_1"}],
        **BOOKED_PARTY,
        **SAVED_BUDGET,
        "FROM confirm_booking": [{
            "booking_id": "HLD-1", "status": "confirmed", "replayed": False,
            "confirmed_at": "2026-09-10 13:00:00+00",
            "hold_expires_at": "2026-09-11 00:00:00+00", "total_amount": "5000.00",
        }],
        "FROM bookings b": BOOKING_RECEIPT,
    })
    monkeypatch.setattr(holds, "RDS", api)
    result = holds.lambda_handler(_booking_args(), _context("MeridianHolds___confirm_booking"))
    booking = result["booking"]
    assert booking["bookingId"] == "HLD-1"
    assert booking["status"] == "confirmed"
    assert booking["replayed"] is False
    assert booking["confirmedAt"] == "2026-09-10 13:00:00+00"
    assert booking["expiresAt"] == "2026-09-11 00:00:00+00"
    assert booking["totalAmount"] == "5000.00"
    assert booking["packageId"] == "CTY-002" and booking["travelers"] == 2
    assert result["governance"]["decision"] == "allow"
    assert "Confirmed booking HLD-1" in result["summary"]
    joined = "\n".join(api.statements)
    assert joined.index("traveler_access_audit") < joined.index("SET LOCAL ROLE meridian_app")
    assert joined.index("SET LOCAL ROLE meridian_app") < joined.index("FROM confirm_booking")
    assert joined.index("FROM confirm_booking") < joined.index("FROM bookings b")
    assert api.tx == ["begin", "commit"]
    params = api.parameters[api.statements.index(holds.CONFIRM_SQL)]
    assert params == {"booking_id": "HLD-1", "traveler": "trv_meridian_demo", "total": "5000.00"}


def test_a_confirmation_receipt_is_observed_no_earlier_than_the_confirmation(
    config, monkeypatch
):
    """confirm_booking stamps confirmed_at with clock_timestamp(), after the transaction began."""
    api = FakeDataApi({
        "FROM traveler_identity_bindings": [{"binding_id": "bind_1"}],
        **BOOKED_PARTY,
        **SAVED_BUDGET,
        "FROM confirm_booking": [{"booking_id": "HLD-1", "status": "confirmed", "replayed": False}],
        "FROM bookings b": BOOKING_RECEIPT,
    })
    monkeypatch.setattr(holds, "RDS", api)
    holds.lambda_handler(_booking_args(), _context("MeridianHolds___confirm_booking"))
    [(receipt, _)] = _executed(api, "FROM bookings b LEFT JOIN booking_lines")
    assert "statement_timestamp()::TEXT AS observed_at" in receipt
    assert "CURRENT_TIMESTAMP" not in receipt


def test_confirm_booking_replays_an_already_confirmed_booking(config, monkeypatch):
    api = FakeDataApi({
        "FROM traveler_identity_bindings": [{"binding_id": "bind_1"}],
        **BOOKED_PARTY,
        **SAVED_BUDGET,
        "FROM confirm_booking": [{
            "booking_id": "HLD-1", "status": "confirmed", "replayed": True,
            "confirmed_at": "2026-09-10 13:00:00+00",
            "hold_expires_at": "2026-09-11 00:00:00+00", "total_amount": "5000.00",
        }],
        "FROM bookings b": BOOKING_RECEIPT,
    })
    monkeypatch.setattr(holds, "RDS", api)
    result = holds.lambda_handler(_booking_args(), _context("MeridianHolds___confirm_booking"))
    assert result["booking"]["replayed"] is True
    assert result["summary"].startswith("Already confirmed booking HLD-1")


def test_confirm_booking_reports_business_errors_by_name(config, monkeypatch):
    class Failing(FakeDataApi):
        def execute_statement(self, **kwargs):
            if "FROM confirm_booking" in kwargs["sql"]:
                raise RuntimeError("ERROR: hold_expired")
            return super().execute_statement(**kwargs)

    api = Failing({
        "FROM traveler_identity_bindings": [{"binding_id": "b"}], **BOOKED_PARTY, **SAVED_BUDGET,
    })
    monkeypatch.setattr(holds, "RDS", api)
    result = holds.lambda_handler(_booking_args(), _context("MeridianHolds___confirm_booking"))
    assert result == {"error": "hold_expired"}
    assert api.tx == ["begin", "rollback"]


def test_confirm_booking_refuses_when_the_workload_has_no_grant(config, monkeypatch):
    api = FakeDataApi({"FROM traveler_identity_bindings": []})
    monkeypatch.setattr(holds, "RDS", api)
    result = holds.lambda_handler(_booking_args(), _context("MeridianHolds___confirm_booking"))
    assert result["error"] == "traveler_not_authorized"
    assert api.tx == ["begin", "rollback"]
    assert not any("confirm_booking" in s for s in api.statements)


class RequestLedgerApi(FakeDataApi):
    """Answers the hold_requests lookup by request id, like the table does."""

    def __init__(self, ledger, rows_by_marker):
        super().__init__(rows_by_marker)
        self.ledger = ledger

    def execute_statement(self, **kwargs):
        if "FROM hold_requests hr" in kwargs["sql"]:
            self.statements.append(kwargs["sql"])
            params = {p["name"]: next(iter(p["value"].values())) for p in kwargs["parameters"]}
            self.parameters.append(params)
            rows = self.ledger.get(params["request_id"], [])
            return {"formattedRecords": json.dumps(rows)}
        return super().execute_statement(**kwargs)


HOLD_ROW = {
    "FROM create_courtesy_hold": [{
        "booking_id": "HLD-NEW", "status": "held", "replayed": False,
        "seats_available": 4, "seats_reserved": 2, "seats_remaining": 2,
    }],
    "FROM bookings": RECEIPT,
}


def _default_request_id():
    key = "concierge:conv-1|cty-002|7 nights|2"
    return "hrq_" + hashlib.sha256(key.encode()).hexdigest()[:12]


def _next_id(previous, booking_id):
    return "hrq_" + hashlib.sha256(f"{previous}|{booking_id}".encode()).hexdigest()[:12]


def _ledger_api(ledger):
    return RequestLedgerApi(ledger, {
        **CATALOG_PRICE,
        **SAVED_BUDGET,
        "FROM traveler_identity_bindings": [{"binding_id": "bind_1"}],
        "FROM journey_threads": [{"journey_id": "jrn_1"}],
        **HOLD_ROW,
    })


def _requested_id(api):
    return api.parameters[api.statements.index(holds.HOLD_SQL)]["request_id"]


def _hold(api, monkeypatch, args=None):
    monkeypatch.setattr(holds, "RDS", api)
    return holds.lambda_handler(
        args or _hold_args(), _context("MeridianHolds___create_courtesy_hold")
    )


def test_action_audit_is_written_before_commit_and_linked_to_the_receipt(config, monkeypatch):
    class CheckingCommit(FakeDataApi):
        def commit_transaction(self, **kwargs):
            assert any("INSERT INTO booking_action_audit" in sql for sql in self.statements)
            return super().commit_transaction(**kwargs)

    api = CheckingCommit(_ledger_api({}).rows_by_marker)
    result = _hold(api, monkeypatch)
    assert result["governance"]["action_audit_id"]
    index = next(i for i, sql in enumerate(api.statements)
                 if "INSERT INTO booking_action_audit" in sql)
    assert api.parameters[index]["booking_id"] == result["hold"]["bookingId"]
    assert api.parameters[index]["access_audit_id"] == result["governance"]["access_audit_id"]


def test_a_failed_action_audit_rolls_back_the_booking(config, monkeypatch):
    class BrokenAudit(FakeDataApi):
        def execute_statement(self, **kwargs):
            if "INSERT INTO booking_action_audit" in kwargs["sql"]:
                raise RuntimeError("audit unavailable")
            return super().execute_statement(**kwargs)

    api = BrokenAudit(_ledger_api({}).rows_by_marker)
    result = _hold(api, monkeypatch)
    assert result == {"error": "hold_failed"}
    assert api.tx == ["begin", "rollback"]


@pytest.mark.parametrize(
    "stale",
    [
        {"status": "held", "lapsed": True},
        {"status": "released", "lapsed": False},
        {"status": "expired", "lapsed": True},
    ],
)
def test_holding_again_after_the_old_hold_lapsed_takes_a_new_request(
    config, monkeypatch, stale
):
    first = _default_request_id()
    api = _ledger_api({first: [{"booking_id": "HLD-OLD", **stale}]})
    result = _hold(api, monkeypatch)
    assert _requested_id(api) == _next_id(first, "HLD-OLD")
    assert result["hold"]["holdRequestId"] == _next_id(first, "HLD-OLD")
    assert result["hold"]["replayed"] is False
    lookup_params = api.parameters[api.statements.index(holds.HOLD_REQUEST_SQL)]
    assert lookup_params["journey"] == "jrn_1"


def test_the_next_request_follows_every_dead_request_in_the_chain(config, monkeypatch):
    first = _default_request_id()
    second = _next_id(first, "HLD-1")
    third = _next_id(second, "HLD-2")
    api = _ledger_api({
        first: [{"booking_id": "HLD-1", "status": "held", "lapsed": True}],
        second: [{"booking_id": "HLD-2", "status": "released", "lapsed": False}],
    })
    _hold(api, monkeypatch)
    assert _requested_id(api) == third


def test_a_chain_of_dead_requests_has_a_limit(config, monkeypatch):
    class EveryRequestDead(RequestLedgerApi):
        def execute_statement(self, **kwargs):
            if kwargs["sql"] == holds.HOLD_REQUEST_SQL:
                self.statements.append(kwargs["sql"])
                self.parameters.append({})
                dead = [{"booking_id": "HLD-X", "status": "released", "lapsed": False}]
                return {"formattedRecords": json.dumps(dead)}
            return super().execute_statement(**kwargs)

    api = EveryRequestDead({}, _ledger_api({}).rows_by_marker)
    result = _hold(api, monkeypatch)
    assert result == {"error": "hold_failed"}
    assert api.tx == ["begin", "rollback"]
    assert api.statements.count(holds.HOLD_REQUEST_SQL) == holds.MAX_REQUEST_CHAIN


def test_a_live_default_request_still_replays(config, monkeypatch):
    first = _default_request_id()
    api = _ledger_api({first: [{"booking_id": "HLD-1", "status": "held", "lapsed": False}]})
    _hold(api, monkeypatch)
    assert _requested_id(api) == first


def test_a_confirmed_default_request_still_replays(config, monkeypatch):
    first = _default_request_id()
    api = _ledger_api({first: [{"booking_id": "HLD-1", "status": "confirmed", "lapsed": True}]})
    _hold(api, monkeypatch)
    assert _requested_id(api) == first


def test_an_explicit_request_id_is_never_advanced(config, monkeypatch):
    api = _ledger_api({"hrq_mine": [{"booking_id": "HLD-1", "status": "held", "lapsed": True}]})
    args = {**_hold_args(), "holdRequestId": "hrq_mine", "bookingId": "HLD-1"}
    result = _hold(api, monkeypatch, args)
    assert _requested_id(api) == "hrq_mine"
    assert result["hold"]["holdRequestId"] == "hrq_mine"
    assert holds.HOLD_REQUEST_SQL not in api.statements, "no chain walk"


def test_the_request_lookup_runs_under_the_journey_lock_and_the_traveler_scope(
    config, monkeypatch
):
    api = _ledger_api({})
    _hold(api, monkeypatch)
    joined = "\n".join(api.statements)
    assert joined.index("pg_advisory_xact_lock") < joined.index("FROM hold_requests")
    assert joined.index("SET LOCAL ROLE") < joined.index("FROM hold_requests")
    assert joined.index("FROM hold_requests") < joined.index("FROM create_courtesy_hold")


def test_the_request_lookup_judges_expiry_after_waiting_for_the_journey_lock(
    config, monkeypatch
):
    """CURRENT_TIMESTAMP is the transaction's start, before the lock wait.

    A hold that lapsed during the wait would replay, and its receipt (read on the statement
    clock) would report it expired instead of taking a new request.
    """
    api = _ledger_api({})
    _hold(api, monkeypatch)
    [(lookup, _)] = _executed(api, "FROM hold_requests hr JOIN bookings")
    assert "(b.hold_expires_at <= statement_timestamp()) AS lapsed" in lookup
    assert "CURRENT_TIMESTAMP" not in lookup


def test_a_replayed_hold_past_its_expiry_reports_expired(config, monkeypatch):
    api = _ledger_api({})
    api.rows_by_marker["FROM create_courtesy_hold"] = [{
        "booking_id": "HLD-CHK", "status": "held", "replayed": True,
        "seats_available": None, "seats_reserved": None, "seats_remaining": None,
    }]
    api.rows_by_marker["FROM bookings"] = [{**RECEIPT[0], "lapsed": True}]
    args = {**_hold_args(), "holdRequestId": "hrq_mine"}
    result = _hold(api, monkeypatch, args)
    assert result["hold"]["replayed"] is True
    assert result["hold"]["status"] == "expired"


def test_a_replayed_hold_within_its_expiry_stays_held(config, monkeypatch):
    api = _ledger_api({})
    api.rows_by_marker["FROM create_courtesy_hold"] = [{
        "booking_id": "HLD-CHK", "status": "held", "replayed": True,
        "seats_available": None, "seats_reserved": None, "seats_remaining": None,
    }]
    api.rows_by_marker["FROM bookings"] = [{**RECEIPT[0], "lapsed": False}]
    result = _hold(api, monkeypatch, {**_hold_args(), "holdRequestId": "hrq_mine"})
    assert result["hold"]["status"] == "held"


def _template_hold_tools() -> list[dict]:
    template = json.loads(
        (TARGET.parents[1] / "agentcore.template.json").read_text(encoding="utf-8")
    )
    targets = template["agentCoreGateways"][0]["targets"]
    return next(t for t in targets if t["name"] == "MeridianHolds")["toolDefinitions"]


def test_the_template_and_the_tool_schema_file_define_the_same_tools():
    schema_file = json.loads((TARGET / "tool-schema.json").read_text(encoding="utf-8"))
    assert _template_hold_tools() == schema_file


@pytest.mark.parametrize("tools_source", ["template", "file"])
def test_hold_numeric_arguments_reject_zero_and_negative_values(tools_source):
    if tools_source == "template":
        tools = _template_hold_tools()
    else:
        tools = json.loads((TARGET / "tool-schema.json").read_text(encoding="utf-8"))
    hold = next(t for t in tools if t["name"] == "create_courtesy_hold")
    properties = hold["inputSchema"]["properties"]
    for name in ("unitPriceCents", "totalCents", "holdMinutes", "travelers"):
        assert properties[name]["minimum"] == 1, name


def _authorized_api(**extra):
    return FakeDataApi({
        "FROM traveler_identity_bindings": [{"binding_id": "bind_1"}],
        "FROM journey_threads": [{"journey_id": "jrn_1"}],
        **extra,
    })


@pytest.mark.parametrize(
    ("overrides", "error"),
    [
        ({"unitPriceCents": 100, "totalCents": 200}, "hold_price_mismatch"),
        ({"unitPriceCents": 250001, "totalCents": 500002}, "hold_price_mismatch"),
        ({"totalCents": 100}, "hold_total_mismatch"),
        ({"totalCents": 500001}, "hold_total_mismatch"),
    ],
)
def test_hold_refuses_terms_that_do_not_match_the_catalog(config, monkeypatch, overrides, error):
    api = _authorized_api(**CATALOG_PRICE, **SAVED_BUDGET)
    monkeypatch.setattr(holds, "RDS", api)
    args = {**_hold_args(), **overrides}
    result = holds.lambda_handler(args, _context("MeridianHolds___create_courtesy_hold"))
    assert result == {"error": error}
    assert api.tx == ["begin", "rollback"]
    assert not any("FROM create_courtesy_hold" in s for s in api.statements)


@pytest.mark.parametrize(
    ("overrides", "error"),
    [
        ({"holdMinutes": 100000}, "invalid_hold_minutes"),
        ({"holdMinutes": 721}, "invalid_hold_minutes"),
        ({"holdMinutes": 0}, "invalid_hold_minutes"),
        ({"holdMinutes": -5}, "invalid_hold_minutes"),
        ({"holdMinutes": "soon"}, "invalid_hold_minutes"),
        ({"travelers": 7, "totalCents": 1750000}, "invalid_hold_quantity"),
        ({"travelers": 0, "totalCents": 0}, "invalid_hold_quantity"),
        ({"travelers": -1, "totalCents": -250000}, "invalid_hold_quantity"),
    ],
)
def test_a_hold_outside_the_cedar_limits_is_refused_before_any_transaction(
    config, monkeypatch, overrides, error
):
    api = _authorized_api(**CATALOG_PRICE, **SAVED_BUDGET)
    monkeypatch.setattr(holds, "RDS", api)
    args = {**_hold_args(), "budgetCeilingCents": 9_000_000, **overrides}
    result = holds.lambda_handler(args, _context("MeridianHolds___create_courtesy_hold"))
    assert result == {"error": error}
    assert api.tx == [] and api.statements == []


@pytest.mark.parametrize(("minutes", "travelers"), [(1, 1), (720, 6)])
def test_the_limits_themselves_are_allowed(config, monkeypatch, minutes, travelers):
    api = _authorized_api(**CATALOG_PRICE, **SAVED_BUDGET)
    monkeypatch.setattr(holds, "RDS", api)
    args = {**_hold_args(), "holdMinutes": minutes, "travelers": travelers,
            "totalCents": 250000 * travelers, "budgetCeilingCents": 9_000_000}
    holds.lambda_handler(args, _context("MeridianHolds___create_courtesy_hold"))
    assert api.tx[0] == "begin"


def test_the_lambda_limits_are_the_ones_the_cedar_policy_states():
    template = json.loads(
        (TARGET.parents[1] / "agentcore.template.json").read_text(encoding="utf-8"))
    statements = [
        policy["statement"] for policy in _walk_policies(template)
        if policy.get("name") == "meridian_hold_governance"
    ]
    assert len(statements) == 1
    assert f"holdMinutes <= {holds.MAX_HOLD_MINUTES}" in statements[0]
    assert f"travelers <= {holds.MAX_HOLD_TRAVELERS}" in statements[0]


def _walk_policies(node):
    if isinstance(node, dict):
        if "statement" in node:
            yield node
        for value in node.values():
            yield from _walk_policies(value)
    elif isinstance(node, list):
        for value in node:
            yield from _walk_policies(value)


def test_hold_reads_the_catalog_price_before_stepping_down_from_the_workload_role(
    config, monkeypatch
):
    api = _authorized_api(**CATALOG_PRICE, **SAVED_BUDGET)
    monkeypatch.setattr(holds, "RDS", api)
    holds.lambda_handler(_hold_args(), _context("MeridianHolds___create_courtesy_hold"))
    joined = "\n".join(api.statements)
    assert joined.index("traveler_access_audit") < joined.index("FROM trip_packages")
    assert joined.index("FROM trip_packages") < joined.index("SET LOCAL ROLE")
    price_params = api.parameters[api.statements.index(holds.PRICE_SQL)]
    assert price_params == {"package_id": "CTY-002"}


def test_hold_refuses_an_unknown_package_before_booking(config, monkeypatch):
    api = _authorized_api(**{"FROM trip_packages": []})
    monkeypatch.setattr(holds, "RDS", api)
    result = holds.lambda_handler(_hold_args(), _context("MeridianHolds___create_courtesy_hold"))
    assert result == {"error": "invalid_package_inventory"}
    assert api.tx == ["begin", "rollback"]


def test_a_price_mismatch_is_not_revealed_to_an_unauthorized_caller(config, monkeypatch):
    api = FakeDataApi({"FROM traveler_identity_bindings": [], **CATALOG_PRICE})
    monkeypatch.setattr(holds, "RDS", api)
    args = {**_hold_args(), "unitPriceCents": 1, "totalCents": 2}
    result = holds.lambda_handler(args, _context("MeridianHolds___create_courtesy_hold"))
    assert result["error"] == "traveler_not_authorized"
    assert not any("FROM trip_packages" in s for s in api.statements)


# -------------------------------------------------- saved budget, enforced at the target


def _saved_cap(value):
    return {"FROM traveler_preferences": [
        {"preference_key": "budget_cap", "preference_value": value},
    ]}


@pytest.mark.parametrize("claimed_ceiling", [500000, 9_999_999_00])
def test_a_hold_above_the_saved_budget_is_refused_whatever_ceiling_the_caller_sends(
    config, monkeypatch, claimed_ceiling
):
    api = _authorized_api(**CATALOG_PRICE, **_saved_cap("Max $2,000 per person"), **HOLD_ROW)
    monkeypatch.setattr(holds, "RDS", api)
    args = {**_hold_args(), "budgetCeilingCents": claimed_ceiling}
    result = holds.lambda_handler(args, _context("MeridianHolds___create_courtesy_hold"))
    assert result == {"error": "budget_ceiling_exceeded"}
    assert api.tx == ["begin", "rollback"]
    assert not any("FROM create_courtesy_hold" in s for s in api.statements)
    joined = "\n".join(api.statements)
    assert joined.index("SET LOCAL ROLE meridian_app") < joined.index("FROM traveler_preferences")
    assert api.parameters[api.statements.index(holds.PREFERENCES_SQL)] == {
        "traveler": "trv_meridian_demo"
    }


def test_the_saved_preferences_sort_a_null_confidence_last():
    assert "ORDER BY confidence DESC NULLS LAST, last_seen_at DESC" in holds.PREFERENCES_SQL


def test_a_hold_within_the_saved_budget_for_the_party_runs(config, monkeypatch):
    api = _authorized_api(**CATALOG_PRICE, **_saved_cap("$2.5k per person"), **HOLD_ROW)
    monkeypatch.setattr(holds, "RDS", api)
    result = holds.lambda_handler(_hold_args(), _context("MeridianHolds___create_courtesy_hold"))
    assert result["hold"]["bookingId"] == "HLD-NEW"


def test_without_a_saved_budget_the_whole_trip_default_applies(config, monkeypatch):
    api = _authorized_api(**CATALOG_PRICE, **HOLD_ROW)
    monkeypatch.setattr(holds, "RDS", api)
    monkeypatch.delenv(holds.DEFAULT_BUDGET_ENV, raising=False)
    refused = holds.lambda_handler(_hold_args(), _context("MeridianHolds___create_courtesy_hold"))
    assert refused == {"error": "budget_ceiling_exceeded"}, "$5,000 is over the $4,000 default"
    monkeypatch.setenv(holds.DEFAULT_BUDGET_ENV, "500000")
    held = holds.lambda_handler(_hold_args(), _context("MeridianHolds___create_courtesy_hold"))
    assert held["hold"]["bookingId"] == "HLD-NEW"


def test_a_confirmation_above_the_saved_budget_for_the_booked_party_is_refused(
    config, monkeypatch
):
    api = FakeDataApi({
        "FROM traveler_identity_bindings": [{"binding_id": "bind_1"}],
        **BOOKED_PARTY, **_saved_cap("$2,000 per person"),
    })
    monkeypatch.setattr(holds, "RDS", api)
    args = {**_booking_args(), "budgetCeilingCents": 9_999_999_00}
    result = holds.lambda_handler(args, _context("MeridianHolds___confirm_booking"))
    assert result == {"error": "budget_ceiling_exceeded"}
    assert not any("FROM confirm_booking" in s for s in api.statements)
    assert api.parameters[api.statements.index(holds.BOOKED_PARTY_SQL)] == {
        "b": "HLD-1", "t": "trv_meridian_demo"
    }


def test_an_already_confirmed_booking_replays_even_after_the_budget_was_lowered(
    config, monkeypatch
):
    api = FakeDataApi({
        "FROM traveler_identity_bindings": [{"binding_id": "bind_1"}],
        "FROM booking_lines bl": [{"travelers_count": 2, "status": "confirmed"}],
        **_saved_cap("$100 per person"),
        "FROM confirm_booking": [{
            "booking_id": "HLD-1", "status": "confirmed", "replayed": True,
            "confirmed_at": "2026-09-10 13:00:00+00",
            "hold_expires_at": "2026-09-11 00:00:00+00", "total_amount": "5000.00",
        }],
        "FROM bookings b": BOOKING_RECEIPT,
    })
    monkeypatch.setattr(holds, "RDS", api)
    result = holds.lambda_handler(_booking_args(), _context("MeridianHolds___confirm_booking"))
    assert result["booking"]["replayed"] is True
    assert not any("FROM traveler_preferences" in s for s in api.statements)


def test_confirming_a_booking_this_traveler_does_not_hold_is_refused_by_name(config, monkeypatch):
    api = FakeDataApi({"FROM traveler_identity_bindings": [{"binding_id": "bind_1"}]})
    monkeypatch.setattr(holds, "RDS", api)
    result = holds.lambda_handler(_booking_args(), _context("MeridianHolds___confirm_booking"))
    assert result == {"error": "booking_not_found"}
    assert not any("FROM confirm_booking" in s for s in api.statements)


FACT_SETS = [
    [],
    [{"key": "budget_cap", "value": "$3,200"}],
    [{"key": "per_person_range", "value": "Prefers $2k-3.5k per person"},
     {"key": "budget_cap", "value": "$3,200"}],
    [{"key": "per_person_range", "value": "Prefers $2k-3.5k per person"}],
    [{"key": "Budget", "value": "around 1.5k"}],
    [{"key": "budget_range", "value": "$90 to $2,750.50"}],
    [{"key": "budget_cap", "value": "no limit"}, {"key": "budget", "value": "$4,000"}],
    [{"key": "budget_cap", "value": "$3,000"}, {"key": "budget_cap", "value": "$1,000"}],
    [{"key": "home_airport", "value": "JFK"}],
]


@pytest.mark.parametrize("facts", FACT_SETS)
@pytest.mark.parametrize("travelers", [1, 2, 5])
def test_the_target_derives_the_ceiling_exactly_as_the_backend_does(
    monkeypatch, facts, travelers
):
    from backend.agents.budget import budget_ceiling_from_facts

    monkeypatch.delenv(holds.DEFAULT_BUDGET_ENV, raising=False)
    assert holds.saved_ceiling_cents(facts, travelers) == budget_ceiling_from_facts(
        facts, travelers
    )
    monkeypatch.setenv(holds.DEFAULT_BUDGET_ENV, "123400")
    assert holds.saved_ceiling_cents(facts, travelers) == budget_ceiling_from_facts(
        facts, travelers
    )


# ------------------------------------- reconcile a committed request before price checks


def _saved_request(price_cents=250000, quantity=2):
    terms = holds.normalize_terms("CTY-002", "7 nights", quantity, Decimal(price_cents) / 100)
    return {"SELECT fingerprint FROM hold_requests": [{"fingerprint": holds.fingerprint(terms)}]}


REPLAY_ROW = {
    "FROM create_courtesy_hold": [{
        "booking_id": "HLD-SAVED", "status": "held", "replayed": True,
        "seats_available": None, "seats_reserved": None, "seats_remaining": None,
    }],
    "FROM bookings": RECEIPT,
}


def test_a_retry_of_a_committed_hold_replays_after_the_catalog_price_changed(
    config, monkeypatch
):
    """The response to the first call was lost; the price moved before the retry."""
    api = _authorized_api(
        **{"FROM trip_packages": [{"unit_price_cents": 260000}]},
        **_saved_cap("$100 per person"),
        **_saved_request(),
        **REPLAY_ROW,
    )
    monkeypatch.setattr(holds, "RDS", api)
    args = {**_hold_args(), "holdRequestId": "hrq_saved", "bookingId": "HLD-SAVED"}
    result = holds.lambda_handler(args, _context("MeridianHolds___create_courtesy_hold"))
    assert result["hold"]["replayed"] is True
    assert result["hold"]["bookingId"] == "HLD-SAVED"
    assert result["hold"]["holdRequestId"] == "hrq_saved"
    assert result["hold"]["expiresAt"] == RECEIPT[0]["hold_expires_at"], "the original expiry"
    assert api.tx == ["begin", "commit"]
    lookup = api.parameters[api.statements.index(holds.REQUEST_FINGERPRINT_SQL)]
    assert lookup == {"journey": "jrn_1", "request_id": "hrq_saved"}
    assert not any("FROM traveler_preferences" in s for s in api.statements)


def test_altered_terms_under_a_saved_request_id_are_still_checked_and_refused(
    config, monkeypatch
):
    api = _authorized_api(
        **{"FROM trip_packages": [{"unit_price_cents": 260000}]},
        **SAVED_BUDGET,
        **_saved_request(quantity=1),
        **REPLAY_ROW,
    )
    monkeypatch.setattr(holds, "RDS", api)
    args = {**_hold_args(), "holdRequestId": "hrq_saved", "bookingId": "HLD-SAVED"}
    result = holds.lambda_handler(args, _context("MeridianHolds___create_courtesy_hold"))
    assert result == {"error": "hold_price_mismatch"}
    assert not any("FROM create_courtesy_hold" in s for s in api.statements)


def test_a_new_request_at_a_stale_price_is_still_refused(config, monkeypatch):
    api = _authorized_api(
        **{"FROM trip_packages": [{"unit_price_cents": 260000}]}, **SAVED_BUDGET, **HOLD_ROW
    )
    monkeypatch.setattr(holds, "RDS", api)
    args = {**_hold_args(), "holdRequestId": "hrq_fresh", "bookingId": "HLD-FRESH"}
    result = holds.lambda_handler(args, _context("MeridianHolds___create_courtesy_hold"))
    assert result == {"error": "hold_price_mismatch"}


RELEASE = "MeridianHolds___release_hold"


def _release_args(**overrides):
    return {
        "travelerId": "trv_meridian_demo", "holdRequestId": "hrq_abc", "journeyId": "jrn_1",
        **overrides,
    }


def _release_api(status="held", owned=True, updated=True):
    return FakeDataApi({
        "FROM traveler_identity_bindings": [{"binding_id": "bind_1"}],
        "FROM hold_requests hr": [{"booking_id": "HLD-1", "status": status}] if owned else [],
        "FROM release_courtesy_hold": (
            [{"booking_id": "HLD-1", "replayed": False}] if updated else []),
    })


def _release(api, monkeypatch, args=None):
    monkeypatch.setattr(holds, "RDS", api)
    return holds.lambda_handler(args or _release_args(), _context(RELEASE))


def _executed(api, marker):
    return [
        (sql, params)
        for sql, params in zip(api.statements, api.parameters, strict=True)
        if marker in sql
    ]


def test_release_hold_gives_back_the_travelers_own_held_booking(config, monkeypatch):
    api = _release_api()
    result = _release(api, monkeypatch)
    assert result["release"] == {
        "bookingId": "HLD-1", "status": "released", "replayed": False,
        "holdRequestId": "hrq_abc", "journeyId": "jrn_1",
    }
    assert result["governance"]["decision"] == "allow"
    assert api.tx == ["begin", "commit"]
    order = [
        next(i for i, sql in enumerate(api.statements) if marker in sql)
        for marker in (
            "traveler_identity_bindings", "SET LOCAL ROLE meridian_app",
            "FROM hold_requests hr", "FROM release_courtesy_hold",
        )
    ]
    assert order == sorted(order), "grant check, step-down, ownership read, then the update"
    [(owned_sql, owned_params)] = _executed(api, "FROM hold_requests hr")
    assert "b.traveler_id = :traveler" in owned_sql
    assert owned_params == {
        "journey": "jrn_1", "request_id": "hrq_abc", "traveler": "trv_meridian_demo"
    }
    [(update_sql, update_params)] = _executed(api, "FROM release_courtesy_hold")
    assert "release_courtesy_hold" in update_sql
    assert update_params == owned_params
    assert "UPDATE bookings" not in "\n".join(api.statements)
    assert "SET LOCAL ROLE meridian_gateway" in api.statements


def test_release_hold_refuses_when_the_workload_has_no_grant(config, monkeypatch):
    api = FakeDataApi({"FROM traveler_identity_bindings": []})
    result = _release(api, monkeypatch)
    assert result["error"] == "traveler_not_authorized"
    assert result["governance"]["decision"] == "deny"
    assert result["governance"]["access_audit_id"].startswith("authz_")
    assert any("traveler_access_audit" in sql for sql in api.statements)
    assert api.tx == ["begin", "rollback"]
    assert not any("bookings" in sql for sql in api.statements)


def test_release_hold_reports_a_hold_the_traveler_does_not_have(config, monkeypatch):
    api = _release_api(owned=False)
    assert _release(api, monkeypatch) == {"error": "hold_not_found"}
    assert api.tx == ["begin", "rollback"]
    assert _executed(api, "FROM release_courtesy_hold") == []


def test_release_hold_replays_an_already_released_booking_without_writing(config, monkeypatch):
    api = _release_api(status="released")
    result = _release(api, monkeypatch)
    assert result["release"]["replayed"] is True
    assert _executed(api, "FROM release_courtesy_hold") == []


@pytest.mark.parametrize("status", ["confirmed", "expired", "pending"])
def test_release_hold_never_releases_a_booking_that_is_not_held(config, monkeypatch, status):
    api = _release_api(status=status)
    assert _release(api, monkeypatch) == {"error": "booking_not_held"}
    assert api.tx == ["begin", "rollback"]
    assert _executed(api, "FROM release_courtesy_hold") == []


def test_release_hold_reports_a_booking_that_stopped_being_held_before_the_update(
    config, monkeypatch
):
    api = _release_api(updated=False)
    assert _release(api, monkeypatch) == {"error": "booking_not_held"}
    assert api.tx == ["begin", "rollback"]


def test_the_release_tool_takes_exactly_the_traveler_and_the_hold_identity():
    tools = json.loads((TARGET / "tool-schema.json").read_text(encoding="utf-8"))
    schema = next(t for t in tools if t["name"] == "release_hold")["inputSchema"]
    assert set(schema["properties"]) == {
        "travelerId", "holdRequestId", "journeyId", "executionId",
        "verifiedSubject", "authorizationRef"}
    assert schema["required"] == ["travelerId", "holdRequestId", "journeyId"]
    assert schema["additionalProperties"] is False


def test_release_hold_reads_and_writes_only_after_the_travelers_scope_is_set(config, monkeypatch):
    api = _release_api()
    _release(api, monkeypatch)
    statements = list(zip(api.statements, api.parameters, strict=True))
    position = {
        marker: next(i for i, (sql, _) in enumerate(statements) if marker in sql)
        for marker in ("set_config('app.current_traveler_id'", "set_config('app.agent_type'",
                       "SET LOCAL ROLE", "FROM hold_requests hr", "FROM release_courtesy_hold")
    }
    scoped = position["set_config('app.current_traveler_id'"]
    assert statements[scoped][1] == {"traveler": "trv_meridian_demo"}
    assert scoped < position["SET LOCAL ROLE"] < position["FROM hold_requests hr"]
    assert position["set_config('app.agent_type'"] < position["FROM hold_requests hr"]
    assert position["FROM hold_requests hr"] < position["FROM release_courtesy_hold"]


def _fenced_release_api(lease=True, journey="jrn_1", **kwargs):
    api = _release_api(**kwargs)
    api.rows_by_marker["FROM journey_executions"] = (
        [{"execution_id": "exe_1", "journey_id": journey}] if lease else [])
    return api


def test_release_hold_with_a_valid_lease_claims_it_before_reading_or_writing(config, monkeypatch):
    api = _fenced_release_api()
    result = _release(api, monkeypatch, _release_args(executionId="exe_1"))
    assert result["release"]["status"] == "released"
    assert api.tx == ["begin", "commit"]
    [(claim_sql, claim_params)] = _executed(api, "FROM journey_executions")
    assert claim_sql.index("FOR UPDATE") < claim_sql.index("lease_expires_at > clock_timestamp()")
    assert claim_params == {"e": "exe_1"}
    order = ("FROM journey_executions", "FROM hold_requests hr", "FROM release_courtesy_hold")
    marks = [next(i for i, sql in enumerate(api.statements) if marker in sql) for marker in order]
    assert marks == sorted(marks), "the lease is claimed before the ownership read and the update"
    assert any(p == {"e": "exe_1"} and "app.execution_id" in s
               for s, p in zip(api.statements, api.parameters, strict=True))


def test_release_hold_refuses_a_lapsed_or_foreign_lease_and_updates_nothing(
    config, monkeypatch, capsys
):
    api = _fenced_release_api(lease=False)
    result = _release(api, monkeypatch, _release_args(executionId="exe_gone"))
    assert result == {"error": "execution_lease_lost"}
    assert api.tx == ["begin", "rollback"]
    assert _executed(api, "FROM hold_requests hr") == []
    assert _executed(api, "FROM release_courtesy_hold") == []
    assert not any("error_type" in line for line in capsys.readouterr().out.splitlines())


def test_release_hold_without_an_execution_id_checks_the_journeys_lease_and_claims_nothing(
    config, monkeypatch
):
    api = _fenced_release_api(lease=False)
    result = _release(api, monkeypatch)
    assert result["release"]["status"] == "released"
    [(lease_sql, lease_params)] = _executed(api, "FROM journey_executions")
    assert "status = 'running' AND lease_expires_at > clock_timestamp()" in lease_sql
    assert "FOR UPDATE" not in lease_sql and lease_params == {"j": "jrn_1"}
    assert not any("app.execution_id" in sql for sql in api.statements)
    order = ("FROM hold_requests hr", "pg_advisory_xact_lock(hashtextextended(:j, 1))",
             "FROM journey_executions", "FROM release_courtesy_hold")
    marks = [next(i for i, sql in enumerate(api.statements) if marker in sql) for marker in order]
    assert marks == sorted(marks), "the lease check follows the ownership read and precedes the update"


def test_release_hold_without_an_execution_id_is_refused_while_a_worker_holds_the_lease(
    config, monkeypatch
):
    api = _fenced_release_api()
    result = _release(api, monkeypatch)
    assert result == {"error": "execution_lease_held"}
    assert api.tx == ["begin", "rollback"]
    assert _executed(api, "FROM release_courtesy_hold") == []


def test_a_release_that_replays_is_not_refused_by_a_live_lease(config, monkeypatch):
    api = _fenced_release_api(status="released")
    result = _release(api, monkeypatch)
    assert result["release"]["replayed"] is True
    assert _executed(api, "FROM journey_executions") == []


def test_a_hold_that_is_not_the_travelers_stays_hold_not_found_whatever_the_lease(
    config, monkeypatch
):
    api = _fenced_release_api(owned=False)
    assert _release(api, monkeypatch) == {"error": "hold_not_found"}
    assert _executed(api, "FROM journey_executions") == []


def test_the_release_tool_offers_an_optional_execution_id():
    tools = json.loads((TARGET / "tool-schema.json").read_text(encoding="utf-8"))
    schema = next(t for t in tools if t["name"] == "release_hold")["inputSchema"]
    assert schema["properties"]["executionId"]["type"] == "string"
    assert "executionId" not in schema["required"]


def test_release_hold_refuses_a_live_lease_on_another_journey_and_updates_nothing(
    config, monkeypatch
):
    api = _fenced_release_api(journey="jrn_other")
    result = _release(api, monkeypatch, _release_args(executionId="exe_1"))
    assert result == {"error": "journey_not_owned"}
    assert api.tx == ["begin", "rollback"]
    assert _executed(api, "FROM hold_requests hr") == []
    assert _executed(api, "FROM release_courtesy_hold") == []


class _TransactionGone(FakeDataApi):
    """The Data API once a transaction has ended: a second rollback is refused, not ignored."""

    def __init__(self, rows_by_marker, failing_marker):
        super().__init__(rows_by_marker)
        self.failing_marker = failing_marker

    def execute_statement(self, **kwargs):
        if self.failing_marker in kwargs["sql"] and "transactionId" not in kwargs:
            raise ClientError(
                {"Error": {"Code": "StatementTimeoutException", "Message": "timed out"}},
                "ExecuteStatement",
            )
        return super().execute_statement(**kwargs)

    def rollback_transaction(self, **kwargs):
        super().rollback_transaction(**kwargs)
        if self.tx.count("rollback") > 1:
            raise ClientError(
                {"Error": {"Code": "BadRequestException", "Message": "Transaction is not found"}},
                "RollbackTransaction",
            )
        return {}


@pytest.mark.parametrize(("tool", "args", "code"), [
    ("create_courtesy_hold", _hold_args, "hold_failed"),
    ("confirm_booking", _booking_args, "booking_failed"),
    ("release_hold", _release_args, "release_failed"),
    ("loyalty_balance", lambda: {"travelerId": "trv_meridian_demo"}, holds.LOYALTY_FAILED),
])
def test_a_failed_deny_audit_answers_with_the_fixed_code_instead_of_crashing(
    config, monkeypatch, tool, args, code
):
    """The refusal path rolled back already; a failing deny-audit write must not raise twice."""
    api = _TransactionGone({"FROM traveler_identity_bindings": []}, "traveler_access_audit")
    monkeypatch.setattr(holds, "RDS", api)

    result = holds.lambda_handler(args(), _context(f"MeridianHolds___{tool}"))

    assert result == {"error": code}
    assert api.tx == ["begin", "rollback", "rollback"]



FACTS_EXPLICIT_THEN_SEEDED = [
    {"key": "budget_cap", "value": "$5,000"},
    {"key": "budget_cap", "value": "$3,200"},
]


def test_the_highest_confidence_fact_wins_when_two_rows_share_a_key(monkeypatch):
    from backend.agents.budget import (
        budget_ceiling_from_facts,
        budget_ceiling_per_traveler_cents,
    )

    monkeypatch.delenv(holds.DEFAULT_BUDGET_ENV, raising=False)
    assert budget_ceiling_per_traveler_cents(FACTS_EXPLICIT_THEN_SEEDED) == 500000
    assert budget_ceiling_from_facts(FACTS_EXPLICIT_THEN_SEEDED, 2) == 1_000_000
    assert holds.saved_ceiling_cents(FACTS_EXPLICIT_THEN_SEEDED, 2) == 1_000_000


def test_a_hold_uses_the_explicit_budget_over_the_seeded_one(config, monkeypatch):
    api = FakeDataApi({
        "FROM trip_packages": [{"unit_price_cents": 400000}],
        "FROM traveler_preferences": [
            {"preference_key": "budget_cap", "preference_value": "$5,000"},
            {"preference_key": "budget_cap", "preference_value": "$3,200"},
        ],
        "FROM traveler_identity_bindings": [{"binding_id": "bind_1"}],
        "FROM journey_threads": [{"journey_id": "jrn_1"}],
        "FROM create_courtesy_hold": [{
            "booking_id": "HLD-1", "status": "held", "replayed": False,
            "seats_available": 4, "seats_reserved": 2, "seats_remaining": 2,
        }],
        "FROM bookings": RECEIPT,
    })
    monkeypatch.setattr(holds, "RDS", api)
    args = {**_hold_args(), "unitPriceCents": 400000, "totalCents": 800000}
    result = holds.lambda_handler(args, _context("MeridianHolds___create_courtesy_hold"))
    assert result["hold"]["bookingId"] == "HLD-1"


ACCOUNT_ID = "123456789012"
ACCOUNT_ARN = f"arn:aws:sts::{ACCOUNT_ID}:assumed-role/MeridianHolds/session"


@pytest.fixture
def account_config(config, monkeypatch):
    monkeypatch.setattr(holds, "SUBJECT", ("aws_iam", "AROAEXAMPLE", ACCOUNT_ARN))


def _granted(**extra):
    return {"FROM traveler_identity_bindings": [{"binding_id": "bind_1"}], **extra}


def _run_tool(monkeypatch, tool, api, args):
    monkeypatch.setattr(holds, "RDS", api)
    return holds.lambda_handler(args, _context(f"MeridianHolds___{tool}"))


def _success_cases():
    hold_rows = _granted(
        **CATALOG_PRICE, **SAVED_BUDGET,
        **{
            "FROM journey_threads": [{"journey_id": "jrn_1"}],
            "FROM create_courtesy_hold": [{
                "booking_id": "HLD-1", "status": "held", "replayed": False,
                "seats_available": 4, "seats_reserved": 2, "seats_remaining": 2,
            }],
            "FROM bookings": RECEIPT,
        },
    )
    confirm_rows = _granted(
        **BOOKED_PARTY, **SAVED_BUDGET,
        **{
            "FROM confirm_booking": [{
                "booking_id": "HLD-1", "status": "confirmed", "replayed": False,
                "confirmed_at": "2026-09-10 13:00:00+00",
                "hold_expires_at": "2026-09-11 00:00:00+00", "total_amount": "5000.00",
            }],
            "FROM bookings b": BOOKING_RECEIPT,
        },
    )
    release_rows = _granted(**{
        "FROM hold_requests hr": [{"booking_id": "HLD-1", "status": "held"}],
        "FROM release_courtesy_hold": [{"booking_id": "HLD-1", "replayed": False}],
    })
    return [
        ("create_courtesy_hold", hold_rows, _hold_args()),
        ("confirm_booking", confirm_rows, _booking_args()),
        ("release_hold", release_rows, _release_args()),
        ("loyalty_balance", _granted(**{"FROM traveler_profiles": [{"loyalty_programs": "{}"}]}),
         {"travelerId": "trv_meridian_demo", "program": "Skyline"}),
        ("create_courtesy_hold", {"FROM traveler_identity_bindings": []}, _hold_args()),
    ]


@pytest.mark.parametrize("case", range(5))
def test_no_tool_result_carries_an_account_id(account_config, monkeypatch, case):
    tool, rows, args = _success_cases()[case]
    result = _run_tool(monkeypatch, tool, FakeDataApi(rows), args)
    assert ACCOUNT_ID not in json.dumps(result)
    masked = "arn:aws:sts::<acct>:assumed-role/MeridianHolds/session"
    assert result["governance"]["principal"] == masked


def test_the_audit_row_keeps_the_unmasked_principal(account_config, monkeypatch):
    tool, rows, args = _success_cases()[0]
    api = FakeDataApi(rows)
    _run_tool(monkeypatch, tool, api, args)
    [audit] = [
        p for s, p in zip(api.statements, api.parameters, strict=True)
        if "traveler_access_audit" in s
    ]
    assert audit["principal"] == ACCOUNT_ARN


def test_a_refusal_keeps_the_unmasked_principal_in_the_deny_row(account_config, monkeypatch):
    tool, rows, args = _success_cases()[4]
    api = FakeDataApi(rows)
    _run_tool(monkeypatch, tool, api, args)
    audits = [
        p for s, p in zip(api.statements, api.parameters, strict=True)
        if "traveler_access_audit" in s
    ]
    assert {a["principal"] for a in audits} == {ACCOUNT_ARN}


def _hold_rows_for_new_thread(**extra):
    return {
        **CATALOG_PRICE,
        **SAVED_BUDGET,
        "FROM traveler_identity_bindings": [{"binding_id": "bind_1"}],
        "FROM create_courtesy_hold": [{
            "booking_id": "HLD-2", "status": "held", "replayed": False,
            "seats_available": 4, "seats_reserved": 1, "seats_remaining": 3,
        }],
        "FROM bookings": RECEIPT,
        **extra,
    }


def test_a_thread_owned_by_another_traveler_refuses_the_hold_by_name(config, monkeypatch):
    api = FakeDataApi(_hold_rows_for_new_thread())
    result = _run_tool(monkeypatch, "create_courtesy_hold", api, _hold_args())
    assert result == {"error": "journey_not_owned"}
    assert api.tx == ["begin", "rollback"]
    assert not any("FROM create_courtesy_hold" in s for s in api.statements)


def test_a_thread_insert_that_returns_its_row_proceeds(config, monkeypatch):
    rows = _hold_rows_for_new_thread(
        **{"INSERT INTO journey_threads": [{"thread_id": "concierge:conv-1"}]}
    )
    api = FakeDataApi(rows)
    result = _run_tool(monkeypatch, "create_courtesy_hold", api, _hold_args())
    assert result["hold"]["bookingId"] == "HLD-2"
    assert api.tx == ["begin", "commit"]


def test_a_seeded_booking_never_reaches_the_action_audit_without_a_hold_request():
    """Seeded bookings have no hold_requests row, which the action audit insert needs.

    confirm_booking raises before that insert unless the booking is confirmed (a replay) or a
    held booking with a live expiry. The seed writes neither, so confirming a seeded booking
    ends in ``booking_not_held`` or ``hold_expired``, never a generic ``booking_failed``.
    """
    from scripts.travel_catalog import DEMO_BOOKINGS

    seed = (TARGET.parents[3] / "scripts" / "seed_data.py").read_text(encoding="utf-8")
    start = seed.index("def seed_bookings")
    seeding = seed[start:seed.index("\ndef ", start + 1)]
    assert "hold_expires_at" not in seeding
    assert {booking["status"] for booking in DEMO_BOOKINGS} <= {"completed", "held"}


# ------------------------------- explicit small budgets and an unclear budget, at the target


def _budget_checker(monkeypatch, value, key="budget_cap"):
    api = FakeDataApi({"FROM traveler_preferences": [
        {"preference_key": key, "preference_value": value},
    ]})
    monkeypatch.setattr(holds, "RDS", api)
    monkeypatch.setattr(
        holds, "CONFIG", holds.AuroraConfig("arn:cluster", "arn:secret", "meridian")
    )
    return lambda total, travelers: holds._within_saved_budget("trv_1", total, travelers, "tx-1")


@pytest.mark.parametrize(("value", "travelers", "total"), [
    ("$75", 1, 7500), ("$75", 2, 15000), ("US$75", 2, 15000), ("75 USD", 1, 7500),
    ("$2k", 1, 200000), ("$125", 1, 12500),
])
def test_a_hold_total_at_the_explicit_budget_passes_and_one_cent_more_is_refused(
    monkeypatch, value, travelers, total
):
    check = _budget_checker(monkeypatch, value)
    check(total, travelers)
    with pytest.raises(RuntimeError, match="budget_ceiling_exceeded"):
        check(total + 1, travelers)


def test_a_small_cap_with_a_secondary_range_stays_the_small_cap(monkeypatch):
    api = FakeDataApi({"FROM traveler_preferences": [
        {"preference_key": "budget_cap", "preference_value": "$75"},
        {"preference_key": "per_person_range", "preference_value": "$100 to $200"},
    ]})
    monkeypatch.setattr(holds, "RDS", api)
    monkeypatch.setattr(
        holds, "CONFIG", holds.AuroraConfig("arn:cluster", "arn:secret", "meridian")
    )
    holds._within_saved_budget("trv_1", 15000, 2, "tx-1")
    with pytest.raises(RuntimeError, match="budget_ceiling_exceeded"):
        holds._within_saved_budget("trv_1", 15001, 2, "tx-1")


@pytest.mark.parametrize("value", ["flexible", "$75 or $5000", "\u20ac500", "$75 or \u20ac80", ""])
def test_an_unclear_saved_budget_refuses_by_name_and_never_falls_to_the_default(
    monkeypatch, value
):
    check = _budget_checker(monkeypatch, value)
    with pytest.raises(RuntimeError, match="budget_unclear"):
        check(1, 1)


def test_the_unclear_budget_error_is_a_named_business_error():
    assert "budget_unclear" in holds.BUSINESS_ERRORS
    assert "budget_unclear" in CODE_CLASSES


def test_a_new_hold_is_refused_by_name_when_the_saved_budget_is_unclear(config, monkeypatch):
    api = _authorized_api(**CATALOG_PRICE, **_saved_cap("flexible"), **HOLD_ROW)
    monkeypatch.setattr(holds, "RDS", api)
    args = {**_hold_args(), "budgetCeilingCents": 9_999_999_00}
    result = holds.lambda_handler(args, _context("MeridianHolds___create_courtesy_hold"))
    assert result == {"error": "budget_unclear"}
    assert api.tx == ["begin", "rollback"]
    assert not any("FROM create_courtesy_hold" in s for s in api.statements)


def test_a_confirmation_is_refused_by_name_when_the_saved_budget_is_unclear(config, monkeypatch):
    api = FakeDataApi({
        "FROM traveler_identity_bindings": [{"binding_id": "bind_1"}],
        **BOOKED_PARTY, **_saved_cap("flexible"),
    })
    monkeypatch.setattr(holds, "RDS", api)
    result = holds.lambda_handler(_booking_args(), _context("MeridianHolds___confirm_booking"))
    assert result == {"error": "budget_unclear"}
    assert not any("FROM confirm_booking" in s for s in api.statements)


# --------------------------------- the worker lease is bound to the journey the hold targets


def _lease_api(thread_rows, execution_rows):
    return _authorized_api(**{
        **CATALOG_PRICE, **SAVED_BUDGET, **HOLD_ROW,
        "FROM journey_threads": thread_rows,
        "INSERT INTO journey_threads": [{"thread_id": "unknown"}],
        "FROM journey_executions": execution_rows,
    })


def _workflow_hold(api, monkeypatch, **overrides):
    monkeypatch.setattr(holds, "RDS", api)
    args = {**_hold_args(), "journeyRef": "phase5-thread-a", "executionId": "exe_b", **overrides}
    return holds.lambda_handler(args, _context("MeridianHolds___create_courtesy_hold"))


def test_a_live_lease_of_another_journey_of_the_same_traveler_cannot_create_a_hold(
    config, monkeypatch
):
    api = _lease_api(
        [{"journey_id": "jrn_a"}], [{"execution_id": "exe_b", "journey_id": "jrn_b"}]
    )
    assert _workflow_hold(api, monkeypatch) == {"error": "journey_not_owned"}
    assert api.tx == ["begin", "rollback"]
    assert not any("FROM create_courtesy_hold" in s for s in api.statements)


def test_a_live_lease_of_the_hold_journey_creates_the_hold(config, monkeypatch):
    api = _lease_api(
        [{"journey_id": "jrn_a"}], [{"execution_id": "exe_b", "journey_id": "jrn_a"}]
    )
    result = _workflow_hold(api, monkeypatch)
    assert result["hold"]["bookingId"] == "HLD-NEW"
    assert result["hold"]["journeyId"] == "jrn_a"
    assert api.tx == ["begin", "commit"]


def test_an_expired_lease_is_refused_even_for_the_right_journey(config, monkeypatch):
    api = _lease_api([{"journey_id": "jrn_a"}], [])
    assert _workflow_hold(api, monkeypatch) == {"error": "execution_lease_lost"}
    assert not any("FROM create_courtesy_hold" in s for s in api.statements)


def test_a_call_with_an_execution_never_creates_a_journey_for_an_unknown_thread(
    config, monkeypatch
):
    api = _lease_api([], [{"execution_id": "exe_b", "journey_id": "jrn_b"}])
    assert _workflow_hold(api, monkeypatch) == {"error": "journey_not_owned"}
    assert not any("INSERT INTO journeys" in s for s in api.statements)
    assert not any("INSERT INTO journey_threads" in s for s in api.statements)
    assert api.tx == ["begin", "rollback"]


def test_the_lease_is_claimed_for_the_journey_in_the_hold_transaction(config, monkeypatch):
    api = _lease_api(
        [{"journey_id": "jrn_a"}], [{"execution_id": "exe_b", "journey_id": "jrn_a"}]
    )
    _workflow_hold(api, monkeypatch)
    order = ("FROM journey_executions", "FROM journey_threads", "FROM create_courtesy_hold")
    marks = [next(i for i, sql in enumerate(api.statements) if marker in sql) for marker in order]
    assert marks == sorted(marks)
    assert api.tx == ["begin", "commit"]


def test_the_execution_row_is_locked_before_the_thread_advisory_lock(config, monkeypatch):
    """The workflow locks the execution row, then the thread; the Lambda must do the same."""
    api = _lease_api(
        [{"journey_id": "jrn_a"}], [{"execution_id": "exe_b", "journey_id": "jrn_a"}]
    )
    _workflow_hold(api, monkeypatch)
    execution = next(i for i, s in enumerate(api.statements) if "FROM journey_executions" in s)
    advisory = next(i for i, s in enumerate(api.statements) if "pg_advisory_xact_lock" in s)
    assert "FOR UPDATE" in api.statements[execution]
    assert execution < advisory


def test_an_unknown_thread_with_a_lapsed_lease_reports_the_lost_lease(config, monkeypatch):
    api = _lease_api([], [])
    assert _workflow_hold(api, monkeypatch) == {"error": "execution_lease_lost"}
    assert not any("pg_advisory_xact_lock" in s for s in api.statements)
    assert not any("INSERT INTO journey" in s for s in api.statements)


def test_a_phase_4_hold_without_an_execution_still_creates_its_journey(config, monkeypatch):
    api = _lease_api([], [])
    monkeypatch.setattr(holds, "RDS", api)
    result = holds.lambda_handler(_hold_args(), _context("MeridianHolds___create_courtesy_hold"))
    assert result["hold"]["bookingId"] == "HLD-NEW"
    assert any("INSERT INTO journeys" in s for s in api.statements)
    assert not any("FROM journey_executions" in s for s in api.statements)


def test_the_built_data_api_client_sends_each_call_once_and_fails_inside_the_lambda_timeout(
    monkeypatch,
):
    """A re-sent statement or commit inside a Data API transaction must never happen."""
    monkeypatch.setenv("AWS_DEFAULT_REGION", "us-east-1")
    monkeypatch.setattr(holds, "CONFIG", holds.AuroraConfig("arn:cluster", "arn:secret", "m"))
    monkeypatch.setattr(holds, "SUBJECT", ("cognito", "meridian-holds"))
    monkeypatch.setattr(holds, "RDS", None)
    holds._boot()
    built = holds.RDS.meta.config
    assert built.retries["total_max_attempts"] == 1
    assert built.retries["mode"] == "standard"
    assert (built.connect_timeout, built.read_timeout) == (5, 25)
