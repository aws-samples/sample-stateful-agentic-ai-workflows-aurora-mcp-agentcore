"""Confirmed writes are executed by the platform, not proposed by the model.

When the traveler clicks Hold or Confirm, the terms are already exact and the
confirmation is already given. Leaving that call to the model would make a
confirmed action depend on the model's willingness, and a model that remembers
an earlier refusal in the same conversation will decline to try again. So the
runtime places the call itself, through the same gateway tool, with the same
pinned arguments and the same Cedar decision, and the model only narrates the
outcome.
"""

from __future__ import annotations

import uuid
from types import SimpleNamespace

from tool_errors import ToolSetupError, is_setup_error, mask_account_ids, setup_error_message

HOLD_TOOL = "MeridianHolds___create_courtesy_hold"
BOOKING_TOOL = "MeridianHolds___confirm_booking"
HOLD_MINUTES = 720


def confirmed_hold_arguments(hold_target: dict) -> dict:
    """Tool arguments for the exact terms the traveler confirmed with the Hold button."""
    travelers = int(hold_target["travelers"])
    unit_price_cents = int(hold_target["unit_price_cents"])
    return {
        "packageId": str(hold_target["package_id"]),
        "duration": str(hold_target["duration"]),
        "travelers": travelers,
        "unitPriceCents": unit_price_cents,
        "totalCents": unit_price_cents * travelers,
        "holdMinutes": HOLD_MINUTES,
    }


def confirmed_booking_arguments(booking_target: dict) -> dict:
    """Tool arguments for the held booking the traveler confirmed with the Confirm button."""
    return {
        "bookingId": str(booking_target["booking_id"]),
        "totalCents": int(booking_target["total_cents"]),
    }


def _platform_call(hooks, call_tool, tool_name: str, arguments: dict, prefix: str):
    """Run one governed tool call through the hooks; return the event and any cancellation.

    A call that raises after it started is reported as failed, with the error's text as the
    Strands tool executor words it, before the error propagates. A setup error propagates as a
    ``ToolSetupError`` worded as the stop hook words it, so the log names the tool and the
    class; any other error propagates unchanged.
    """
    event = SimpleNamespace(
        tool_use={
            "name": tool_name,
            "toolUseId": f"{prefix}-{uuid.uuid4().hex[:12]}",
            "input": arguments,
        },
        cancel_tool=False,
        result=None,
    )
    hooks.before(event)
    if event.cancel_tool:
        return event, str(event.cancel_tool)
    try:
        event.result = call_tool(event.tool_use["toolUseId"], tool_name, event.tool_use["input"])
    except Exception as error:
        masked = mask_account_ids(str(error))
        event.result = {"status": "error", "content": [{"text": f"Error: {masked}"}]}
        hooks.after(event)
        if is_setup_error(error):
            raise ToolSetupError(setup_error_message(tool_name, error)) from error
        raise
    hooks.after(event)
    return event, None


def _result_text(event) -> str:
    content = event.result.get("content") if isinstance(event.result, dict) else None
    return " ".join(
        block.get("text", "") for block in (content or []) if isinstance(block, dict)
    ).strip()


def _unreported_write(event, kind: str) -> str:
    text = _result_text(event)
    if text == f"{kind}_failed":
        return (
            f"The {kind} was not made. The service rolled the attempt back, so nothing changed. "
            "Say so plainly; the traveler may ask again."
        )
    if not text or text == f"{kind}_outcome_unknown":
        return (
            f"The {kind} outcome is unknown. Read the saved receipt before retrying "
            "with the same request identity. Do not claim the action failed or create a new intent."
        )
    return text


def execute_confirmed_hold(hooks, call_tool, hold_target: dict, tool_name: str = HOLD_TOOL) -> str:
    """Call the governed hold tool once with pinned arguments and return the explained outcome.

    Args:
        hooks: The turn's TraceHooks; they pin the traveler, confirmation, ceiling and
            journey reference onto the arguments and emit the spans and hold events.
        call_tool: ``(tool_use_id, name, arguments) -> tool result dict`` with ``status``
            and ``content``; the Strands MCP client's ``call_tool_sync`` fits.
        hold_target: ``{"package_id", "duration", "travelers", "unit_price_cents"}``.
        tool_name: The gateway tool name, target-prefixed.

    Returns:
        The one-line summary the model narrates: the hold, or the explained refusal.
    """
    event, cancelled = _platform_call(
        hooks, call_tool, tool_name, confirmed_hold_arguments(hold_target), "hold"
    )
    if cancelled:
        return cancelled
    if hooks.hold:
        hold = hooks.hold
        # A replayed hold reports no place count.
        remaining = hold.get("seatsRemaining")
        places = "" if remaining is None else f", {remaining} places remaining"
        return (
            f"Hold {hold.get('bookingId')} is {hold.get('status')} for {hold.get('packageId')} "
            f"({hold.get('duration')}, {hold.get('travelers')} traveler(s)), total "
            f"${hold.get('totalAmount')}, expires {hold.get('expiresAt')}{places}."
        )
    return _unreported_write(event, "hold")


def execute_confirmed_booking(
    hooks, call_tool, booking_target: dict, tool_name: str = BOOKING_TOOL
) -> str:
    """Call the governed confirm tool once with pinned arguments and return the explained outcome.

    Args:
        hooks: The turn's TraceHooks, as for ``execute_confirmed_hold``.
        call_tool: As for ``execute_confirmed_hold``.
        booking_target: ``{"booking_id", "total_cents", "package_id", "duration", "travelers"}``;
            only the id and the total go to the tool, the rest describes the booking.
        tool_name: The gateway tool name, target-prefixed.

    Returns:
        The one-line summary the model narrates: the confirmation, or the explained refusal.
    """
    event, cancelled = _platform_call(
        hooks, call_tool, tool_name, confirmed_booking_arguments(booking_target), "booking"
    )
    if cancelled:
        return cancelled
    if hooks.booking:
        booking = hooks.booking
        return (
            f"Booking {booking.get('bookingId')} is {booking.get('status')} for "
            f"{booking.get('packageId')} ({booking.get('duration')}, "
            f"{booking.get('travelers')} traveler(s)), total ${booking.get('totalAmount')}, "
            f"confirmed {booking.get('confirmedAt')}. Catalog inventory is booked in Meridian's "
            "database; no supplier was contacted and no payment was taken."
        )
    return _unreported_write(event, "booking")
