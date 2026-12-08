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

"""RFC 9421 HTTP Message Signatures for UCP, using the default UCP profile.

This module implements what the UCP `signatures.md` specification actually
requires for platform-to-business request signing and verification:

* RFC 9421 signature base construction and the UCP covered-component set.
* RFC 9530 `Content-Digest` over the raw body bytes (`sha-256`).
* ECDSA P-256 (`ES256`) verification with fixed-width raw `r||s` signatures
  (RFC 9421 Section 3.3.4) -- never ASN.1/DER -- and Ed25519 (RFC 8032).
* Signer public-key discovery from the `UCP-Agent` profile's `signing_keys[]`.
* WBA-shape (dual-audience) signatures: the `key` component parameter (RFC 9421
  Section 2.1.2) for `signature-agent`, and the RFC 7638 `keyid` binding.

Only the encoding and canonicalization are implemented here; every
cryptographic primitive comes from the `cryptography` package. The module is
deliberately small and readable so it can double as a reference for
implementers building their own UCP signature layer.
"""

import asyncio
import base64
import hashlib
import ipaddress
import json
import logging
import re
import socket
import time
from urllib.parse import urlsplit

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.asymmetric import ed25519
from cryptography.hazmat.primitives.asymmetric.utils import encode_dss_signature
import httpx

logger = logging.getLogger(__name__)

# Public keys resolved from a signer profile are cached for this many seconds.
_KEY_CACHE_TTL_SECONDS = 300
# Minimum TTL floor (overview/index.md, Fetching Rules 4 and 6); caps forced
# refreshes on an unknown kid to at most once per floor window per origin.
_KEY_CACHE_TTL_FLOOR_SECONDS = 60
_KEY_CACHE: dict[str, tuple[float, list[dict]]] = {}
_ORIGIN_REFRESH_UNTIL: dict[tuple[str, str, int], float] = {}
_INFLIGHT_FETCHES: dict[tuple[str, bool], asyncio.Task[list[dict]]] = {}

# Curve -> (JWA algorithm name, coordinate byte length). ES384 is intentionally
# omitted: the spec lists it as OPTIONAL and the baseline every verifier MUST
# support is ES256.
_EC_CURVES = {
  "P-256": ("ES256", 32),
}

# RFC 7638 Section 3.2: the required members of each key type, in the
# lexicographic order the thumbprint input uses.
_THUMBPRINT_MEMBERS = {
  "EC": ("crv", "kty", "x", "y"),
  "OKP": ("crv", "kty", "x"),
  "RSA": ("e", "kty", "n"),
}

# An RFC 8941 Dictionary member key, at the start of a member.
_SF_KEY = re.compile(r"[a-z*][a-z0-9_\-.*]*")


class SignatureError(Exception):
  """A signature or profile-resolution failure with UCP wire semantics.

  Attributes:
    code: The UCP error code (e.g. ``signature_invalid``).
    status_code: The HTTP status the spec maps that code to.
    message: A human-readable explanation for logs and error bodies.

  """

  def __init__(self, code: str, status_code: int, message: str) -> None:
    """Store the UCP error code, HTTP status, and message."""
    super().__init__(message)
    self.code = code
    self.status_code = status_code
    self.message = message


def _b64u_decode(value: str) -> bytes:
  """Decode base64url text without requiring padding."""
  return base64.urlsafe_b64decode(value + "=" * (-len(value) % 4))


def _b64u_encode(data: bytes) -> str:
  """Encode bytes as base64url text without padding."""
  return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def content_digest(body: bytes) -> str:
  """Return the RFC 9530 ``Content-Digest`` value for the raw body bytes.

  Args:
    body: The exact bytes of the message body as they appear on the wire.

  Returns:
    A structured-field dictionary value of the form ``sha-256=:<base64>:``.

  """
  digest = hashlib.sha256(body).digest()
  return "sha-256=:" + base64.b64encode(digest).decode("ascii") + ":"


def content_digest_matches(header_value: str, body: bytes) -> bool:
  """Check whether a ``Content-Digest`` header covers the given body.

  Only the ``sha-256`` member is inspected; other digest algorithms in the
  dictionary are ignored, matching the spec's requirement to use ``sha-256``.

  Args:
    header_value: The received ``Content-Digest`` header value.
    body: The raw body bytes to compare against.

  Returns:
    True when the header carries a ``sha-256`` member equal to the digest of
    ``body``.

  """
  want = hashlib.sha256(body).digest()
  for member in _sf_split(header_value, ","):
    key, _, val = member.partition("=")
    if key.strip() != "sha-256":
      continue
    val = val.strip()
    if not (val.startswith(":") and val.endswith(":")):
      return False
    try:
      return base64.b64decode(val[1:-1], validate=True) == want
    except (ValueError, TypeError):
      return False
  return False


