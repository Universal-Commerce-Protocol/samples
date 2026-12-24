#   Copyright 2026 UCP Authors
#
#   Licensed under the Apache License, Version 2.0 (the "License");
#   you may not use this file except in compliance with the License.
#   You may obtain a copy of the License at
#
#       http://www.apache.org/licenses/LICENSE-2.0
#
#   Unless required by applicable law or agreed to in writing, software
#   distributed under the License is distributed on an "AS IS" BASIS,
#   WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
#   See the License for the specific language governing permissions and
#   limitations under the License.

"""Cart service for managing the lifecycle of cart sessions."""

import logging
import uuid
import datetime
from typing import Any

import config
import db
from exceptions import (
  ResourceNotFoundError,
  IdempotencyConflictError,
  InvalidRequestError,
)
from sqlalchemy.ext.asyncio import AsyncSession
from services import discount_rules
from models import UnifiedCart as Cart
from models import UnifiedCartCreateRequest as CartCreateRequest
from models import UnifiedCartUpdateRequest as CartUpdateRequest
from ucp_sdk.models.schemas.shopping.discount import (
  DiscountsObject,
  AppliedDiscount,
  Allocation,
)
from ucp_sdk.models.schemas.shopping.types.line_item import (
  LineItem as LineItemResponse,
)
from ucp_sdk.models.schemas.shopping.types.item import Item as ItemResponse
from ucp_sdk.models.schemas.shopping.types.total import Total as TotalResponse
from ucp_sdk.models.schemas.ucp import ResponseCartSchema
from ucp_sdk.models.schemas.capability import ResponseSchema as Response
from pydantic import BaseModel, AnyUrl, TypeAdapter
import json
import hashlib

logger = logging.getLogger(__name__)
_DATETIME_ADAPTER = TypeAdapter(datetime.datetime)


def is_cart_expired(
  cart_data: dict[str, Any], now: datetime.datetime | None = None
) -> bool:
  """Return True once a stored cart has reached its `expires_at`.

  cart.md: a cart that has expired is `not_found`. A cart that sets no
  expiry does not expire.
  """
  expires_at = cart_data.get("expires_at")
  if not expires_at:
    return False
  now = now or datetime.datetime.now(datetime.timezone.utc)
  # Parse with Pydantic so RFC 3339 timestamps with `Z`/`z` or non-3/6-digit
  # fractional seconds work consistently on Python 3.10+.
  parsed = _DATETIME_ADAPTER.validate_python(expires_at)
  if parsed.tzinfo is None:
    parsed = parsed.replace(tzinfo=datetime.timezone.utc)
  return parsed <= now


