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

"""FastAPI dependencies for the UCP server.

This module contains dependency injection logic for FastAPI endpoints,
including:
- Header validation (UCP-Agent, Idempotency-Key).
- RFC 9421 request-signature verification (UCP-Agent key discovery).
- Service instantiation (CheckoutService, FulfillmentService).
- Database session management (Products and Transactions DBs).
"""

from collections.abc import AsyncGenerator
import logging
import re
import time
from typing import Annotated
from urllib.parse import urlsplit

import config
import db
from enums import ErrorSeverity
from exceptions import UcpError
from exceptions import UcpVersionError
from fastapi import Depends
from fastapi import Header
from fastapi import HTTPException
from fastapi import Request
import httpx
from pydantic import BaseModel
from services.cart_service import CartService
from services.checkout_service import CheckoutService
from services.fulfillment_service import FulfillmentService
from sqlalchemy.ext.asyncio import AsyncSession
import ucp_signing
from ucp_version import parse_ucp_version

logger = logging.getLogger(__name__)

_PROFILE_URL_RE = re.compile(r'(?:^|[;\s,])profile="([^"]+)"')
_PROFILE_VERSION_CACHE_TTL_SECONDS = 60.0
_PROFILE_VERSION_CACHE: dict[str, tuple[float, str]] = {}


def clear_profile_version_cache() -> None:
  """Clear cached UCP-Agent profile versions (for tests)."""
  _PROFILE_VERSION_CACHE.clear()


class CommonHeaders(BaseModel):
  """Common headers used in UCP requests."""

  x_api_key: str | None = None
  ucp_agent: str
  request_signature: str | None = None
  request_id: str


def _signature_error(exc: ucp_signing.SignatureError) -> UcpError:
  """Wrap a SignatureError as a UcpError so it renders the UCP envelope.

  Raising ``UcpError`` routes the failure through the handler this server
  already uses for its other protocol-level rejections, which answers with
  ``error_response.json``: a ``ucp`` object carrying ``status: "error"`` plus
  a ``messages[]`` of ``message_error.json``, each entry carrying ``code`` and
  ``content``.

  The severity is unrecoverable because no resource exists to act on when a
  request is turned away at the signature layer, which is the definition
  ``message_error.json`` gives for that value.
  """
  return UcpError(
    message=exc.message,
    code=exc.code,
    status_code=exc.status_code,
    severity=ErrorSeverity.UNRECOVERABLE,
  )


async def verify_signature(request: Request) -> None:
  """Verify an inbound request's RFC 9421 signature per the UCP spec.

  The signer's public keys are discovered from the ``UCP-Agent`` header's
  profile URL (its ``signing_keys[]``). Behaviour depends on
  ``--require_signatures``:

  * When set, a missing or invalid signature is rejected with the spec's
    error code (401 ``signature_missing`` / ``signature_invalid`` /
    ``key_not_found``, 400 ``digest_mismatch`` / ``algorithm_unsupported``,
    etc.).
  * When unset (the default), signatures are still verified when present and
    the outcome is logged, but unsigned or invalid requests are allowed. This
    keeps the sample interoperable with clients that do not yet sign.

  No profile fetch occurs unless a ``Signature-Input`` header is present, so
  unsigned traffic incurs no extra work.

  Args:
    request: The incoming request.

  Raises:
    UcpError: With the UCP error envelope when enforcement is on and
      verification fails.

  """
  headers = {k.lower(): v for k, v in request.headers.items()}
  enforcing = config.FLAGS.require_signatures

  if "signature-input" not in headers or "signature" not in headers:
    if enforcing:
      raise _signature_error(
        ucp_signing.SignatureError(
          "signature_missing", 401, "Request signature is required"
        )
      )
    logger.debug("No request signature present; skipping verification")
    return

  match = re.search(r'profile="([^"]+)"', headers.get("ucp-agent", ""))
  if not match:
    exc = ucp_signing.SignatureError(
      "signature_invalid",
      401,
      "UCP-Agent profile URL is required to resolve the signing key",
    )
    if enforcing:
      raise _signature_error(exc)
    logger.warning("Cannot verify signature: %s", exc.message)
    return

  body = await request.body()
  try:
    keys = await ucp_signing.fetch_signing_keys(
      match.group(1),
      allow_insecure=config.FLAGS.allow_insecure_profile_urls,
    )
    keyid = ucp_signing.verify_request(
      request.method,
      headers.get("host", ""),
      request.url.path,
      request.url.query,
      headers,
      body,
      keys,
    )
  except ucp_signing.SignatureError as exc:
    if enforcing:
      raise _signature_error(exc) from exc
    logger.warning(
      "Request signature verification failed (%s: %s); allowing because "
      "--require_signatures is not set",
      exc.code,
      exc.message,
    )
    return
  logger.info(
    "RFC 9421 signature verified (keyid=%s, profile=%s)",
    keyid,
    match.group(1),
  )


async def common_headers(
  request: Request,
  x_api_key: str | None = Header(None),
  ucp_agent: str = Header(...),
  request_signature: str | None = Header(None),
  request_id: str = Header(...),
) -> CommonHeaders:
  """Extract and validate common headers, verifying any request signature."""
  await validate_ucp_headers(ucp_agent)
  await verify_signature(request)
  return CommonHeaders(
    x_api_key=x_api_key,
    ucp_agent=ucp_agent,
    request_signature=request_signature,
    request_id=request_id,
  )


