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
import ipaddress
import logging
import re
import time
from typing import Annotated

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
_PROFILE_VERSION_NEGATIVE_CACHE_TTL_SECONDS = 15.0
_PROFILE_VERSION_CACHE_MAX_ENTRIES = 256
# Each entry is (version, {capability name: versions}); the map is None when
# the profile lists no readable capabilities.
_ProfileEntry = tuple[str, dict[str, frozenset[str]] | None]
_PROFILE_VERSION_CACHE: dict[
  tuple[str, bool, bool], tuple[float, _ProfileEntry | None]
] = {}
_CHECKOUT_CAPABILITY = "dev.ucp.shopping.checkout"


def clear_profile_version_cache() -> None:
  """Clear cached UCP-Agent profile versions (for tests)."""
  _PROFILE_VERSION_CACHE.clear()


def _cache_profile_version(
  key: tuple[str, bool, bool], version: _ProfileEntry | None, ttl: float
) -> None:
  """Store a positive or negative profile version entry in the bounded cache."""
  now = time.monotonic()
  if (
    key not in _PROFILE_VERSION_CACHE
    and len(_PROFILE_VERSION_CACHE) >= _PROFILE_VERSION_CACHE_MAX_ENTRIES
  ):
    expired = [
      k for k, (exp, _) in _PROFILE_VERSION_CACHE.items() if exp <= now
    ]
    for expired_key in expired:
      _PROFILE_VERSION_CACHE.pop(expired_key, None)
    while len(_PROFILE_VERSION_CACHE) >= _PROFILE_VERSION_CACHE_MAX_ENTRIES:
      _PROFILE_VERSION_CACHE.pop(next(iter(_PROFILE_VERSION_CACHE)), None)
  _PROFILE_VERSION_CACHE[key] = (now + ttl, version)