def _sf_split(value: str, seps: str) -> list[str]:
  """Split a structured-field string on top-level separators.

  Quoted strings and inner lists are treated as opaque, which is enough of
  RFC 8941 to parse ``Signature`` and ``Signature-Input`` headers.

  Args:
    value: The structured-field string.
    seps: Separator characters to split on at the top level.

  Returns:
    The list of trimmed, non-empty segments.

  """
  out: list[str] = []
  cur: list[str] = []
  depth = 0
  quote = False
  i = 0
  while i < len(value):
    c = value[i]
    if quote:
      cur.append(c)
      if c == "\\" and i + 1 < len(value):
        cur.append(value[i + 1])
        i += 1
      elif c == '"':
        quote = False
    elif c == '"':
      quote = True
      cur.append(c)
    elif c == "(":
      depth += 1
      cur.append(c)
    elif c == ")":
      depth -= 1
      cur.append(c)
    elif c in seps and depth == 0:
      out.append("".join(cur).strip())
      cur = []
    else:
      cur.append(c)
    i += 1
  tail = "".join(cur).strip()
  if tail:
    out.append(tail)
  return out


def parse_signature_input(value: str) -> dict | None:
  """Parse a ``Signature-Input`` header into per-label descriptors.

  Args:
    value: The ``Signature-Input`` header value.

  Returns:
    A mapping ``{label: {"raw", "components", "component_keys", "unsupported",
    "params"}}`` where ``raw`` is the member value verbatim (what
    ``@signature-params`` must echo), ``components`` are the unquoted component
    names, ``component_keys`` holds each component's ``key`` parameter (RFC
    9421 Section 2.1.2) or None, ``unsupported`` is True when a component
    carries any other parameter, a key on a derived component or a repeated
    key, and ``params`` maps parameter names to their unquoted values. None on
    malformed input.

  """
  if not isinstance(value, str) or not value.strip():
    return None
  out: dict = {}
  for member in _sf_split(value, ","):
    label, eq, val = member.partition("=")
    label = label.strip()
    val = val.strip()
    if not eq or not label or not val.startswith("("):
      return None
    depth = 0
    end = 0
    for index, char in enumerate(val):
      if char == "(":
        depth += 1
      elif char == ")":
        depth -= 1
        if depth == 0:
          end = index
          break
    inner = val[1:end]
    rest = val[end + 1 :]
    components: list[str] = []
    component_keys: list[str | None] = []
    unsupported = False
    for tok in _sf_split(inner, " "):
      # RFC 8941 Section 4.2.1.2 allows leading and repeated spaces inside an
      # inner list, which leave empty segments here.
      if not tok:
        continue
      name, *component_params = _sf_split(tok, ";")
      if len(name) < 2 or not (name.startswith('"') and name.endswith('"')):
        return None
      key = None
      for param in component_params:
        k, _, v = param.partition("=")
        # key selects a Dictionary member of a field (RFC 9421 Section
        # 2.1.2): a derived component takes no key (Section 2.2), and a
        # repeated key leaves the member ambiguous.
        if (
          k.strip() == "key"
          and key is None
          and not name.startswith('"@')
          and len(v) >= 2
          and v.startswith('"')
          and v.endswith('"')
        ):
          key = v[1:-1]
        else:
          # A parameter this verifier does not implement makes only this
          # signature unverifiable, not the whole header (RFC 9421 4.3).
          unsupported = True
      components.append(name[1:-1])
      component_keys.append(key)
    params: dict[str, str] = {}
    for part in _sf_split(rest, ";"):
      if not part:
        continue
      k, _, v = part.partition("=")
      if len(v) >= 2 and v.startswith('"') and v.endswith('"'):
        v = v[1:-1]
      params[k.strip()] = v
    out[label] = {
      "raw": val,
      "components": components,
      "component_keys": component_keys,
      "unsupported": unsupported,
      "params": params,
    }
  return out or None


def parse_signature(value: str) -> dict | None:
  """Parse a ``Signature`` header into ``{label: raw signature bytes}``.

  Args:
    value: The ``Signature`` header value.

  Returns:
    A mapping of label to decoded signature bytes, or None on malformed input.

  """
  if not isinstance(value, str) or not value.strip():
    return None
  out: dict[str, bytes] = {}
  for member in _sf_split(value, ","):
    label, eq, val = member.partition("=")
    label = label.strip()
    val = val.strip()
    if not eq or not val.startswith(":") or not val.endswith(":"):
      return None
    try:
      out[label] = base64.b64decode(val[1:-1], validate=True)
    except (ValueError, TypeError):
      return None
  return out or None


def build_signature_base(
  components: list,
  raw_params: str,
  resolve: "callable",
) -> bytes | None:
  """Construct the RFC 9421 signature base.

  Args:
    components: The ordered component identifiers to cover: a name, or a
      ``(name, key)`` pair for a Dictionary member selected with the ``key``
      parameter (RFC 9421 Section 2.1.2).
    raw_params: The ``Signature-Input`` member value verbatim, echoed on the
      ``@signature-params`` line.
    resolve: A callable mapping a component identifier to its string value, or
      None when the component cannot be resolved for this message.

  Returns:
    The signature base as bytes, or None if any component is unresolvable.

  """
  lines: list[str] = []
  for component in components:
    value = resolve(component)
    if value is None:
      return None
    if isinstance(component, tuple):
      name, key = component
      identifier = f'"{name}";key="{key}"'
    else:
      identifier = f'"{component}"'
    lines.append(f"{identifier}: {value}")
  lines.append(f'"@signature-params": {raw_params}')
  return "\n".join(lines).encode("utf-8")


