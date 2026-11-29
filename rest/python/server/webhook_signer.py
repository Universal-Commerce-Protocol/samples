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

"""The business's webhook-signing identity.

Order-event webhooks MUST be signed by the business (order.md, Webhook
Signature Verification) with a key the business publishes in its profile's
``signing_keys[]`` so platforms can verify the deliveries. This module owns
that identity:

* ``--webhook_signing_key`` loads an operator-provided PEM private key
  (EC P-256 for ES256, or Ed25519). When unset, a demo key is generated
  in memory and changes at every restart, as before -- unless the
  operator opts into persistence by setting
  ``--webhook_signing_key_file`` to a path, in which case the demo key
  is written there once with owner-only permissions and reloaded on
  later startups, so the identity survives restarts.
* The ``kid`` is the RFC 7638 JWK thumbprint of the public key, so the same
  key always republishes under the same identifier across restarts.
"""

import base64
import hashlib
import json
import os
import pathlib

import config
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.asymmetric import ed25519
import ucp_signing

# The lazily-created (private key, kid) signing identity for this process.
_SIGNER: tuple | None = None


def signing_key() -> tuple:
  """Return the ``(private_key, kid)`` this business signs webhooks with.

  Loaded once per process: from the ``--webhook_signing_key`` PEM when
  configured, otherwise the demo key -- held in memory unless
  ``--webhook_signing_key_file`` opts into persisting it. A configured
  or persisted path that cannot be read or holds an unsupported key type
  fails loudly -- silently signing with a different identity than the one
  configured, or the one published before a restart, would be wrong.

  Returns:
    A tuple of the private key object and its RFC 7638 thumbprint kid.

  Raises:
    OSError: When a key file cannot be read.
    ValueError: When a file is not a supported private key (EC P-256 or
      Ed25519).

  """
  global _SIGNER
  if _SIGNER is None:
    path = config.FLAGS.webhook_signing_key
    key = _load_key_file(pathlib.Path(path)) if path else _demo_key()
    _SIGNER = (key, _thumbprint_kid(key.public_key()))
  return _SIGNER


def _load_key_file(path: pathlib.Path):
  """Load and validate a PEM private key file (EC P-256 or Ed25519).

  Raises:
    OSError: When the file cannot be read.
    ValueError: When the file is not a supported private key.

  """
  pem = path.read_bytes()
  key = serialization.load_pem_private_key(pem, password=None)
  if isinstance(key, ec.EllipticCurvePrivateKey):
    if not isinstance(key.curve, ec.SECP256R1):
      raise ValueError(
        "webhook signing key must be EC P-256 (ES256) or Ed25519; "
        f"got EC curve {key.curve.name}"
      )
  elif not isinstance(key, ed25519.Ed25519PrivateKey):
    raise ValueError(
      "webhook signing key must be EC P-256 (ES256) or Ed25519; "
      f"got {type(key).__name__}"
    )
  return key


def _demo_key():
  """Return the demo signing key, generated fresh unless persistence is on.

  By default (``--webhook_signing_key_file`` empty) the key is generated
  in memory and changes at every restart, as the server has always
  behaved. When the operator sets the flag to a path, the generated key
  is stored there with owner-only permissions and reloaded on later
  startups, so the business's webhook-signing identity -- and the kid
  platforms resolve from the profile -- survives restarts, and
  deliveries signed before a restart still verify against the profile
  published after it.
  """
  store = config.FLAGS.webhook_signing_key_file
  if not store:
    return ec.generate_private_key(ec.SECP256R1())
  path = pathlib.Path(store)
  if path.exists():
    return _load_key_file(path)
  key = ec.generate_private_key(ec.SECP256R1())
  path.parent.mkdir(parents=True, exist_ok=True)
  try:
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
  except FileExistsError:
    # Another process created the key first; use the identity it stored.
    return _load_key_file(path)
  with os.fdopen(fd, "wb") as f:
    f.write(
      key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
      )
    )
  return key


def public_jwk() -> dict:
  """Return the public JWK to publish in the profile's ``signing_keys[]``."""
  key, kid = signing_key()
  return ucp_signing.jwk_from_public_key(key.public_key(), kid)


def reset() -> None:
  """Discard the cached signing identity (used by tests)."""
  global _SIGNER
  _SIGNER = None


def _thumbprint_kid(public_key) -> str:
  """Derive the RFC 7638 JWK thumbprint (base64url SHA-256) as the kid.

  The thumbprint hashes only the REQUIRED public members in lexicographic
  order with no whitespace, so it is deterministic for a given key.
  """
  jwk = ucp_signing.jwk_from_public_key(public_key, kid="")
  if jwk["kty"] == "OKP":
    members = {"crv": jwk["crv"], "kty": jwk["kty"], "x": jwk["x"]}
  else:
    members = {
      "crv": jwk["crv"],
      "kty": jwk["kty"],
      "x": jwk["x"],
      "y": jwk["y"],
    }
  canonical = json.dumps(members, separators=(",", ":"), sort_keys=True)
  digest = hashlib.sha256(canonical.encode("utf-8")).digest()
  return base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")