def _is_loopback_host(hostname: str | None) -> bool:
  """Return True when `hostname` refers to the local loopback interface."""
  if not hostname:
    return False
  normalized = hostname.strip().lower().rstrip(".")
  if normalized == "localhost" or normalized.endswith(".localhost"):
    return True
  try:
    return ipaddress.ip_address(normalized).is_loopback
  except ValueError:
    return False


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

  match = _PROFILE_URL_RE.search(headers.get("ucp-agent", ""))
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
    keyid = await ucp_signing.verify_request_from_profile(
      request.method,
      headers.get("host", ""),
      request.url.path,
      request.url.query,
      headers,
      body,
      match.group(1),
      allow_insecure=config.FLAGS.allow_insecure_profile_urls,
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
  # Verify request signatures before version negotiation so enforced mode
  # rejects unsigned/invalid requests and disallowed signer URLs before any
  # outbound profile fetch for version negotiation.
  await verify_signature(request)
  await validate_ucp_headers(
    ucp_agent,
    request_hostname=request.url.hostname,
    requires_checkout=request.url.path.startswith("/checkout-sessions"),
  )
  return CommonHeaders(
    x_api_key=x_api_key,
    ucp_agent=ucp_agent,
    request_signature=request_signature,
    request_id=request_id,
  )


async def _fetch_agent_profile_version(
  profile_url: str, *, request_hostname: str | None = None
) -> str | None:
  """Return `ucp.version` from the platform's UCP-Agent profile, or None."""
  entry = await _fetch_agent_profile(
    profile_url, request_hostname=request_hostname
  )
  return entry[0] if entry else None


def _capability_versions(ucp: dict) -> dict[str, frozenset[str]] | None:
  """Return each listed capability's versions, or None if unreadable."""
  capabilities = ucp.get("capabilities")
  if isinstance(capabilities, dict):
    entries = [
      (name, e)
      for name, items in capabilities.items()
      if isinstance(items, list)
      for e in items
    ]
  elif isinstance(capabilities, list):
    entries = [(c.get("name"), c) for c in capabilities if isinstance(c, dict)]
  else:
    return None
  versions: dict[str, set[str]] = {}
  for name, entry in entries:
    if isinstance(name, str) and isinstance(entry, dict):
      version = entry.get("version")
      if isinstance(version, str):
        versions.setdefault(name, set()).add(version.strip())
  return {name: frozenset(v) for name, v in versions.items()}


async def _fetch_agent_profile(
  profile_url: str, *, request_hostname: str | None = None
) -> _ProfileEntry | None:
  """Fetch and cache `ucp.version` and capability versions from the profile.

  Enforces the same URL and SSRF checks as ``ucp_signing`` (permitting a
  loopback target when ``--allow_insecure_profile_urls`` is enabled or when
  the incoming request itself targets the loopback interface, matching
  overview/index.md Fetching rule 7). Returns the trimmed version string
  and capability versions when the profile is reachable and carries a
  non-blank string ``ucp.version``, or None when disallowed, unreachable,
  or missing.
  """
  allow_insecure = bool(config.FLAGS.allow_insecure_profile_urls)
  allow_loopback = _is_loopback_host(request_hostname)
  cache_key = (profile_url, allow_insecure, allow_loopback)

  cached = _PROFILE_VERSION_CACHE.get(cache_key)
  if cached and cached[0] > time.monotonic():
    return cached[1]

  try:
    ucp_signing._assert_profile_url_allowed(
      profile_url,
      allow_insecure=allow_insecure,
      allow_loopback=allow_loopback,
    )
  except ucp_signing.SignatureError as exc:
    logger.warning(
      "Skipping UCP-Agent profile fetch for version negotiation (%s: %s)",
      exc.code,
      exc.message,
    )
    _cache_profile_version(
      cache_key, None, _PROFILE_VERSION_NEGATIVE_CACHE_TTL_SECONDS
    )
    return None

  # Construct the client outside the try block (matching ucp_signing.py) so a
  # malformed server proxy environment variable surfaces loudly rather than
  # being swallowed as a client fetch failure.
  client = httpx.AsyncClient(follow_redirects=False)
  try:
    async with client:
      response = await client.get(profile_url, timeout=2.0)
  except (httpx.HTTPError, httpx.InvalidURL, UnicodeError) as exc:
    logger.warning(
      "Could not fetch UCP-Agent profile %s for version negotiation: %s",
      profile_url,
      exc,
    )
    _cache_profile_version(
      cache_key, None, _PROFILE_VERSION_NEGATIVE_CACHE_TTL_SECONDS
    )
    return None

  if response.status_code != 200:
    logger.warning(
      "UCP-Agent profile %s returned HTTP %d during version negotiation",
      profile_url,
      response.status_code,
    )
    _cache_profile_version(
      cache_key, None, _PROFILE_VERSION_NEGATIVE_CACHE_TTL_SECONDS
    )
    return None

  try:
    document = response.json()
  except (ValueError, RecursionError) as exc:
    logger.warning(
      "UCP-Agent profile %s is not valid JSON: %s", profile_url, exc
    )
    _cache_profile_version(
      cache_key, None, _PROFILE_VERSION_NEGATIVE_CACHE_TTL_SECONDS
    )
    return None

  ucp = document.get("ucp") if isinstance(document, dict) else None
  raw_version = ucp.get("version") if isinstance(ucp, dict) else None
  if not isinstance(raw_version, str) or not raw_version.strip():
    _cache_profile_version(
      cache_key, None, _PROFILE_VERSION_NEGATIVE_CACHE_TTL_SECONDS
    )
    return None

  entry = (raw_version.strip(), _capability_versions(ucp))
  _cache_profile_version(cache_key, entry, _PROFILE_VERSION_CACHE_TTL_SECONDS)
  return entry


async def validate_ucp_headers(
  ucp_agent: str,
  *,
  request_hostname: str | None = None,
  requires_checkout: bool = False,
):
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
  agent_capabilities: dict[str, frozenset[str]] | None = None
  profile_match = _PROFILE_URL_RE.search(ucp_agent)
  if profile_match:
    entry = await _fetch_agent_profile(
      profile_match.group(1), request_hostname=request_hostname
    )
    if entry:
      agent_version, agent_capabilities = entry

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

  # Request-Time Validation step 3: refuse only when the platform lists
  # checkout and shares no version of it; an absent checkout stays lenient.
  checkout_versions = (agent_capabilities or {}).get(_CHECKOUT_CAPABILITY)
  if (
    requires_checkout
    and checkout_versions
    and server_version not in checkout_versions
  ):
    raise UcpError(
      "The platform profile lists dev.ucp.shopping.checkout only at"
      f" {', '.join(sorted(checkout_versions))}; this merchant implements"
      f" {server_version}.",
      code="capabilities_incompatible",
      status_code=200,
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