def dictionary_member(value: str, key: str) -> str | None:
  """Return one Dictionary member's value as RFC 9421 Section 2.1.2 signs it.

  Args:
    value: A field value holding an RFC 8941 Dictionary.
    key: The member key the component's ``key`` parameter names.

  Returns:
    The member value with its parameters, serialized without optional
    whitespace, or None when the Dictionary has no such member. As in RFC 8941,
    the last of duplicate members wins.

  """
  found = None
  for member in _sf_split(value, ","):
    match = _SF_KEY.match(member)
    if not match or match.group(0) != key:
      continue
    rest = member[match.end() :]
    if rest.startswith("="):
      found = rest[1:]
    elif not rest or rest.startswith(";"):
      found = "?1" + rest  # A member without a value is boolean true.
  parts = _sf_split(found, ";") if found is not None else []
  # An empty item, as in sig1=;type=jwks_uri, is not a member value.
  if not parts or not parts[0]:
    return None
  item, *params = parts
  serialized = item
  for param in params:
    k, eq, v = param.partition("=")
    k, v = k.strip(), v.strip()
    serialized += f";{k}" if not eq or v == "?1" else f";{k}={v}"
  return serialized


def jwk_thumbprint(jwk: dict) -> str | None:
  """Return the RFC 7638 SHA-256 thumbprint of a JWK, base64url-encoded.

  Args:
    jwk: A JWK of type EC, OKP or RSA.

  Returns:
    The thumbprint, or None for another key type or a JWK missing a member the
    thumbprint needs.

  """
  # The profile is signer-published, so kty may be of any type, and an
  # unhashable one would raise in the lookup.
  kty = jwk.get("kty")
  members = _THUMBPRINT_MEMBERS.get(kty) if isinstance(kty, str) else None
  if members is None or not all(isinstance(jwk.get(m), str) for m in members):
    return None
  canonical = json.dumps({m: jwk[m] for m in members}, separators=(",", ":"))
  return _b64u_encode(hashlib.sha256(canonical.encode("utf-8")).digest())


def required_components(
  method: str,
  has_query: bool,
  headers: dict,
  has_body: bool,
) -> list[str]:
  """Return the components a UCP request signature MUST cover.

  This is the verification-side coverage gate from ``signatures.md``: a
  signature that omits any of these while the corresponding element is present
  is treated as not covering the message.

  Args:
    method: The HTTP request method (unused today; retained for clarity that
      coverage keys on header presence, not method).
    has_query: Whether the request target carries a query string.
    headers: A case-insensitive mapping of request headers.
    has_body: Whether the request carries a body.

  Returns:
    The ordered list of required component identifiers.

  """
  del method  # Coverage keys on header presence, not on the method.
  required = ["@method", "@authority", "@path"]
  if has_query:
    required.append("@query")
  if has_body:
    required.extend(["content-digest", "content-type"])
  if "idempotency-key" in headers:
    required.append("idempotency-key")
  if "ucp-agent" in headers:
    required.append("ucp-agent")
  # A WBA-shape (dual-audience) signature covers signature-agent with a key
  # parameter naming its own label, e.g. "signature-agent";key="sig1";
  # verify_request accepts that form for signature-agent only.
  if "signature-agent" in headers:
    required.append("signature-agent")
  return required


def public_key_from_jwk(jwk: dict):
  """Build a ``cryptography`` public key from a UCP JWK.

  Args:
    jwk: A JWK describing an EC P-256 or OKP Ed25519 public key.

  Returns:
    An ``EllipticCurvePublicKey`` or ``Ed25519PublicKey``.

  Raises:
    SignatureError: With ``algorithm_unsupported`` when the key type or curve
      is not one UCP verifiers are required to support.

  """
  kty = jwk.get("kty")
  crv = jwk.get("crv")
  # The profile is a document the signer publishes, so every member may be
  # of any type; a coordinate or curve of the wrong type raises TypeError from
  # the decoder or the curve lookup and is as malformed as a missing one.
  try:
    if kty == "EC" and crv in _EC_CURVES:
      x = int.from_bytes(_b64u_decode(jwk["x"]), "big")
      y = int.from_bytes(_b64u_decode(jwk["y"]), "big")
      return ec.EllipticCurvePublicNumbers(x, y, ec.SECP256R1()).public_key()
    if kty == "OKP" and crv == "Ed25519":
      return ed25519.Ed25519PublicKey.from_public_bytes(_b64u_decode(jwk["x"]))
  except (KeyError, ValueError, TypeError) as exc:
    raise SignatureError(
      "signature_invalid", 401, f"Malformed JWK: {exc}"
    ) from exc
  raise SignatureError(
    "algorithm_unsupported",
    400,
    f"Unsupported key type/curve: kty={kty!r} crv={crv!r}",
  )


