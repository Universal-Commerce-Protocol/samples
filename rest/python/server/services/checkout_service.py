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

"""Checkout service for managing the lifecycle of checkout sessions.

This module provides the `CheckoutService` class, which encapsulates the
business logic
for creating, retrieving, updating, and completing checkout sessions. It handles
integration with the persistence layer, fulfillment calculation, payment
processing,
and inventory validation.

Key responsibilities include:
- Creating and managing checkout sessions with idempotency support.
- Calculating checkout totals, including line items, shipping, and discounts.
- Validating inventory availability.
- Processing payments via various handlers (e.g., Google Pay, Shop Pay, Mock).
- Transforming checkout sessions into completed orders.
- Supporting hierarchical fulfillment configuration.
"""

import asyncio
import datetime
import hashlib
import json
import logging
from typing import Any
import uuid

import config
import db
from enums import CheckoutStatus
from exceptions import CheckoutNotModifiableError
from exceptions import IdempotencyConflictError
from exceptions import InvalidRequestError
from exceptions import OutOfStockError
from exceptions import PaymentFailedError
from exceptions import ResourceNotFoundError
import httpx
from models import UnifiedCheckout as Checkout
from models import UnifiedCheckoutCreateRequest
from models import UnifiedCheckoutUpdateRequest
from pydantic import AnyUrl
from pydantic import BaseModel
from services import discount_rules
from services.cart_service import is_cart_expired
from services.fulfillment_service import FulfillmentService
from sqlalchemy.ext.asyncio import AsyncSession
import ucp_signing
import webhook_signer
from ucp_sdk.models.schemas.ucp import (
  ResponseCheckoutSchema as ResponseCheckout,
)
from ucp_sdk.models.schemas.ucp import ResponseOrderSchema as ResponseOrder
from ucp_sdk.models.schemas.capability import ResponseSchema as Response
from ucp_sdk.models.schemas.shopping.checkout_complete_request import (
  CheckoutCompleteRequest,
)
from ucp_sdk.models.schemas.shopping.discount import Allocation
from ucp_sdk.models.schemas.shopping.discount import AppliedDiscount
from ucp_sdk.models.schemas.shopping.discount import DiscountsObject
from ucp_sdk.models.schemas.shopping.order import (
  Fulfillment as OrderFulfillment,
)
from ucp_sdk.models.schemas.shopping.order import Order
from ucp_sdk.models.schemas.shopping.order import PlatformSchema
from ucp_sdk.models.schemas.shopping.payment_create_request import (
  PaymentCreateRequest,
)
from ucp_sdk.models.schemas.shopping.payment import Payment as PaymentResponse
from ucp_sdk.models.schemas.shopping.types.message_error import MessageError
from ucp_sdk.models.schemas.shopping.types import order_line_item
from ucp_sdk.models.schemas.shopping.types.expectation import Expectation
from ucp_sdk.models.schemas.shopping.types.expectation import (
  LineItem as ExpectationLineItem,
)
from ucp_sdk.models.schemas.shopping.types.fulfillment_group import (
  FulfillmentGroup,
)
from ucp_sdk.models.schemas.shopping.types.fulfillment_method import (
  FulfillmentMethod,
)
from ucp_sdk.models.schemas.shopping.types.fulfillment import (
  Fulfillment as FulfillmentResponseClass,
)
from ucp_sdk.models.schemas.shopping.types.item import Item as ItemResponse
from ucp_sdk.models.schemas.shopping.types.line_item import (
  LineItem as LineItemResponse,
)
from ucp_sdk.models.schemas.shopping.types.order_confirmation import (
  OrderConfirmation,
)
from ucp_sdk.models.schemas.shopping.types.order_line_item import OrderLineItem
from ucp_sdk.models.schemas.shopping.types.postal_address import PostalAddress
from ucp_sdk.models.schemas.shopping.types.shipping_destination import (
  ShippingDestination as ShippingDestinationResponse,
)
from ucp_sdk.models.schemas.shopping.types.total import (
  Total as TotalResponse,
)

logger = logging.getLogger(__name__)