async def _fetch_agent_profile_version(profile_url: str) -> str | None:
  """Fetch and cache `ucp.version` from the platform's UCP-Agent profile.

  Returns the declared version string when the profile is reachable and
  carries a non-blank string `ucp.version`, or None when the URL is
  malformed, unreachable, or omits `ucp.version`.
  """
  cached = _PROFILE_VERSION_CACHE.get(profile_url)
  if cached and cached[0] > time.monotonic():
    return cached[1]

  try:
    parsed = urlsplit(profile_url)
    _ = parsed.port
  except ValueError:
    logger.warning("Ignoring malformed UCP-Agent profile URL: %r", profile_url)
    return None
  if parsed.scheme not in ("http", "https") or not parsed.hostname:
    logger.warning(
      "Ignoring unsupported UCP-Agent profile URL: %r", profile_url
    )
    return None

  try:
    async with httpx.AsyncClient(follow_redirects=False) as client:
      response = await client.get(profile_url, timeout=2.0)
  except (httpx.HTTPError, httpx.InvalidURL, UnicodeError) as exc:
    logger.warning(
      "Could not fetch UCP-Agent profile %s for version negotiation: %s",
      profile_url,
      exc,
    )
    return None

  if response.status_code != 200:
    logger.warning(
      "UCP-Agent profile %s returned HTTP %d during version negotiation",
      profile_url,
      response.status_code,
    )
    return None

  try:
    document = response.json()
  except (ValueError, RecursionError) as exc:
    logger.warning(
      "UCP-Agent profile %s is not valid JSON: %s", profile_url, exc
    )
    return None

  ucp = document.get("ucp") if isinstance(document, dict) else None
  version = ucp.get("version") if isinstance(ucp, dict) else None
  if not isinstance(version, str) or not version.strip():
    return None

  _PROFILE_VERSION_CACHE[profile_url] = (
    time.monotonic() + _PROFILE_VERSION_CACHE_TTL_SECONDS,
    version,
  )
  return version


async def validate_ucp_headers(ucp_agent: str):
  """Validate UCP headers and version negotiation."""
  server_version = config.get_server_version()
  try:
    server_date = parse_ucp_version(server_version)
  except UcpVersionError as exc:
    raise UcpError("Server version configuration is invalid") from exc

  # Per overview/index.md (Request-Time Validation), the platform declares its
  # protocol version via `ucp.version` in the profile referenced by
  # `UCP-Agent: profile="<uri>"`. Fall back to the legacy `version=` header
  # parameter when no profile version could be fetched, and otherwise default
  # to the server version.
  agent_version: str | None = None
  profile_match = _PROFILE_URL_RE.search(ucp_agent)
  if profile_match:
    agent_version = await _fetch_agent_profile_version(profile_match.group(1))

  if agent_version is None:
    version_match = re.search(
      r"(?:^|;)\s*version=(?:\"([^\"]+)\"|([^;]+))", ucp_agent, re.IGNORECASE
    )
    if version_match:
      agent_version = (version_match.group(1) or version_match.group(2)).strip()

  if agent_version is None:
    return

  agent_date = parse_ucp_version(agent_version)
  if agent_date > server_date:
    raise UcpVersionError(
      message=(
        f"Version {agent_version} is not supported. This merchant"
        f" implements version {server_version}."
      ),
      code="version_unsupported",
      status_code=422,
    )


async def idempotency_header(
  idempotency_key: str = Header(...),
) -> str:
  """Extract the Idempotency-Key header."""
  return idempotency_key


async def verify_simulation_secret(
  simulation_secret: str | None = Header(None, alias="Simulation-Secret"),
) -> None:
  """Verify the secret for simulation endpoints."""
  expected_secret = config.FLAGS.simulation_secret
  if not expected_secret:
    raise HTTPException(
      status_code=500, detail="Simulation secret not configured"
    )

  if not simulation_secret or simulation_secret != expected_secret:
    raise HTTPException(status_code=403, detail="Invalid Simulation Secret")


def get_fulfillment_service() -> FulfillmentService:
  """Dependency provider for FulfillmentService."""
  return FulfillmentService()


async def get_products_db() -> AsyncGenerator[AsyncSession, None]:
  """Dependency provider for Products DB session."""
  async with db.manager.products_session_factory() as session:
    yield session


async def get_transactions_db() -> AsyncGenerator[AsyncSession, None]:
  """Dependency provider for Transactions DB session."""
  async with db.manager.transactions_session_factory() as session:
    yield session


def get_checkout_service(
  request: Request,
  fulfillment_service: Annotated[
    FulfillmentService, Depends(get_fulfillment_service)
  ],
  products_session: Annotated[AsyncSession, Depends(get_products_db)],
  transactions_session: Annotated[AsyncSession, Depends(get_transactions_db)],
) -> CheckoutService:
  """Dependency provider for CheckoutService."""
  return CheckoutService(
    fulfillment_service,
    products_session,
    transactions_session,
    str(request.base_url),
  )


def get_cart_service(
  request: Request,
  products_session: Annotated[AsyncSession, Depends(get_products_db)],
  transactions_session: Annotated[AsyncSession, Depends(get_transactions_db)],
) -> CartService:
  """Dependency provider for CartService."""
  return CartService(
    products_session,
    transactions_session,
    str(request.base_url),
  )