def jwk_from_public_key(public_key, kid: str) -> dict:
  """Export a ``cryptography`` public key as a UCP JWK.

  Args:
    public_key: An ``EllipticCurvePublicKey`` (P-256) or ``Ed25519PublicKey``.
    kid: The key identifier to embed.

  Returns:
    A JWK dictionary with ``use`` and ``alg`` populated.

  """
  if isinstance(public_key, ed25519.Ed25519PublicKey):
    from cryptography.hazmat.primitives import serialization

    raw = public_key.public_bytes(
      serialization.Encoding.Raw, serialization.PublicFormat.Raw
    )
    return {
      "kid": kid,
      "kty": "OKP",
      "crv": "Ed25519",
      "x": _b64u_encode(raw),
      "use": "sig",
      "alg": "EdDSA",
    }
  numbers = public_key.public_numbers()
  size = _EC_CURVES["P-256"][1]
  return {
    "kid": kid,
    "kty": "EC",
    "crv": "P-256",
    "x": _b64u_encode(numbers.x.to_bytes(size, "big")),
    "y": _b64u_encode(numbers.y.to_bytes(size, "big")),
    "use": "sig",
    "alg": "ES256",
  }


def verify_raw_signature(jwk: dict, base: bytes, signature: bytes) -> None:
  """Verify a signature base against a JWK public key.

  The algorithm is derived from the key's ``kty``/``crv`` -- never from a
  ``Signature-Input`` ``alg`` parameter, which UCP forbids. ECDSA signatures
  MUST be fixed-width raw ``r||s`` (64 bytes for P-256); ASN.1/DER is rejected
  before it can be decoded.

  Args:
    jwk: The signer's public JWK.
    base: The RFC 9421 signature base bytes.
    signature: The decoded signature value.

  Raises:
    SignatureError: ``algorithm_unsupported`` for keys UCP need not support, or
      ``signature_invalid`` when verification fails or the encoding is wrong.

  """
  public_key = public_key_from_jwk(jwk)
  if isinstance(public_key, ed25519.Ed25519PublicKey):
    try:
      public_key.verify(signature, base)
    except InvalidSignature as exc:
      raise SignatureError(
        "signature_invalid", 401, "Ed25519 signature verification failed"
      ) from exc
    return
  # ECDSA P-256: enforce fixed-width raw r||s (never DER) before converting to
  # the DER form cryptography's verifier expects.
  size = _EC_CURVES["P-256"][1]
  if len(signature) != 2 * size:
    raise SignatureError(
      "signature_invalid",
      401,
      f"ECDSA signature must be {2 * size}-byte raw r||s, got "
      f"{len(signature)} bytes (ASN.1/DER is not permitted)",
    )
  r = int.from_bytes(signature[:size], "big")
  s = int.from_bytes(signature[size:], "big")
  try:
    public_key.verify(encode_dss_signature(r, s), base, ec.ECDSA(_es256_hash()))
  except InvalidSignature as exc:
    raise SignatureError(
      "signature_invalid", 401, "ES256 signature verification failed"
    ) from exc


def _es256_hash():
  """Return the SHA-256 hash primitive used by ES256."""
  from cryptography.hazmat.primitives import hashes

  return hashes.SHA256()


def _authority(host: str) -> str:
  """Normalise an authority per RFC 9421 Section 2.2.3.

  Lowercases and strips the scheme's default port. UCP signatures are HTTPS, so
  a ``host:443`` (added by an intermediary) is equivalent to ``host`` and must
  reconstruct to the same value the signer used.
  """
  authority = host.lower()
  if authority.endswith(":443"):
    authority = authority[: -len(":443")]
  elif authority.endswith(":80"):
    authority = authority[: -len(":80")]
  return authority


def _sig_capable(jwk: dict) -> bool:
  """Whether a JWK is usable for signature verification.

  Per ucp#566 (and RFC 7517 Sections 4.2, 4.3), a profile's ``keys[]`` JWK Set
  may carry non-signature keys. A key is skipped for verification when it is
  marked ``use:"enc"``, or its ``key_ops`` is present but does not include
  ``"verify"``. A key with no ``use``/``key_ops`` is eligible.
  """
  if jwk.get("use") == "enc":
    return False
  key_ops = jwk.get("key_ops")
  if key_ops is None:
    return True
  # key_ops is an array (RFC 7517 Section 4.3); any other shape is a
  # malformed key and is skipped rather than raised on.
  return isinstance(key_ops, list) and "verify" in key_ops