class CheckoutService:
  """Service for managing checkout sessions and orders."""

  def __init__(
    self,
    fulfillment_service: FulfillmentService,
    products_session: AsyncSession,
    transactions_session: AsyncSession,
    base_url: str,
  ):
    """Initialize CheckoutService."""
    self.fulfillment_service = fulfillment_service
    self.products_session = products_session
    self.transactions_session = transactions_session
    self.base_url = base_url.rstrip("/")

  def _compute_hash(
    self,
    operation: str,
    data: Any,
    resource_id: str | None = None,
  ) -> str:
    """Compute a hash of an idempotent operation's complete identity."""
    if isinstance(data, BaseModel):
      # Pydantic's optimized JSON dump
      # sort_keys is not supported in model_dump_json in Pydantic V2.
      # We dump to dict and use standard json.dumps for deterministic sorting.
      data = data.model_dump(mode="json")
    request_identity = {
      "operation": operation,
      "resource_id": resource_id,
      "data": data,
    }
    # sort_keys=True ensures deterministic hashing for dicts.
    json_str = json.dumps(request_identity, sort_keys=True)
    return hashlib.sha256(json_str.encode("utf-8")).hexdigest()

  async def create_checkout(
    self,
    checkout_req: UnifiedCheckoutCreateRequest,
    idempotency_key: str,
    platform_config: PlatformSchema | None = None,
  ) -> Checkout:
    """Create a new checkout session."""
    logger.info("Creating checkout session")

    # Idempotency Check
    request_hash = self._compute_hash("create_checkout", checkout_req)
    existing_record = await db.get_idempotency_record(
      self.transactions_session, idempotency_key
    )

    if existing_record:
      if existing_record.request_hash != request_hash:
        raise IdempotencyConflictError(
          "Idempotency key reused with different parameters"
        )
      # Return cached response
      return Checkout(**existing_record.response_body)
    cart_id = getattr(checkout_req, "cart_id", None)

    if cart_id:
      # Check if incomplete checkout already exists for this cart_id
      existing_checkouts = await db.get_checkouts_by_cart_id(
        self.transactions_session, cart_id
      )
      for data in existing_checkouts:
        if data.get("status") not in [
          CheckoutStatus.COMPLETED,
          CheckoutStatus.CANCELED,
        ]:
          logger.info(
            "Returning existing incomplete checkout for cart %s", cart_id
          )
          return Checkout(**data)

      # Load cart to initialize checkout
      cart_data = await db.get_cart_session(self.transactions_session, cart_id)
      if not cart_data or is_cart_expired(cart_data):
        raise ResourceNotFoundError(f"Cart session {cart_id} not found")

      from models import UnifiedCart as CartModel

      cart = CartModel(**cart_data)

      # Initialize from cart
      source_line_items = cart.line_items
      source_buyer = cart.buyer
      source_context = cart.context
      source_signals = cart.signals
      source_attribution = cart.attribution
      source_currency = cart.currency
      source_discounts = cart.discounts
    else:
      # Initialize from request
      source_line_items = checkout_req.line_items
      source_buyer = checkout_req.buyer
      source_context = checkout_req.context
      source_signals = checkout_req.signals
      source_attribution = checkout_req.attribution
      # `currency` carries `ucp_request: omit`, so the merchant determines it.
      source_currency = config.get_default_currency()
      source_discounts = checkout_req.discounts

    # `id` carries `ucp_request: omit`, so the server assigns it and never
    # takes it from the request. The generated CheckoutCreateRequest declares
    # no id field, but extra="allow" admits a client-sent `id` of any JSON
    # type as an extra attribute; reading it here propagated that raw value
    # into the response model, where a non-string raised an uncaught
    # ValidationError. Same defect class as the currency read fixed in #156.
    checkout_id = str(uuid.uuid4())

    # Map line items
    line_items = []
    for li in source_line_items:
      item_id = li.item.id
      quantity = li.quantity
      parent_id = getattr(li, "parent_id", None)
      # When converting from a cart, preserve the cart line item id.
      # On direct create, line item `id` carries `create: omit` so
      # the server assigns it.
      li_id = li.id if cart_id else str(uuid.uuid4())
      line_items.append(
        LineItemResponse(
          id=li_id,
          item=ItemResponse(
            id=item_id,
            title="",
            price=0,  # Will be set by recalculate_totals
          ),
          quantity=quantity,
          totals=[],
          parent_id=parent_id,
        )
      )

    # We exclude fields that the service explicitly manages or overrides, as
    # well as fields marked as `ucp_request: omit` in checkout.json
    # (continue_url, expires_at, messages, order) to ensure the server is the
    # authoritative source and client values do not bleed into the response.
    #
    # * Conflict Prevention: If we didn't exclude currency, id, or payment,
    #   passing them via **checkout_data while also specifying them as keyword
    #   arguments (e.g., currency=checkout_req.currency) would raise a
    #   TypeError: multiple values for keyword argument.
    # * Server Authority: Fields like status, totals, links, continue_url,
    #   expires_at, messages, and order are merchant-owned. We exclude them from
    #   the dumped data to ensure we start with a clean calculated state and
    #   client-supplied omit members are dropped.
    # * Model Transformation: ucp in the request is usually just version
    #   negotiation info, but in the response, it's a complex ResponseCheckout
    #   object with capability metadata. We exclude the request version to
    #   inject the full response object.
    checkout_data = checkout_req.model_dump(
      exclude={
        "line_items",
        "payment",
        "ucp",
        "currency",
        "id",
        "status",
        "totals",
        "links",
        "fulfillment",
        "buyer",
        "context",
        "signals",
        "attribution",
        "cart_id",
        "discounts",
        "continue_url",
        "expires_at",
        "messages",
        "order",
        # `platform` is derived from the UCP-Agent profile and passed as a
        # keyword below; a client-sent member would collide with it.
        "platform",
        # `ap2` reaches here for a different reason: it is not declared on the
        # create request, so a client value survives as an extra, and it IS a
        # declared field on the response model, so it is validated there. The
        # service never sets it, and the schema annotates it create: omit.
        "ap2",
      }
    )

    # Initialize fulfillment response
    fulfillment_resp = None
    if checkout_req.fulfillment:
      req_fulfillment = checkout_req.fulfillment
      resp_methods = []
      all_li_ids = [li.id for li in line_items]

      if req_fulfillment.methods:
        for method_req in req_fulfillment.methods:
          # Create Method Response
          method_id = getattr(method_req, "id", None) or str(uuid.uuid4())
          # `line_items[].id` and `fulfillment.groups[].line_item_ids` carry
          # `create: omit` (`fulfillment.methods[].line_item_ids` is
          # `create: optional` in v2026-04-08 and `create: omit` in
          # v2026-08-25): line item IDs are assigned by the server on create, so
          # client-supplied values are ignored and all checkout line items are
          # assigned directly.
          method_li_ids = list(all_li_ids)
          method_type = getattr(method_req, "type", "shipping")

          resp_groups = []
          if method_req.groups:
            for group_req in method_req.groups:
              group_id = (
                getattr(group_req, "id", None) or f"group_{uuid.uuid4()}"
              )
              group_li_ids = list(all_li_ids)

              resp_groups.append(
                FulfillmentGroup(
                  id=group_id,
                  line_item_ids=group_li_ids,
                  selected_option_id=getattr(
                    group_req, "selected_option_id", None
                  ),
                )
              )

          # Convert destinations if present (usually empty on create, but
          # handled for completeness)
          resp_destinations = []
          if method_req.destinations:
            for dest_req in method_req.destinations:
              # Assuming ShippingDestinationRequest can map to Response
              # structure or needs conversion. For create, we typically accept
              # ShippingDestinationRequest inside
              # FulfillmentMethodCreateRequest. We need to convert it to
              # FulfillmentDestinationResponse.
              # The request model structure is complex
              # (FulfillmentDestinationRequest -> ShippingDestinationRequest)
              # The response model is FulfillmentDestinationResponse ->
              # ShippingDestinationResponse

              resp_destinations.append(
                ShippingDestinationResponse(
                  id=getattr(dest_req, "id", None) or str(uuid.uuid4()),
                  address_country=dest_req.address_country,
                  postal_code=dest_req.postal_code,
                  address_region=dest_req.address_region,
                  address_locality=dest_req.address_locality,
                  street_address=dest_req.street_address,
                )
              )

          resp_methods.append(
            FulfillmentMethod(
              id=method_id,
              type=method_type,
              line_item_ids=method_li_ids,
              groups=resp_groups or None,
              destinations=resp_destinations or None,
              selected_destination_id=getattr(
                method_req, "selected_destination_id", None
              ),
            )
          )

      fulfillment_resp = FulfillmentResponseClass(methods=resp_methods)

    # The SDK enforces the totals contains cardinality (exactly one subtotal
    # and one total) on the response model. The server is the authority for
    # totals and computes them in _recalculate_totals below, but that runs
    # after construction. Seed a valid placeholder so the in-progress model
    # satisfies the constraint at construction; it is overwritten with the
    # authoritative amounts immediately. See python-sdk#57.
    checkout = Checkout(
      ucp=ResponseCheckout(
        version=config.get_server_version(),
        capabilities={
          "dev.ucp.shopping.checkout": [
            Response(
              name="dev.ucp.shopping.checkout",
              version=config.get_server_version(),
            )
          ]
        },
        payment_handlers=config.get_payment_handlers(),
      ),
      id=checkout_id,
      status=CheckoutStatus.IN_PROGRESS,
      currency=source_currency,
      line_items=line_items,
      totals=[
        {"type": "subtotal", "amount": 0},
        {"type": "total", "amount": 0},
      ],
      links=[],
      # Same request/response class collision as update_checkout below:
      # checkout_req.payment.instruments holds
      # payment_instrument_create_request.SelectedPaymentInstrument
      # instances, not the payment_instrument.SelectedPaymentInstrument the
      # response field declares. Dump to a dict first so PaymentResponse
      # parses it rather than rejecting a foreign model instance.
      payment=PaymentResponse(
        **checkout_req.payment.model_dump(exclude_none=True)
      )
      if checkout_req.payment
      else None,
      platform=platform_config,
      fulfillment=fulfillment_resp,
      buyer=source_buyer.model_dump(exclude_none=True)
      if source_buyer
      else None,
      context=source_context.model_dump(exclude_none=True)
      if source_context
      else None,
      signals=source_signals.model_dump(by_alias=True, exclude_none=True)
      if source_signals
      else None,
      attribution=dict(source_attribution) if source_attribution else None,
      cart_id=cart_id,
      discounts=source_discounts.model_dump(exclude_none=True)
      if source_discounts
      else None,
      **checkout_data,
    )

    # Validate inventory and recalculate totals (Server is authority)
    await self._enrich_and_recalculate(checkout)
    await self._validate_inventory(checkout)

    checkout.status = self._readiness_status(checkout)

    response_body = checkout.model_dump(
      mode="json", by_alias=True, exclude_none=True
    )

    # Persist checkout to Transactions DB
    await db.save_checkout(
      self.transactions_session,
      checkout.id,
      checkout.status,
      response_body,
    )

    # One commit that also resolves a CONCURRENT duplicate of this
    # key: a loser of the primary-key race is answered with the
    # winner's cached response, not a 500.
    cached = await db.commit_with_idempotency(
      self.transactions_session,
      idempotency_key,
      request_hash,
      201,  # Created
      response_body,
    )
    if cached is not None:
      return Checkout(**cached)

    return checkout

  async def get_checkout(
    self,
    checkout_id: str,
  ) -> Checkout:
    """Retrieve a checkout session."""
    # Log the request
    await db.log_request(
      self.transactions_session,
      method="GET",
      url=f"/checkout-sessions/{checkout_id}",
      checkout_id=checkout_id,
    )
    await self.transactions_session.commit()

    return await self._get_and_validate_checkout(checkout_id)

  async def update_checkout(
    self,
    checkout_id: str,
    checkout_req: UnifiedCheckoutUpdateRequest,
    idempotency_key: str,
    platform_config: PlatformSchema | None = None,
  ) -> Checkout:
    """Update a checkout session."""
    logger.info("Updating checkout session %s", checkout_id)

    # Idempotency Check
    request_hash = self._compute_hash(
      "update_checkout", checkout_req, resource_id=checkout_id
    )

    existing_record = await db.get_idempotency_record(
      self.transactions_session, idempotency_key
    )
    if existing_record:
      if existing_record.request_hash != request_hash:
        raise IdempotencyConflictError(
          "Idempotency key reused with different parameters"
        )
      return Checkout(**existing_record.response_body)

    # Log the request
    payload_dict = checkout_req.model_dump(mode="json")
    await db.log_request(
      self.transactions_session,
      method="PUT",
      url=f"/checkout-sessions/{checkout_id}",
      checkout_id=checkout_id,
      payload=payload_dict,
    )

    existing = await self._get_and_validate_checkout(checkout_id)
    self._ensure_modifiable(existing, "update")

    # Update existing with request data
    # This is a partial update logic
    if checkout_req.line_items:
      line_items = []
      for li_req in checkout_req.line_items:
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

    # `currency` carries `ucp_request: omit`, so the business determines it
    # and an update never takes it from the request. Reading it here also
    # raised AttributeError whenever a conformant platform omitted it, which
    # is the same defect as the create path.

    if checkout_req.payment:
      # checkout_req.payment.instruments holds
      # payment_instrument_update_request.SelectedPaymentInstrument
      # instances, a sibling of the response class
      # payment_instrument.SelectedPaymentInstrument that PaymentResponse
      # declares for the same field. Passing the request instances straight
      # through fails pydantic's model-type check (a different class, not a
      # dict), which raised an unhandled ValidationError -- a bare 500 --
      # whenever an update carried a non-empty instruments array. Dumping to
      # a dict first and letting PaymentResponse parse it mirrors how buyer,
      # context, signals, and discounts already cross this same request to
      # response boundary below and in create_checkout.
      existing.payment = PaymentResponse(
        **checkout_req.payment.model_dump(exclude_none=True)
      )

    if checkout_req.buyer:
      existing.buyer = checkout_req.buyer

    if hasattr(checkout_req, "fulfillment") and checkout_req.fulfillment:
      # Hierarchical fulfillment update
      logging.info(
        "Processing hierarchical fulfillment update for %s", checkout_id
      )

      # Fetch customer addresses if buyer is known
      customer_addresses = []
      if existing.buyer and existing.buyer.email:
        customer_addresses = await db.get_customer_addresses(
          self.transactions_session, existing.buyer.email
        )

      req_fulfillment = checkout_req.fulfillment
      resp_methods = []

      if req_fulfillment.methods:
        logging.info("Request has %d methods", len(req_fulfillment.methods))
        for m_req in req_fulfillment.methods:
          # Find matching existing method to preserve state
          existing_method = None
          if existing.fulfillment and existing.fulfillment.methods:
            existing_method = next(
              (
                m
                for m in existing.fulfillment.methods
                if m.id == getattr(m_req, "id", None)
              ),
              None,
            )
            # Fallback: If no ID in request, and only 1 existing method, match
            # it
            if (
              not existing_method
              and not getattr(m_req, "id", None)
              and len(existing.fulfillment.methods) == 1
            ):
              existing_method = existing.fulfillment.methods[0]

          # Resolve ID
          method_id = getattr(m_req, "id", None)
          if existing_method and not method_id:
            method_id = existing_method.id
          if not method_id:
            method_id = str(uuid.uuid4())

          method_type = getattr(m_req, "type", "shipping")
          req_method_li_ids = getattr(m_req, "line_item_ids", None)
          self._validate_line_item_ids(req_method_li_ids, existing.line_items)
          method_li_ids = (
            req_method_li_ids
            if req_method_li_ids is not None
            else [li.id for li in existing.line_items]
          )

          resp_destinations = []

          # Handle destinations
          if method_type == "shipping":
            if m_req.destinations:
              # Use provided destinations
              for dest_req in m_req.destinations:
                dest_data = dest_req.model_dump(exclude_none=True)

                # Persist addresses for known customers
                if existing.buyer and existing.buyer.email:
                  # Save and update ID
                  saved_id = await db.save_customer_address(
                    self.transactions_session,
                    existing.buyer.email,
                    dest_data,
                  )
                  # Adopt the stored key only when the platform supplied no id.
                  # The row key is internal. Echoing a different id back would
                  # leave selected_destination_id pointing at no destination,
                  # which stalls the checkout more quietly than the error this
                  # change removes.
                  if not dest_data.get("id"):
                    dest_data["id"] = saved_id

                resp_destinations.append(
                  ShippingDestinationResponse(**dest_data)
                )

            elif existing_method and existing_method.destinations:
              # Preserve existing destinations
              resp_destinations = existing_method.destinations
            elif customer_addresses:
              for addr in customer_addresses:
                resp_destinations.append(
                  ShippingDestinationResponse(
                    id=addr.id,
                    street_address=addr.street_address,
                    address_locality=addr.city,
                    address_region=addr.state,  # Map state to region
                    postal_code=addr.postal_code,
                    address_country=addr.country,
                  )
                )

          selected_dest_id = getattr(m_req, "selected_destination_id", None)

          # Handle groups
          resp_groups = []
          if m_req.groups:
            for g_req in m_req.groups:
              g_id = getattr(g_req, "id", None) or f"group_{uuid.uuid4()}"
              req_group_li_ids = getattr(g_req, "line_item_ids", None)
              self._validate_line_item_ids(
                req_group_li_ids, existing.line_items
              )
              g_li_ids = (
                req_group_li_ids
                if req_group_li_ids is not None
                else [li.id for li in existing.line_items]
              )
              resp_groups.append(
                FulfillmentGroup(
                  id=g_id,
                  line_item_ids=g_li_ids,
                  selected_option_id=getattr(g_req, "selected_option_id", None),
                )
              )
          elif (
            existing_method
            and existing_method.groups
            and selected_dest_id
            and selected_dest_id == existing_method.selected_destination_id
          ):
            prev_dest = next(
              (
                d
                for d in (existing_method.destinations or [])
                if d.id == existing_method.selected_destination_id
              ),
              None,
            )
            curr_dest = next(
              (d for d in resp_destinations if d.id == selected_dest_id),
              None,
            )
            if method_type != "shipping" or (
              prev_dest is not None
              and curr_dest is not None
              and prev_dest.model_dump(exclude_none=True)
              == curr_dest.model_dump(exclude_none=True)
            ):
              # Preserve existing groups only when not updating them and the
              # selected destination is non-null and unchanged.
              resp_groups = existing_method.groups

          # Construct the method response
          method_resp = FulfillmentMethod(
            id=method_id,
            type=method_type,
            line_item_ids=method_li_ids,
            groups=resp_groups or None,
            destinations=resp_destinations or None,
            selected_destination_id=selected_dest_id,
          )
          resp_methods.append(method_resp)

      existing.fulfillment = FulfillmentResponseClass(
        methods=resp_methods,
      )

    if getattr(checkout_req, "discounts", None):
      existing.discounts = checkout_req.discounts

    if platform_config:
      existing.platform = platform_config

    # Validate inventory and recalculate totals (Server is authority)
    await self._enrich_and_recalculate(existing)
    await self._validate_inventory(existing)

    existing.status = self._readiness_status(existing)

    response_body = existing.model_dump(
      mode="json", by_alias=True, exclude_none=True
    )

    await db.save_checkout(
      self.transactions_session,
      checkout_id,
      existing.status,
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
      return Checkout(**cached)
    return existing

  async def complete_checkout(
    self,
    checkout_id: str,
    payment: PaymentCreateRequest,
    idempotency_key: str,
    checkout_complete: CheckoutCompleteRequest | None = None,
  ) -> Checkout:
    """Complete a checkout session."""
    logger.info("Completing checkout session %s", checkout_id)

    # Idempotency Check
    # The whole request body is part of the request identity, so signals and
    # attribution are included through checkout_complete.
    combined_data = {
      "payment": payment.model_dump(mode="json"),
      "checkout_complete": checkout_complete.model_dump(mode="json")
      if checkout_complete
      else None,
    }
    request_hash = self._compute_hash(
      "complete_checkout", combined_data, resource_id=checkout_id
    )

    existing_record = await db.get_idempotency_record(
      self.transactions_session, idempotency_key
    )
    if existing_record:
      if existing_record.request_hash != request_hash:
        raise IdempotencyConflictError(
          "Idempotency key reused with different parameters"
        )
      return Checkout(**existing_record.response_body)

    # Log the request
    await db.log_request(
      self.transactions_session,
      method="POST",
      url=f"/checkout-sessions/{checkout_id}/complete",
      checkout_id=checkout_id,
      payload=combined_data,
    )

    checkout = await self._get_and_validate_checkout(checkout_id)
    # The read above waits for a concurrent writer, so the first request with
    # this key may have finished since the check at the top.
    replay = await self._replayed_checkout(idempotency_key, request_hash)
    if replay is not None:
      return replay
    self._ensure_modifiable(checkout, "complete")

    # Not ready_for_complete: place no order, return the current Checkout with
    # an error Message (a business outcome, so HTTP 200, not a 4xx).
    if not self._has_fulfillment_selection(checkout):
      checkout.messages = [
        *(checkout.messages or []),
        MessageError(
          type="error",
          code="missing",
          path="$.fulfillment",
          content=(
            "Fulfillment address and option must be selected before completion."
          ),
          severity="recoverable",
        ),
      ]
      response_body = checkout.model_dump(
        mode="json", by_alias=True, exclude_none=True
      )
      cached = await db.commit_with_idempotency(
        self.transactions_session,
        idempotency_key,
        request_hash,
        200,
        response_body,
      )
      return Checkout(**(cached or response_body))

    # Atomic Inventory Reservation + Order Completion
    try:
      for line in checkout.line_items:
        product_id = line.item.id
        # We verify product existence again (optional but good practice)
        if await db.get_product(self.products_session, product_id):
          success = await db.reserve_stock(
            self.transactions_session, product_id, line.quantity
          )
          if not success:
            # This rollback applies to the transaction_session
            await self.transactions_session.rollback()
            raise OutOfStockError(
              f"Item {product_id} is out of stock", status_code=409
            )
        else:
          # A line item references a product that no longer exists. Fail
          # loudly instead of silently skipping inventory reservation and
          # creating an order for a non-existent product. No prices are
          # re-derived here; this only enforces fail-closed completion.
          await self.transactions_session.rollback()
          raise InvalidRequestError(f"Product {product_id} not found")

      # Process Payment last, once every check has passed: a 4xx leaves no
      # idempotency record, so a payment taken before a failed check would be
      # taken again on each retry. A declined payment raises here, and the
      # rollback below releases the reservations above.
      #
      # This mock decides the payment in memory, so it can run inside the
      # transaction. A real gateway call is network I/O and must not be made
      # while the transaction holds the database's write lock: commit the
      # reservations first, charge with the gateway's idempotency key (or
      # answer `complete_in_progress` while the charge settles), then
      # complete the order or release the reservations.
      await self._process_payment(payment)

      checkout.status = CheckoutStatus.COMPLETED
      order_id = f"{uuid.uuid4()}"
      order_permalink_url = AnyUrl(f"{self.base_url}/orders/{order_id}")

      checkout.order = OrderConfirmation(
        id=order_id, permalink_url=order_permalink_url
      )
      response_body = checkout.model_dump(
        mode="json", by_alias=True, exclude_none=True
      )

      # Create and persist Order
      expectations = []
      if checkout.fulfillment and checkout.fulfillment.methods:
        for method in checkout.fulfillment.methods:
          selected_dest = None
          if method.selected_destination_id and method.destinations:
            for dest in method.destinations:
              if dest.id == method.selected_destination_id:
                selected_dest = PostalAddress(
                  street_address=dest.street_address,
                  address_locality=dest.address_locality,
                  address_region=dest.address_region,
                  postal_code=dest.postal_code,
                  address_country=dest.address_country,
                )
                break

          if method.groups:
            for group in method.groups:
              if getattr(group, "selected_option_id", None):
                options = getattr(group, "options", [])
                selected_opt = next(
                  (
                    o
                    for o in (options or [])
                    if o.id == group.selected_option_id
                  ),
                  None,
                )
                expectation_id = f"exp_{uuid.uuid4()}"

                exp_line_items = []
                for li in checkout.line_items:
                  if li.id in getattr(group, "line_item_ids", []):
                    exp_line_items.append(
                      ExpectationLineItem(id=li.id, quantity=li.quantity)
                    )
                # Fallback to all line items if none match
                # (e.g. tests using item_123)
                if not exp_line_items:
                  for li in checkout.line_items:
                    exp_line_items.append(
                      ExpectationLineItem(id=li.id, quantity=li.quantity)
                    )

                expectations.append(
                  Expectation(
                    id=expectation_id,
                    line_items=exp_line_items,
                    method_type=method.type,
                    destination=selected_dest,
                    description=getattr(
                      selected_opt, "title", "Standard Shipping"
                    ),
                  )
                )

      order_line_items = []

      for li in checkout.line_items:
        # Create Quantity object for OrderLineItem
        qty = order_line_item.Quantity(total=li.quantity, fulfilled=0)

        oli = OrderLineItem(
          id=li.id,
          item=li.item,
          quantity=qty,
          totals=li.totals,
          status="processing",
          parent_id=li.parent_id,
        )
        order_line_items.append(oli)

      version = config.get_server_version()
      order = Order(
        ucp=ResponseOrder(
          version=version,
          # An order response names the order capability, not the checkout
          # capabilities it was created from (overview.md, Response
          # Capability Selection).
          capabilities={
            "dev.ucp.shopping.order": [
              Response(
                name="dev.ucp.shopping.order",
                version=version,
              )
            ]
          },
        ),
        id=checkout.order.id,
        checkout_id=checkout.id,
        permalink_url=checkout.order.permalink_url,
        line_items=order_line_items,
        totals=checkout.totals,
        currency=checkout.currency,
        fulfillment=OrderFulfillment(expectations=expectations, events=[]),
      )

      await db.save_order(
        self.transactions_session,
        order.id,
        order.model_dump(mode="json", by_alias=True, exclude_none=True),
      )

      await db.save_checkout(
        self.transactions_session,
        checkout_id,
        checkout.status,
        response_body,
      )

      if checkout.cart_id:
        logger.info(
          "Clearing cart %s after checkout completion", checkout.cart_id
        )
        await db.delete_cart_session(
          self.transactions_session, checkout.cart_id
        )

      # Commit the inventory updates, the checkout status and the
      # idempotency record atomically, and resolve a CONCURRENT
      # duplicate of this key. A loser of the race returns the
      # WINNER's cached order and must return BEFORE the webhook
      # below: the winner has already delivered order_placed, and a
      # second delivery for one order would be worse than the 500
      # this replaces.
      cached = await db.commit_with_idempotency(
        self.transactions_session,
        idempotency_key,
        request_hash,
        200,
        response_body,
      )
      if cached is not None:
        return Checkout(**cached)

      # Notify webhook of order placement
      await self._notify_webhook(checkout, "order_placed")

    except Exception as e:
      await self.transactions_session.rollback()
      raise e

    return checkout

  async def _notify_webhook(self, checkout: Checkout, event_type: str) -> None:
    """Notifies the configured webhook of an order event.

    Per the UCP REST OpenAPI (``webhooks.orderEvent``), the request body is the
    order object itself (``#/components/schemas/order``). This sample also sends
    an ``X-Event-Type`` extension header, but it is not part of the UCP webhook
    contract and conforming receivers cannot require it. The body must always be
    a valid order, so no notification is sent when there is no order to deliver.

    Every delivery is RFC 9421-signed as this business (order.md, Webhook
    Signature Verification): ``UCP-Agent`` names our profile, and
    ``Content-Digest``/``Signature-Input``/``Signature`` cover the exact raw
    body bytes sent on the wire. Failed deliveries (transport errors or a
    5xx from the receiver) are retried with bounded exponential backoff
    (order.md: businesses MUST retry failed webhook deliveries); a 4xx is a
    permanent rejection and is not retried. Delivery failures are logged and
    never propagate into the order flow.
    """
    if not checkout.platform or not checkout.platform.webhook_url:
      return

    order_data = None
    if checkout.order and checkout.order.id:
      order_data = await db.get_order(
        self.transactions_session, checkout.order.id
      )

    if not order_data:
      logger.warning(
        "Skipping %s webhook for checkout %s: no order to deliver",
        event_type,
        checkout.id,
      )
      return

    webhook_url = str(checkout.platform.webhook_url)
    # Serialize exactly once: the signed Content-Digest and the wire body
    # must be the same bytes.
    body = json.dumps(order_data).encode("utf-8")
    webhook_id = str(uuid.uuid4())
    headers = {
      "Content-Type": "application/json",
      "X-Event-Type": event_type,
      "Webhook-Id": webhook_id,
      "Webhook-Timestamp": str(
        int(datetime.datetime.now(datetime.timezone.utc).timestamp())
      ),
      # A webhook POST is a state-changing request, so the signed-component
      # table requires idempotency-key (signatures.md). The event id doubles
      # as the key: retries carry the same value, letting the platform
      # deduplicate redelivered events.
      "Idempotency-Key": webhook_id,
      # Sign AS this business: the profile URL platforms fetch our
      # signing_keys[] from (order.md requires UCP-Agent on deliveries).
      "UCP-Agent": f'profile="{self.base_url}/.well-known/ucp"',
    }
    attempts = config.FLAGS.webhook_delivery_attempts
    backoff = config.FLAGS.webhook_retry_backoff_seconds
    try:
      key, kid = webhook_signer.signing_key()
      async with httpx.AsyncClient() as client:
        for attempt in range(1, attempts + 1):
          # Re-sign per attempt so the signature's `created` timestamp
          # reflects the actual send time of each delivery attempt.
          additions = ucp_signing.sign_request(
            key,
            kid,
            "POST",
            webhook_url,
            headers,
            body,
            extra_components=(
              "webhook-id",
              "webhook-timestamp",
              "x-event-type",
            ),
          )
          try:
            response = await client.post(
              webhook_url,
              content=body,
              headers={**headers, **additions},
              timeout=5.0,
            )
          except httpx.HTTPError as exc:
            failure = f"transport error: {exc}"
          else:
            if 200 <= response.status_code < 300:
              return
            failure = f"HTTP {response.status_code}"
            if response.status_code < 500:
              # The receiver rejected this delivery as invalid; retrying
              # the same request cannot succeed.
              logger.error(
                "Webhook delivery to %s permanently rejected (%s); "
                "not retrying",
                webhook_url,
                failure,
              )
              return
          if attempt < attempts:
            delay = backoff * (2 ** (attempt - 1))
            logger.warning(
              "Webhook delivery attempt %d/%d to %s failed (%s); "
              "retrying in %.2fs",
              attempt,
              attempts,
              webhook_url,
              failure,
              delay,
            )
            await asyncio.sleep(delay)
        logger.error(
          "Failed to deliver %s webhook to %s after %d attempts (%s)",
          event_type,
          webhook_url,
          attempts,
          failure,
        )
    except Exception as e:  # pylint: disable=broad-exception-caught
      logger.error("Failed to notify webhook at %s: %s", webhook_url, e)

  async def ship_order(self, order_id: str) -> None:
    """Simulate shipping an order and notifies the webhook."""
    order_data = await db.get_order(self.transactions_session, order_id)
    if not order_data:
      raise ResourceNotFoundError("Order not found")

    # Add shipping event to order
    if "fulfillment" not in order_data:
      order_data["fulfillment"] = {"events": []}
    if (
      "events" not in order_data["fulfillment"]
      or order_data["fulfillment"]["events"] is None
    ):
      order_data["fulfillment"]["events"] = []

    event_id = f"evt_{uuid.uuid4()}"
    occurred_at = datetime.datetime.now(datetime.timezone.utc).isoformat()

    # Ship-all-remaining (simulator policy, not a 2026-04-08 requirement):
    # each call ships every unit not yet fulfilled, so the appended event's
    # per-line quantities are exactly the counter increments for this call.
    # Lines with nothing remaining are excluded — the 2026-04-08
    # fulfillment_event.json schema requires each event quantity >= 1.
    shippable = []
    for line_item in order_data["line_items"]:
      quantity = line_item["quantity"]
      remaining = quantity["total"] - quantity.get("fulfilled", 0)
      if remaining > 0:
        shippable.append((line_item, remaining))

    # Zero-total lines can never appear in a shipment event (the 2026-04-08
    # fulfillment_event.json schema requires each event quantity >= 1), so
    # they are recorded as removed. This normalization runs even when
    # nothing ships, so an all-removed order still reflects it.
    status_changed = False
    for line_item in order_data["line_items"]:
      total = line_item["quantity"]["total"]
      if total == 0 and line_item.get("status") != "removed":
        line_item["status"] = "removed"
        status_changed = True

    if not shippable:
      # Nothing left to ship: no new shipment event and no invented
      # shipment quantities. Persist any status normalization above so the
      # stored order reflects removed lines; no webhook is emitted.
      if status_changed:
        await db.save_order(self.transactions_session, order_id, order_data)
        await self.transactions_session.commit()
      return

    line_items = [
      {
        "id": line_item["id"],
        "quantity": remaining,
      }
      for line_item, remaining in shippable
    ]

    # Keep the stored order self-consistent with its own event log: each
    # shipped line's `fulfilled` counter is incremented by exactly the
    # quantity the event records for it ("Quantity fulfilled in this
    # event", 2026-04-08 fulfillment_event.json). The 2026-04-08 status
    # derivation is descriptive text; this is reference-sample
    # self-consistency, not a spec-conformance claim.
    for line_item, remaining in shippable:
      quantity = line_item["quantity"]
      quantity["fulfilled"] = quantity.get("fulfilled", 0) + remaining
      line_item["status"] = "fulfilled"

    order_data["fulfillment"]["events"].append(
      {
        "id": event_id,
        "type": "shipped",
        "occurred_at": occurred_at,
        "line_items": line_items,
      }
    )

    await db.save_order(self.transactions_session, order_id, order_data)
    await self.transactions_session.commit()

    # Get checkout to find webhook_url
    checkout_id = order_data.get("checkout_id")
    if checkout_id:
      checkout = await self._get_and_validate_checkout(checkout_id)
      await self._notify_webhook(checkout, "order_shipped")

  async def cancel_checkout(
    self,
    checkout_id: str,
    idempotency_key: str,
  ) -> Checkout:
    """Cancel a checkout session."""
    logger.info("Canceling checkout session %s", checkout_id)

    # Idempotency Check
    # Payload is empty for cancel usually.
    request_hash = self._compute_hash(
      "cancel_checkout", {}, resource_id=checkout_id
    )

    existing_record = await db.get_idempotency_record(
      self.transactions_session, idempotency_key
    )
    if existing_record:
      if existing_record.request_hash != request_hash:
        raise IdempotencyConflictError(
          "Idempotency key reused with different parameters"
        )
      return Checkout(**existing_record.response_body)

    # Log the request
    await db.log_request(
      self.transactions_session,
      method="POST",
      url=f"/checkout-sessions/{checkout_id}/cancel",
      checkout_id=checkout_id,
    )

    checkout = await self._get_and_validate_checkout(checkout_id)
    # The read above waits for a concurrent writer, so the first request with
    # this key may have finished since the check at the top.
    replay = await self._replayed_checkout(idempotency_key, request_hash)
    if replay is not None:
      return replay
    self._ensure_modifiable(checkout, "cancel")

    checkout.status = CheckoutStatus.CANCELED
    response_body = checkout.model_dump(
      mode="json", by_alias=True, exclude_none=True
    )

    await db.save_checkout(
      self.transactions_session,
      checkout_id,
      checkout.status,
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
      return Checkout(**cached)
    return checkout

  async def get_order(
    self,
    order_id: str,
  ) -> dict[str, Any]:
    """Retrieve an order."""
    data = await db.get_order(self.transactions_session, order_id)
    if not data:
      raise ResourceNotFoundError("Order not found")
    return data

  async def update_order(
    self,
    order_id: str,
    order: dict[str, Any],
  ) -> dict[str, Any]:
    """Update an order."""
    # Verify existence
    await self.get_order(order_id)

    # Persist
    await db.save_order(
      self.transactions_session,
      order_id,
      order,
    )
    await self.transactions_session.commit()
    return order

  async def _get_and_validate_checkout(self, checkout_id: str) -> Checkout:
    """Retrieve a checkout session and validates its existence."""
    data = await db.get_checkout_session(self.transactions_session, checkout_id)
    if not data:
      raise ResourceNotFoundError("Checkout session not found")
    return Checkout(**data)

  async def _replayed_checkout(
    self, idempotency_key: str, request_hash: str
  ) -> Checkout | None:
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
    return Checkout(**record.response_body)

  def _ensure_modifiable(self, checkout: Checkout, action: str) -> None:
    """Ensure that the checkout is in a state that allows modification."""
    if checkout.status in [CheckoutStatus.COMPLETED, CheckoutStatus.CANCELED]:
      raise CheckoutNotModifiableError(
        f"Cannot {action} checkout in state '{checkout.status}'"
      )

  @staticmethod
  def _validate_line_item_ids(
    line_item_ids: list[str] | None, line_items: list[LineItemResponse]
  ) -> None:
    """Reject fulfillment line_item_ids that match no line item.

    An unknown id would otherwise be skipped silently when quoting shipping,
    so item-based promotions would not apply and the buyer would be charged
    a different total with no feedback.
    """
    known = {li.id for li in line_items}
    for li_id in line_item_ids or []:
      if li_id not in known:
        listed = ", ".join(f"{li.id} ({li.item.id})" for li in line_items)
        raise InvalidRequestError(
          f"Unknown line item '{li_id}'. Line items in this checkout: {listed}"
        )

  @staticmethod
  def _has_fulfillment_selection(checkout: Checkout) -> bool:
    """Return True if a fulfillment destination and option are selected."""
    if not checkout.fulfillment or not checkout.fulfillment.methods:
      return False
    for method in checkout.fulfillment.methods:
      if method.type == "shipping" and not method.selected_destination_id:
        continue
      if method.groups and any(
        g.selected_option_id
        and (
          g.options is None
          or any(o.id == g.selected_option_id for o in g.options)
        )
        for g in method.groups
      ):
        return True
    return False

  def _readiness_status(self, checkout: Checkout) -> CheckoutStatus:
    """Status to report: ready only if Complete Checkout would accept it."""
    if self._has_fulfillment_selection(checkout):
      return CheckoutStatus.READY_FOR_COMPLETE
    return CheckoutStatus.IN_PROGRESS

  async def _validate_inventory(
    self,
    checkout: Checkout,
  ) -> None:
    """Validate that all items in the checkout have sufficient stock."""
    for line in checkout.line_items:
      product_id = line.item.id
      qty_avail = await db.get_inventory(self.transactions_session, product_id)
      if qty_avail is None or qty_avail < line.quantity:
        raise OutOfStockError(f"Insufficient stock for item {product_id}")

  async def _enrich_and_recalculate(
    self,
    checkout: Checkout,
  ) -> None:
    """Enrich items from catalog and recalculate totals."""
    grand_total = 0

    for line in checkout.line_items:
      product_id = line.item.id
      product = await db.get_product(self.products_session, product_id)
      if not product:
        raise InvalidRequestError(f"Product {product_id} not found")

      # Use authoritative price and title from DB
      line.item.price = product.price
      line.item.title = product.title

      base_amount = product.price * line.quantity
      line.totals = [
        TotalResponse(type="subtotal", amount=base_amount),
        TotalResponse(type="total", amount=base_amount),
      ]
      grand_total += base_amount

    checkout.totals = []
    # Always include subtotal for clarity when other costs might be added
    checkout.totals.append(TotalResponse(type="subtotal", amount=grand_total))

    # Fulfillment Logic
    if checkout.fulfillment and checkout.fulfillment.methods:
      # Fetch promotions and rate-table state once for the loop
      promotions = await db.get_active_promotions(self.products_session)
      has_configured_rates = await db.has_any_shipping_rates(
        self.transactions_session
      )

      for method in checkout.fulfillment.methods:
        # 1. Identify Destination and Calculate Options
        # None means "not quoted"; [] means rates exist but none serve the
        # selected destination.
        calculated_options = None
        if method.type == "shipping" and method.selected_destination_id:
          selected_dest = None
          if method.destinations:
            for dest in method.destinations:
              if dest.id == method.selected_destination_id:
                selected_dest = dest
                break

          if selected_dest:
            logger.info(
              "Calculating options for country: %s (dest_id: %s)",
              selected_dest.address_country,
              method.selected_destination_id,
            )
            # Log all available destinations for debugging
            if method.destinations:
              logger.info(
                "Available destinations in method %s: %s",
                method.id,
                [f"{d.id} ({d.address_country})" for d in method.destinations],
              )
            try:
              # Map ShippingDestination to PostalAddress for service call
              # Using strong types from SDK
              address_obj = PostalAddress(
                street_address=selected_dest.street_address,
                address_locality=selected_dest.address_locality,
                address_region=selected_dest.address_region,
                postal_code=selected_dest.postal_code,
                address_country=selected_dest.address_country,
              )

              # Get options from service
              # We calculate based on the items in this method/group
              # For simplicity, passing method's line_item_ids if available,
              # else all.
              all_li_ids = [li.id for li in checkout.line_items]
              target_li_ids = (
                method.line_item_ids
                if method.line_item_ids is not None
                else all_li_ids
              )

              # Map Line Item IDs to Product IDs for the service
              target_product_ids = []
              for li_uuid in target_li_ids:
                li = next(
                  (item for item in checkout.line_items if item.id == li_uuid),
                  None,
                )
                if li:
                  target_product_ids.append(li.item.id)

              calculated_options_resp = (
                await self.fulfillment_service.calculate_options(
                  self.transactions_session,
                  address_obj,
                  promotions=promotions,
                  subtotal=grand_total,
                  line_item_ids=target_product_ids,
                )
              )
              if has_configured_rates or calculated_options_resp:
                calculated_options = calculated_options_resp
            except (ValueError, TypeError) as e:
              logging.error("Failed to calculate options: %s", e)
          else:
            available = ", ".join(
              d.id for d in method.destinations or [] if d.id
            )
            raise InvalidRequestError(
              "Unknown shipping destination "
              f"'{method.selected_destination_id}'. "
              f"Available destinations: {available or 'none'}"
            )

        # 2. Generate or Update Groups
        if method.selected_destination_id and not method.groups:
          # Generate new group
          group = FulfillmentGroup(
            id=f"group_{uuid.uuid4()}",
            line_item_ids=method.line_item_ids,
            options=calculated_options or [],
          )
          method.groups = [group]
        elif method.groups:
          # Update existing groups with fresh options
          for group in method.groups:
            # Refresh options if they changed due to address/item update,
            # including to [] when the new destination is not served.
            if calculated_options is not None:
              group.options = calculated_options

            # Recalculate Totals based on Group Selection
            if group.selected_option_id and group.options is not None:
              selected_opt = next(
                (o for o in group.options if o.id == group.selected_option_id),
                None,
              )
              if not selected_opt:
                offered = ", ".join(o.id for o in group.options) or "none"
                raise InvalidRequestError(
                  f"Unknown shipping option '{group.selected_option_id}'. "
                  f"Offered options: {offered}"
                )
              # Avoid double counting if already added.
              # Multiple groups can have costs.
              # We assume each group adds to the total.
              opt_total = next(
                (t.amount for t in selected_opt.totals if t.type == "total"),
                0,
              )
              grand_total += opt_total
              checkout.totals.append(
                TotalResponse(type="fulfillment", amount=opt_total)
              )

    # Discount Logic
    if not checkout.discounts:
      checkout.discounts = DiscountsObject()

    # The server is the authority for applied discounts (discount.json marks
    # applied as ucp_request:"omit"). _recalculate_totals runs on every
    # create/update, and a reloaded checkout already carries the applied
    # entries from the previous response. Rebuild the list from scratch,
    # mirroring how `totals` is rebuilt above, so entries do not accumulate
    # on every recalculation (e.g. an update that omits the discounts field).
    checkout.discounts.applied = None
    discount_warnings = []

    if checkout.discounts.codes:
      # Batch fetch discounts to avoid N+1 queries
      discounts = await db.get_discounts_by_codes(
        self.transactions_session, checkout.discounts.codes
      )
      # Create a map for easy lookup by code (preserving request order if
      # needed)
      # Codes are matched case-insensitively by business (discount.md);
      # the applied entry echoes the canonical stored code.
      discount_map = {d.code.upper(): d for d in discounts}
      # A code is applied at most once per checkout; repeats are reported
      # with discount_code_already_applied (discount.md) instead of
      # stacking the same discount again.
      seen_codes = set()

      for index, code in enumerate(checkout.discounts.codes):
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
            if checkout.discounts.applied is None:
              checkout.discounts.applied = []
            checkout.discounts.applied.append(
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
            # totals[] carries the signed effect on the receipt: negative for
            # a discount (total.json exclusiveMaximum: 0). applied[].amount
            # above stays positive as the magnitude (discount.md).
            checkout.totals.append(
              TotalResponse(type="discount", amount=-discount_amount)
            )

    checkout.messages = discount_rules.replace_discount_warnings(
      checkout.messages, discount_warnings
    )
    checkout.totals.append(TotalResponse(type="total", amount=grand_total))

  async def _process_payment(self, payment: PaymentCreateRequest) -> None:
    """Validate and process payment instruments."""
    instruments = payment.instruments
    if not instruments:
      raise InvalidRequestError("Missing payment instruments")

    # Defensive validation: this sample has no split-payments support and
    # processes only instruments[0], so reject multi-instrument submissions
    # instead of silently ignoring the extra instruments behind a 200
    # "completed" a platform could misread as "all instruments processed".
    # Version note: the sample advertises UCP 2026-04-08 (ucp-sdk 0.4.6),
    # which imposes no normative instrument-cardinality rule; the
    # Instrument Cardinality MUST ("exactly one payment instrument unless
    # the dev.ucp.common.payment.split_payments capability is active",
    # rejected with payment_failed) was introduced by spec PR #409 and
    # first released in spec v2026-08-25. This guard is a
    # defensive-validation / newer-spec-alignment improvement, NOT
    # enforcement of a 2026-04-08 requirement.
    if len(instruments) > 1:
      raise PaymentFailedError(
        "Multiple payment instruments submitted, but split payments "
        "are not supported",
        code="payment_failed",
      )

    # In 01-23 SDK, selected_instrument_id is removed.
    # We process the first provided instrument.
    selected_instrument = instruments[0]

    handler_id = getattr(selected_instrument, "handler_id", None)
    if not handler_id:
      raise InvalidRequestError("Missing handler_id in instrument")

    credential = getattr(selected_instrument, "credential", None)
    if not credential:
      raise InvalidRequestError("Missing credentials in instrument")

    # If it's a RootModel (like PaymentCredential), unwrap it to get the actual
    # credential data
    if hasattr(credential, "root"):
      credential = credential.root

    token = None

    if credential.type == "card":
      # Handle card details
      number = getattr(credential, "number", "unknown")
      if number is not None and not isinstance(number, str):
        raise InvalidRequestError("Card number must be a string")
      logger.info(
        "Processing card payment for card ending in %s",
        number[-4:] if number else "unknown",
      )
      return
    elif credential.type == "token":
      token = getattr(credential, "token", None)
    elif isinstance(credential, dict):
      type_val = credential.get("type")
      if type_val == "card":
        number = credential.get("number", "unknown")
        if number is not None and not isinstance(number, str):
          raise InvalidRequestError("Card number must be a string")
        logger.info(
          "Processing card payment for card ending in %s",
          number[-4:] if number else "unknown",
        )
        return
      elif type_val == "token":
        token = credential.get("token")
    else:
      # Fallback for unknown types if model validation allowed extras or
      # different types
      logger.warning("Unknown credential type: %s", type(credential))
      token = getattr(credential, "token", None)

    if handler_id == "mock_payment_handler":
      if token == "success_token":
        return  # Success
      elif token == "fail_token":
        raise PaymentFailedError(
          "Payment Failed: Insufficient Funds (Mock)",
          code="INSUFFICIENT_FUNDS",
        )
      elif token == "fraud_token":
        raise PaymentFailedError(
          "Payment Failed: Fraud Detected (Mock)",
          code="FRAUD_DETECTED",
          status_code=403,
        )
      else:
        raise PaymentFailedError(
          f"Unknown mock token: {token}", code="UNKNOWN_TOKEN"
        )
    elif handler_id == "google_pay":
      # Accept any token for now, or specific ones
      return
    elif handler_id == "shop_pay":
      # For shop_pay, we expect a 'shop_token' credential type.
      # Since we don't have a real backend, we accept it if present.
      # The token value validation logic is similar to mock_payment_handler
      # for this test. Or just accept any token.
      return
    else:
      # Unknown handler
      raise InvalidRequestError(f"Unsupported payment handler: {handler_id}")
