"""Request limits and response shapes shared by chat and booking routes."""

from typing import List, Literal, Optional

from pydantic import BaseModel, Field, model_validator

from backend.activity import ActivityEntry, Product

CONCIERGE_CONVERSATION_LIMIT = 50  # conversations.conversation_id


class ChatRequest(BaseModel):
    """Request model for chat endpoint."""
    message: str = Field(min_length=1, max_length=4000)
    phase: Literal[1, 2, 3, 4, 5]
    customer_id: Optional[str] = Field(default=None, min_length=1, max_length=50)
    conversation_id: Optional[str] = Field(default=None, min_length=1, max_length=128)
    resume: bool = False
    travelers_count: int = Field(default=1, ge=1, le=20, strict=True)
    memory_enabled: bool = True
    experience: Literal["capability", "concierge"] = "capability"
    review_only: bool = False
    # Set by the UI action that launches a recovery. Only a Phase 5 start may carry it, and only
    # a recovery can reach the hold: the words of ``message`` never do.
    intent: Optional[Literal["recovery"]] = None
    # The reviewed alternative the traveler chose; sent only with the resume that answers it.
    selected_package_id: Optional[str] = Field(default=None, min_length=1, max_length=50)

    @model_validator(mode="after")
    def _phase_contract(self) -> "ChatRequest":
        if self.intent and self.phase != 5:
            raise ValueError("intent is accepted only for phase 5")
        if self.phase == 4 and len(self.conversation_id or "") > CONCIERGE_CONVERSATION_LIMIT:
            raise ValueError(
                f"Phase 4 conversation_id must be at most {CONCIERGE_CONVERSATION_LIMIT} characters"
            )
        return self


class OrderItem(BaseModel):
    """Model for order items."""
    product_id: str
    name: str
    size: Optional[str] = None
    quantity: int
    unit_price: float


class Order(BaseModel):
    """Model for order data."""
    order_id: str
    items: List[OrderItem]
    subtotal: float
    tax: float
    shipping: float
    total: float
    status: str
    estimated_delivery: Optional[str] = None
    hold_expires_at: Optional[str] = None
    hold_created_at: Optional[str] = None
    departure_date: Optional[str] = None
    payment_required: bool = False
    confirmed_at: Optional[str] = None
    seats_remaining: Optional[int] = None


class MemoryFact(BaseModel):
    """Long-term preference fact from Aurora."""
    key: str
    value: str
    source: Optional[str] = None
    confidence: Optional[float] = None


class ChatResponse(BaseModel):
    """Response model for chat endpoint."""
    message: str
    products: Optional[List[Product]] = None
    order: Optional[Order] = None
    activities: List[ActivityEntry]
    follow_ups: Optional[List[str]] = None
    conversation_id: Optional[str] = None
    memory_facts: Optional[List[MemoryFact]] = None
    workflow_status: Optional[str] = None
    workflow_resumed_after_restart: Optional[bool] = None
    # The package the recovery holds or will hold: the traveler's choice, or the top-ranked
    # one. Kept apart from `products`, which stay in rank order.
    workflow_plan_package_id: Optional[str] = None
    recovery_request: Optional[str] = None
    # The Bedrock model that wrote `message` (the configured one). None when the reply is a
    # pure tool result and no model wrote any part of it - the frontend must show no model
    # badge in that case.
    model_label: Optional[str] = None
    # Set where a turn is decided to have failed (the catch blocks of `chat`). Never sent:
    # an `error` activity alone is not failure, because the Runtime reports a tool failure the
    # model recovered from as one.
    failed: bool = Field(default=False, exclude=True)