class CartService:
  """Service for managing cart sessions."""

  def __init__(
    self,
    products_session: AsyncSession,
    transactions_session: AsyncSession,
    base_url: str,
  ):
    """Initialize CartService."""
    self.products_session = products_session
    self.transactions_session = transactions_session
    self.base_url = base_url.rstrip("/")

  def _compute_hash(
    self,
    operation: str,
    data: Any,
    resource_id: str | None = None,
  ) -> str:
    """Compute a hash of the full identity of an idempotent operation.

    The body alone does not identify the request. Cancel Cart carries no body
    at all, so hashing only the body gave every cancel of every cart the same
    fingerprint, and a replayed key returned the response of another cart.
    The
    operation name and the target resource are part of the identity, which is
    how CheckoutService already computes it.
    """
    if isinstance(data, BaseModel):
      data = data.model_dump(mode="json")
    request_identity = {
      "operation": operation,
      "resource_id": resource_id,
      "data": data,
    }
    json_str = json.dumps(request_identity, sort_keys=True)
    return hashlib.sha256(json_str.encode("utf-8")).hexdigest()

  async def create_cart(
    self,
    cart_req: CartCreateRequest,
    idempotency_key: str,
  ) -> Cart:
    """Create a new cart session."""
    logger.info("Creating cart session")

    # Idempotency Check
    request_hash = self._compute_hash("create_cart", cart_req)
    existing_record = await db.get_idempotency_record(
      self.transactions_session, idempotency_key
    )

    if existing_record:
      if existing_record.request_hash != request_hash:
        raise IdempotencyConflictError(
          "Idempotency key reused with different parameters"
        )
      return Cart(**existing_record.response_body)

    cart_id = f"cart_{uuid.uuid4()}"

    # Map line items
    line_items = []
    for li_req in cart_req.line_items:
      line_items.append(
        LineItemResponse(
          id=str(uuid.uuid4()),
          item=ItemResponse(
            id=li_req.item.id,
            title="",
            price=0,
          ),
          quantity=li_req.quantity,
          totals=[],
        )
      )

    # Exclude base and omit fields to prevent keyword argument collisions and
    # ensure client-supplied omit members are dropped.
    cart_data = cart_req.model_dump(
      by_alias=True,
      exclude={
        "line_items",
        "ucp",
        "id",
        "currency",
        "totals",
        "continue_url",
        "expires_at",
        "messages",
        "links",
      },
    )

    cart = Cart(
      ucp=ResponseCartSchema(
        version=config.get_server_version(),
        capabilities={
          "dev.ucp.shopping.cart": [
            Response(
              name="dev.ucp.shopping.cart",
              version=config.get_server_version(),
            )
          ]
        },
      ),
      id=cart_id,
      line_items=line_items,
      currency=config.get_default_currency(),
      totals=[
        {"type": "subtotal", "amount": 0},
        {"type": "total", "amount": 0},
      ],
      continue_url=AnyUrl(f"{self.base_url}/checkout?cart={cart_id}"),
      expires_at=datetime.datetime.now(datetime.timezone.utc)
      + datetime.timedelta(days=7),
      **cart_data,
    )

    await self._enrich_and_recalculate(cart)

    response_body = cart.model_dump(
      mode="json", by_alias=True, exclude_none=True
    )

    # Persist cart
    await db.save_cart(
      self.transactions_session,
      cart.id,
      response_body,
    )

    # One commit that also resolves a CONCURRENT duplicate of this
    # key: a loser of the primary-key race is answered with the
    # winner's cached response, not a 500.
    cached = await db.commit_with_idempotency(
      self.transactions_session,
      idempotency_key,
      request_hash,
      201,
      response_body,
    )
    if cached is not None:
      return Cart(**cached)
    return cart

  async def get_cart(self, cart_id: str) -> Cart:
    """Retrieve a cart session."""
    data = await db.get_cart_session(self.transactions_session, cart_id)
    if not data or is_cart_expired(data):
      raise ResourceNotFoundError(f"Cart session {cart_id} not found")
    return Cart(**data)

  async def update_cart(
    self,
    cart_id: str,
    cart_req: CartUpdateRequest,
    idempotency_key: str,
  ) -> Cart:
    """Update a cart session."""
    logger.info("Updating cart session %s", cart_id)

    # Idempotency Check
    request_hash = self._compute_hash(
      "update_cart", cart_req, resource_id=cart_id
    )
    existing_record = await db.get_idempotency_record(
      self.transactions_session, idempotency_key
    )
    if existing_record:
      if existing_record.request_hash != request_hash:
        raise IdempotencyConflictError(
          "Idempotency key reused with different parameters"
        )
      return Cart(**existing_record.response_body)

    # Verify existence
    existing_data = await db.get_cart_session(
      self.transactions_session, cart_id
    )
    if not existing_data or is_cart_expired(existing_data):
      raise ResourceNotFoundError(f"Cart session {cart_id} not found")
    existing = Cart(**existing_data)

    # Update line items
    line_items = []
    for li_req in cart_req.line_items:
      line_items.append(
        LineItemResponse(
          id=li_req.id or str(uuid.uuid4()),
          item=ItemResponse(
            id=li_req.item.id,
            title="",
            price=0,
          ),
          quantity=li_req.quantity,
          totals=[],
          parent_id=li_req.parent_id,
        )
      )
    existing.line_items = line_items

    if cart_req.buyer:
      existing.buyer = cart_req.buyer
    if cart_req.context:
      existing.context = cart_req.context
    if cart_req.discounts is not None:
      existing.discounts = cart_req.discounts

    await self._enrich_and_recalculate(existing)

    response_body = existing.model_dump(
      mode="json", by_alias=True, exclude_none=True
    )

    await db.save_cart(
      self.transactions_session,
      cart_id,
      response_body,
    )

    # One commit that also resolves a CONCURRENT duplicate of this
    # key: a loser of the primary-key race is answered with the
    # winner's cached response, not a 500.
    cached = await db.commit_with_idempotency(
      self.transactions_session,
      idempotency_key,
      request_hash,
      200,
      response_body,
    )
    if cached is not None:
      return Cart(**cached)
    return existing

  async def cancel_cart(
    self,
    cart_id: str,
    idempotency_key: str,
  ) -> Cart:
    """Cancel a cart session."""
    logger.info("Canceling cart session %s", cart_id)

    # Idempotency Check
    request_hash = self._compute_hash("cancel_cart", {}, resource_id=cart_id)
    existing_record = await db.get_idempotency_record(
      self.transactions_session, idempotency_key
    )
    if existing_record:
      if existing_record.request_hash != request_hash:
        raise IdempotencyConflictError(
          "Idempotency key reused with different parameters"
        )
      return Cart(**existing_record.response_body)

    # Verify existence
    existing_data = await db.get_cart_session(
      self.transactions_session, cart_id
    )
    if not existing_data or is_cart_expired(existing_data):
      # The first request with this key deletes the cart, and it may have
      # finished since the check at the top.
      replay = await self._replayed_cart(idempotency_key, request_hash)
      if replay is not None:
        return replay
      raise ResourceNotFoundError(f"Cart session {cart_id} not found")
    cart = Cart(**existing_data)

    # Delete cart
    await db.delete_cart_session(self.transactions_session, cart_id)

    response_body = cart.model_dump(
      mode="json", by_alias=True, exclude_none=True
    )

    # One commit that also resolves a CONCURRENT duplicate of this
    # key: a loser of the primary-key race is answered with the
    # winner's cached response, not a 500.
    cached = await db.commit_with_idempotency(
      self.transactions_session,
      idempotency_key,
      request_hash,
      200,
      response_body,
    )
    if cached is not None:
      return Cart(**cached)
    return cart

  async def _replayed_cart(
    self, idempotency_key: str, request_hash: str
  ) -> Cart | None:
    """Return the stored response for a duplicate request, if there is one."""
    record = await db.get_idempotency_record(
      self.transactions_session, idempotency_key
    )
    if record is None:
      return None
    if record.request_hash != request_hash:
      raise IdempotencyConflictError(
        "Idempotency key reused with different parameters"
      )
    return Cart(**record.response_body)

  async def _enrich_and_recalculate(self, cart: Cart) -> None:
    """Enrich cart items from catalog and recalculate subtotals and totals."""
    grand_total = 0

    for line in cart.line_items:
      product_id = line.item.id
      product = await db.get_product(self.products_session, product_id)
      if not product:
        raise InvalidRequestError(f"Product {product_id} not found")

      line.item.price = product.price
      line.item.title = product.title

      base_amount = product.price * line.quantity
      line.totals = [
        TotalResponse(type="subtotal", amount=base_amount),
        TotalResponse(type="total", amount=base_amount),
      ]
      grand_total += base_amount

    cart.totals = [
      TotalResponse(type="subtotal", amount=grand_total),
    ]

    # Discount Logic
    if not cart.discounts:
      cart.discounts = DiscountsObject()

    cart.discounts.applied = None
    discount_warnings = []

    if cart.discounts.codes:
      discounts = await db.get_discounts_by_codes(
        self.transactions_session, cart.discounts.codes
      )
      discount_map = {d.code.upper(): d for d in discounts}
      # A code is applied at most once per cart; repeats are reported with
      # discount_code_already_applied (discount.md).
      seen_codes = set()

      for index, code in enumerate(cart.discounts.codes):
        discount_obj = discount_map.get(code.upper())
        if discount_obj:
          if code.upper() in seen_codes:
            discount_warnings.append(
              discount_rules.already_applied_warning(code, index)
            )
            continue

          discount_amount = 0
          if discount_obj.type == "percentage":
            # Capped like fixed amounts: never discount past zero.
            discount_amount = discount_rules.percentage_discount(
              discount_obj.value, grand_total
            )
          elif discount_obj.type == "fixed_amount":
            # Never discount past zero: the total stays non-negative.
            discount_amount = discount_rules.fixed_amount_discount(
              discount_obj.value, grand_total
            )

          if discount_amount > 0:
            # Only a code that took effect counts as applied.
            seen_codes.add(code.upper())
            grand_total -= discount_amount
            if cart.discounts.applied is None:
              cart.discounts.applied = []
            cart.discounts.applied.append(
              AppliedDiscount(
                code=discount_obj.code,
                title=discount_obj.description,
                amount=discount_amount,
                allocations=[
                  Allocation(
                    path="$.totals[?(@.type=='subtotal')]",
                    amount=discount_amount,
                  )
                ],
              )
            )
            cart.totals.append(
              TotalResponse(type="discount", amount=-discount_amount)
            )

    cart.messages = discount_rules.replace_discount_warnings(
      cart.messages, discount_warnings
    )
    cart.totals.append(TotalResponse(type="total", amount=grand_total))