def _verify_request(
  method: str,
  authority: str,
  path: str,
  query: str,
  headers: dict,
  body: bytes,
  keys: list[dict],
) -> tuple[str, SignatureError | None, bool]:
  """Run candidate signature verification and report unknown-``kid`` misses."""
  sig_input = parse_signature_input(headers.get("signature-input", ""))
  sigs = parse_signature(headers.get("signature", ""))
  if not sig_input or not sigs:
    return (
      "",
      SignatureError(
        "signature_missing", 401, "Missing Signature-Input or Signature header"
      ),
      False,
    )

  has_body = bool(body)
  if has_body:
    digest_header = headers.get("content-digest")
    if not digest_header or not content_digest_matches(digest_header, body):
      return (
        "",
        SignatureError(
          "digest_mismatch", 400, "Content-Digest does not match the body"
        ),
        False,
      )

  required = required_components(method, bool(query), headers, has_body)
  # Resolve keyid only among signature-capable keys (ucp#566): a profile's
  # keys[] is a general JWK Set that may carry non-signature keys, so skip
  # use:"enc" and any key_ops that omits "verify" before matching on kid.
  # kid is a required string member of every published key (RFC 7517
  # Section 4.5; profile_schema.json). A key with a kid of any other shape, or
  # with none, can never be the key a keyid parameter names and is skipped,
  # which also keeps an unhashable value out of the lookup below. Admitting a
  # key with no kid would let a Signature-Input that omits keyid, read as
  # None, match it as None.
  keys_by_kid = {
    k["kid"]: k
    for k in keys
    if isinstance(k, dict) and isinstance(k.get("kid"), str) and _sig_capable(k)
  }

  def resolve(name) -> str | None:
    if isinstance(name, tuple):
      # RFC 9421 Section 2.1.2: the key parameter selects a Dictionary member.
      field, key = name
      value = headers.get(field)
      return dictionary_member(value, key) if isinstance(value, str) else None
    if name == "@method":
      return method.upper()
    if name == "@authority":
      return _authority(authority)
    if name == "@path":
      return path or "/"  # RFC 9421 Section 2.2.6: empty path is "/"
    if name == "@query":
      return "?" + query
    value = headers.get(name)
    # RFC 9421 Section 2.1: a covered field value is OWS-trimmed.
    return value.strip() if isinstance(value, str) else value

  last_error = SignatureError(
    "signature_invalid", 401, "No valid signature found"
  )
  saw_unknown_kid = False
  for label, desc in sig_input.items():
    signature = sigs.get(label)
    if signature is None:
      continue
    # overview.md, Identity Resolution Algorithm step 1: a signature tagged
    # other than web-bot-auth is skipped unless UCP defines or accepts the tag.
    tag = desc["params"].get("tag")
    if tag is not None and tag != "web-bot-auth":
      last_error = SignatureError(
        "signature_invalid",
        401,
        f"Signature tag {tag!r} is not one this verifier handles",
      )
      continue
    if "alg" in desc["params"]:
      last_error = SignatureError(
        "signature_invalid",
        401,
        "Signature-Input MUST NOT carry an 'alg' parameter",
      )
      continue
    if desc["unsupported"]:
      last_error = SignatureError(
        "signature_invalid",
        401,
        "Signature covers a component parameter other than key",
      )
      continue
    covered = set(zip(desc["components"], desc["component_keys"], strict=True))
    # A component signed with a key parameter binds one Dictionary member and
    # leaves the rest of the field unbound, such as a second digest in
    # Content-Digest, so a required component counts only when it is signed
    # whole. signature-agent is the exception: signatures.md binds the
    # Signature-Input label to the key parameter and the member it selects.
    missing = sorted(
      name
      for name in required
      if (name, None) not in covered
      and not (name == "signature-agent" and (name, label) in covered)
    )
    if missing:
      last_error = SignatureError(
        "signature_invalid",
        401,
        f"Signature does not cover required components: {missing}",
      )
      continue
    keyid = desc["params"].get("keyid")
    jwk = keys_by_kid.get(keyid)
    if jwk is None:
      # A Signature-Input that omits keyid reads as None and can never match a
      # conformant published key (kid is a string), so only a string keyid
      # signals a potential key rotation worth re-fetching the profile for.
      if isinstance(keyid, str):
        saw_unknown_kid = True
      last_error = SignatureError(
        "key_not_found", 401, f"No published key with kid={keyid!r}"
      )
      continue
    # signatures.md, step pre-2a: a WBA-shape signature's keyid MUST be the
    # RFC 7638 thumbprint of the key it resolved to.
    if desc["params"].get("tag") == "web-bot-auth":
      thumbprint = jwk_thumbprint(jwk)
      if thumbprint is None or keyid != thumbprint:
        last_error = SignatureError(
          "signature_invalid",
          401,
          "tag=web-bot-auth requires keyid to be the key's RFC 7638 thumbprint",
        )
        continue
    components = [
      name if key is None else (name, key)
      for name, key in zip(
        desc["components"], desc["component_keys"], strict=True
      )
    ]
    base = build_signature_base(components, desc["raw"], resolve)
    if base is None:
      last_error = SignatureError(
        "signature_invalid", 401, "Unresolvable signed component"
      )
      continue
    try:
      verify_raw_signature(jwk, base, signature)
    except SignatureError as exc:
      last_error = exc
      continue
    return keyid, None, False
  return "", last_error, saw_unknown_kid


def verify_request(
  method: str,
  authority: str,
  path: str,
  query: str,
  headers: dict,
  body: bytes,
  keys: list[dict],
) -> str:
  """Verify the signatures on an inbound UCP request.

  A request is accepted when at least one carried signature fully verifies;
  it is rejected only when every candidate signature is skipped or fails.

  Args:
    method: HTTP method.
    authority: Target authority (host, optionally with port).
    path: Request path without query.
    query: Raw query string (without a leading ``?``); empty when absent.
    headers: Case-insensitive request headers.
    body: Raw request body bytes.
    keys: The signer's published JWKs.

  Returns:
    The ``keyid`` of the signature that verified.

  Raises:
    SignatureError: With the appropriate UCP code when no signature verifies.

  """
  keyid, error, _ = _verify_request(
    method, authority, path, query, headers, body, keys
  )
  if error is not None:
    raise error
  return keyid


def sign_request(
  private_key,
  kid: str,
  method: str,
  url: str,
  headers: dict,
  body: bytes,
  created: int | None = None,
  extra_components: tuple[str, ...] = (),
) -> dict:
  """Sign a UCP request and return the headers to add.

  Adds ``Content-Digest`` (when a body is present), ``Signature-Input``, and
  ``Signature`` covering exactly the UCP required-component set. Used by the
  demo client and the tests; it is also the reference for a future SDK signer.

  Args:
    private_key: An EC P-256 or Ed25519 private key.
    kid: The key identifier to advertise via ``keyid``.
    method: HTTP method.
    url: The absolute request URL.
    headers: The request headers already set by the caller; extended in place
      is avoided -- a new dict of additions is returned.
    body: Raw request body bytes.
    created: Optional ``created`` timestamp; defaults to the current time.
    extra_components: Additional header components to cover beyond the UCP
      required floor (RFC 9421 permits covering any component). Each is
      covered when the header is present on the request, mirroring how the
      required table conditions on header presence. Webhook deliveries use
      this to bind ``Webhook-Id`` and ``Webhook-Timestamp``.

  Returns:
    A dict of header names to values that the caller must add to the request.

  """
  split = urlsplit(url)
  additions: dict[str, str] = {}
  merged = {k.lower(): v for k, v in headers.items()}
  has_body = bool(body)
  if has_body:
    digest = content_digest(body)
    additions["Content-Digest"] = digest
    merged["content-digest"] = digest
    # The signer must fix and cover Content-Type: a value the transport adds
    # after signing would not be part of the signature base.
    if "content-type" not in merged:
      merged["content-type"] = "application/json"
      additions["Content-Type"] = "application/json"

  components = required_components(method, bool(split.query), merged, has_body)
  for name in extra_components:
    if name not in components and name in merged:
      components.append(name)
  created = int(time.time()) if created is None else created
  raw_params = (
    "(" + " ".join(f'"{c}"' for c in components) + ")"
    f';created={created};keyid="{kid}"'
  )

  def resolve(name: str) -> str | None:
    if name == "@method":
      return method.upper()
    if name == "@authority":
      return _authority(split.netloc)
    if name == "@path":
      return split.path or "/"
    if name == "@query":
      return "?" + split.query
    return merged.get(name)

  base = build_signature_base(components, raw_params, resolve)
  if (
    base is None
  ):  # pragma: no cover - defensive; sign covers only self-derived components
    missing = [c for c in components if resolve(c) is None]
    raise SignatureError(
      "signature_invalid", 401, f"Cannot sign; missing components: {missing}"
    )
  signature = _raw_sign(private_key, base)
  additions["Signature-Input"] = f"sig1={raw_params}"
  additions["Signature"] = (
    "sig1=:" + base64.b64encode(signature).decode("ascii") + ":"
  )
  return additions


def _raw_sign(private_key, base: bytes) -> bytes:
  """Sign a signature base, emitting raw ``r||s`` for ECDSA."""
  if isinstance(private_key, ed25519.Ed25519PrivateKey):
    return private_key.sign(base)
  from cryptography.hazmat.primitives.asymmetric.utils import (
    decode_dss_signature,
  )

  der = private_key.sign(base, ec.ECDSA(_es256_hash()))
  r, s = decode_dss_signature(der)
  size = _EC_CURVES["P-256"][1]
  return r.to_bytes(size, "big") + s.to_bytes(size, "big")


def clear_key_cache() -> None:
  """Empty the resolved-key cache and per-origin refresh state (for tests)."""
  _KEY_CACHE.clear()
  _ORIGIN_REFRESH_UNTIL.clear()
  _INFLIGHT_FETCHES.clear()


def _profile_origin(url: str) -> tuple[str, str, int] | None:
  """Return the normalized ``(scheme, host, port)`` origin of ``url``."""
  try:
    split = urlsplit(url)
    port = split.port
  except ValueError:
    return None
  scheme = split.scheme.lower()
  host = split.hostname
  if (
    scheme not in ("https", "http")
    or not host
    or split.username
    or split.password
  ):
    return None
  try:
    host = str(ipaddress.ip_address(host))
  except ValueError:
    host = host.rstrip(".")
  if port is None:
    port = 443 if scheme == "https" else 80
  return (scheme, host, port)


def _assert_profile_url_allowed(
  url: str, allow_insecure: bool, *, allow_loopback: bool = False
) -> None:
  """Reject profile URLs that violate the spec's transport and SSRF rules.

  NOTE: This check is vulnerable to DNS rebinding (TOCTOU) because the IP
  is validated here but resolved again by the HTTP client when fetching.
  A production implementation should resolve the host once, validate the IP,
  and pin the connection to that IP.

  Args:
    url: The candidate profile URL from the ``UCP-Agent`` header.
    allow_insecure: When True, permit ``http`` and loopback/private hosts. This
      exists only for localhost demos and CI, mirroring the official
      conformance harness, and must never be enabled against real agents.
    allow_loopback: When True, permit a loopback target over ``http`` or
      ``https`` while still rejecting private, link-local, reserved, and
      non-loopback plaintext ``http`` targets (overview/index.md, Profile
      Requirements -> Fetching rule 7, when the server itself runs on the
      loopback interface).

  Raises:
    SignatureError: ``invalid_profile_url`` when the URL is malformed, not
      HTTPS, or resolves to a special-use address.

  """
  # urlsplit raises ValueError on an invalid IPv6 literal and .port on a
  # non numeric port; getaddrinfo raises UnicodeError on an overlong host
  # label. Each is a malformed profile URL, invalid_profile_url in the spec,
  # not a server fault.
  try:
    split = urlsplit(url)
    port = split.port
  except ValueError as exc:
    raise SignatureError(
      "invalid_profile_url", 400, f"Profile URL is malformed: {url!r}"
    ) from exc
  if split.scheme != "https" and not (
    (allow_insecure or allow_loopback) and split.scheme == "http"
  ):
    raise SignatureError(
      "invalid_profile_url", 400, f"Profile URL must be HTTPS: {url!r}"
    )
  if split.username or split.password:
    raise SignatureError(
      "invalid_profile_url", 400, "Profile URL must not carry credentials"
    )
  host = split.hostname
  if not host:
    raise SignatureError(
      "invalid_profile_url", 400, f"Profile URL has no host: {url!r}"
    )
  if allow_insecure:
    return
  default_port = 443 if split.scheme == "https" else 80
  try:
    infos = socket.getaddrinfo(
      host, port or default_port, proto=socket.IPPROTO_TCP
    )
  except UnicodeError as exc:
    raise SignatureError(
      "invalid_profile_url", 400, f"Profile URL host is malformed: {host!r}"
    ) from exc
  except socket.gaierror as exc:
    raise SignatureError(
      "profile_unreachable", 424, f"Cannot resolve profile host: {host}"
    ) from exc
  for info in infos:
    addr = ipaddress.ip_address(info[4][0])
    if allow_loopback and addr.is_loopback:
      continue
    if split.scheme == "http":
      raise SignatureError(
        "invalid_profile_url",
        400,
        f"Plaintext HTTP profile URL must resolve to loopback: {addr}",
      )
    if (
      addr.is_private
      or addr.is_loopback
      or addr.is_link_local
      or addr.is_reserved
      or addr.is_multicast
      or addr.is_unspecified
    ):
      raise SignatureError(
        "invalid_profile_url",
        400,
        f"Profile URL resolves to a disallowed address: {addr}",
      )


async def _fetch_and_cache_keys(
  profile_url: str, allow_insecure: bool
) -> list[dict]:
  """Fetch ``profile_url``, validate its keys, and update ``_KEY_CACHE``."""
  _assert_profile_url_allowed(profile_url, allow_insecure)
  # httpx reads the proxy variables of the environment when the client is
  # built, so a malformed one raises here. That is a fault of the operator,
  # not of the client, and it stays a server fault outside the mapping below.
  client = httpx.AsyncClient(follow_redirects=False)
  try:
    async with client:
      response = await client.get(profile_url, timeout=5.0)
  except (httpx.InvalidURL, UnicodeError) as exc:
    # Neither is an HTTPError. httpx refuses a URL it cannot represent (a
    # control character, for one) before any connection, and it decodes an
    # ``xn--`` host label while preparing the request, where the idna package
    # raises on an A-label that is not valid Punycode. The errors of the idna
    # package derive from UnicodeError, which getaddrinfo raises above too.
    # urlsplit and the host check accept both shapes, so this is the second
    # place a malformed URL surfaces.
    raise SignatureError(
      "invalid_profile_url", 400, f"Profile URL is malformed: {exc}"
    ) from exc
  except httpx.HTTPError as exc:
    raise SignatureError(
      "profile_unreachable", 424, f"Profile fetch failed: {exc}"
    ) from exc
  if response.status_code >= 300:
    raise SignatureError(
      "profile_unreachable",
      424,
      f"Profile fetch returned HTTP {response.status_code}",
    )
  # json.loads raises ValueError on a syntax or encoding fault and
  # RecursionError on a document nested past the limit of the interpreter;
  # both are a document the server cannot read, published by the signer.
  try:
    document = response.json()
  except (ValueError, RecursionError) as exc:
    raise SignatureError(
      "profile_malformed", 422, "Profile is not valid JSON"
    ) from exc

  keys = _extract_keys(document)
  if not keys:
    raise SignatureError(
      "profile_malformed", 422, "Profile publishes no signing keys"
    )
  _KEY_CACHE[profile_url] = (time.time() + _KEY_CACHE_TTL_SECONDS, keys)
  return keys


async def fetch_signing_keys(
  profile_url: str,
  *,
  allow_insecure: bool = False,
  force_refresh: bool = False,
) -> list[dict]:
  """Fetch and cache a signer's published signing keys from its UCP profile.

  Reads the top-level ``signing_keys[]`` of the document behind the
  ``UCP-Agent`` profile URL. When ``force_refresh`` is True (``overview.md``,
  Fetching Rule 6), a fresh cache entry is bypassed at most once per
  ``_KEY_CACHE_TTL_FLOOR_SECONDS`` per origin; while an origin is within that
  floor window, the cached keys are returned without a network request.
  Existing cached keys are never evicted before a replacement fetch succeeds.

  Args:
    profile_url: The signer's profile URL from the ``UCP-Agent`` header.
    allow_insecure: Permit ``http`` and loopback hosts for demos/CI.
    force_refresh: Re-fetch a cached profile once when key lookup missed,
      capped at once per TTL floor per origin.

  Returns:
    The list of JWKs published by the signer.

  Raises:
    SignatureError: ``invalid_profile_url`` / ``profile_unreachable`` /
      ``profile_malformed`` per the failure.

  """
  now = time.time()
  cached = _KEY_CACHE.get(profile_url)
  is_fresh = cached is not None and cached[0] > now
  if is_fresh and not force_refresh:
    return cached[1]

  inflight_key = (profile_url, allow_insecure)
  inflight = _INFLIGHT_FETCHES.get(inflight_key)
  if inflight is not None:
    return await asyncio.shield(inflight)

  if is_fresh and force_refresh:
    origin = _profile_origin(profile_url)
    if origin is not None:
      if _ORIGIN_REFRESH_UNTIL.get(origin, 0.0) > now:
        return cached[1]
      # Claim the per-origin refresh slot before awaiting I/O so concurrent
      # unknown-kid bursts and failing endpoints cannot amplify outbound load.
      _ORIGIN_REFRESH_UNTIL[origin] = now + _KEY_CACHE_TTL_FLOOR_SECONDS

  async def _run() -> list[dict]:
    try:
      return await _fetch_and_cache_keys(profile_url, allow_insecure)
    finally:
      _INFLIGHT_FETCHES.pop(inflight_key, None)

  task = asyncio.create_task(_run())
  task.add_done_callback(
    lambda done: done.exception() if not done.cancelled() else None
  )
  _INFLIGHT_FETCHES[inflight_key] = task
  return await asyncio.shield(task)


async def verify_request_from_profile(
  method: str,
  authority: str,
  path: str,
  query: str,
  headers: dict,
  body: bytes,
  profile_url: str,
  *,
  allow_insecure: bool = False,
) -> str:
  """Resolve ``profile_url``'s keys and verify an inbound UCP request.

  Implements Fetching Rule 6 (``overview/index.md``): when verification against
  a cached profile fails with an unknown ``kid``, force-refreshes the cached
  profile once -- capped at once per ``_KEY_CACHE_TTL_FLOOR_SECONDS`` per
  origin -- and retries verification against the refreshed key set.

  Args:
    method: HTTP method.
    authority: Target authority (host, optionally with port).
    path: Request path without query.
    query: Raw query string (without a leading ``?``); empty when absent.
    headers: Case-insensitive request headers.
    body: Raw request body bytes.
    profile_url: The signer's profile URL from the ``UCP-Agent`` header.
    allow_insecure: Permit ``http`` and loopback hosts for demos/CI.

  Returns:
    The ``keyid`` of the signature that verified.

  Raises:
    SignatureError: With the appropriate UCP code when key resolution or
      signature verification fails.

  """
  cached = _KEY_CACHE.get(profile_url)
  cached_keys = (
    cached[1] if cached is not None and cached[0] > time.time() else None
  )
  keys = await fetch_signing_keys(profile_url, allow_insecure=allow_insecure)
  keyid, error, saw_unknown_kid = _verify_request(
    method, authority, path, query, headers, body, keys
  )
  if error is None:
    return keyid
  if keys is not cached_keys or not saw_unknown_kid:
    raise error
  refreshed = await fetch_signing_keys(
    profile_url, allow_insecure=allow_insecure, force_refresh=True
  )
  if refreshed is keys:
    raise error
  return verify_request(
    method, authority, path, query, headers, body, refreshed
  )


def _extract_keys(document: dict) -> list[dict]:
  """Pull the signing keys out of a profile document.

  At the UCP version this server declares (2026-04-08,
  ``config.get_server_version()``), ``source/discovery/profile_schema.json``
  ``$defs/base`` requires ``ucp`` and separately declares ``signing_keys`` as
  a top-level sibling of ``ucp`` -- not a field nested inside it. ``ucp`` is
  required on every real profile document, so a reader that looks inside
  ``ucp`` whenever it is present can never see a top-level sibling field on
  any real document; this reads the top level directly instead.

  ucp#566 (merged upstream) renames this field to a top-level ``keys[]`` for
  2026-08-25 and later. When this server's declared version moves to that
  pin, this field name must move with it, in the same change, together with
  ``routes/discovery.py``'s publication side.
  """
  if not isinstance(document, dict):
    return []
  value = document.get("signing_keys")
  if not isinstance(value, list):
    return []
  # A JWK is an object; anything else in the array is not a key and must not
  # reach the verifier, where it would raise instead of being skipped.
  return [key for key in value if isinstance(key, dict)]
