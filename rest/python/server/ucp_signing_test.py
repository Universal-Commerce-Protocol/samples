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

"""Unit tests for the RFC 9421 signing module.

Correctness is anchored to three independent oracles: the RFC 9421 Appendix B
and RFC 9530 published vectors, an explicit DER-rejection check for the UCP
raw-`r||s` requirement, and a differential comparison against the independent
`http-message-signatures` library.

All key material is generated at runtime or reconstructed from the RFC's raw
JWK coordinates; no private-key files are committed.
"""

import base64
import time

from absl.testing import absltest
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.asymmetric import ed25519
import httpx
import ucp_signing as signing


def _b64u(value: str) -> bytes:
  """Decode base64url without padding (for the RFC JWK coordinates)."""
  return base64.urlsafe_b64decode(value + "=" * (-len(value) % 4))


# RFC 9421 Appendix B.1.4 test-key-ed25519 (JWK coordinates, verbatim).
RFC_ED25519_JWK = {
  "kty": "OKP",
  "crv": "Ed25519",
  "kid": "test-key-ed25519",
  "x": "JrQLj5P_89iXES9-vFgrIy29clF9CC_oPPsw3c5D0bs",
}
RFC_ED25519_D = "n4Ni-HpISpVObnQMW0wOhCKROaIKqKtW_2ZYb2p9KcU"

# RFC 9421 Appendix B.2.6 signature base and signature (byte-exact oracle).
RFC_B26_BASE = (
  b'"date": Tue, 20 Apr 2021 02:07:55 GMT\n'
  b'"@method": POST\n'
  b'"@path": /foo\n'
  b'"@authority": example.com\n'
  b'"content-type": application/json\n'
  b'"content-length": 18\n'
  b'"@signature-params": ("date" "@method" "@path" "@authority" '
  b'"content-type" "content-length");created=1618884473'
  b';keyid="test-key-ed25519"'
)
RFC_B26_SIGNATURE = base64.b64decode(
  "wqcAqbmYJ2ji2glfAMaRy4gruYYnx2nEFN2HN6jrnDnQCK1u02Gb04v9EDgwUPiu4"
  "A0w6vuQv5lIp5WPpBKRCw=="
)


class ContentDigestTest(absltest.TestCase):
  """RFC 9530 Content-Digest generation and matching."""

  def test_rfc9530_lf_body_vector(self) -> None:
    """The 19-byte LF body matches RFC 9530's canonical sha-256 value."""
    self.assertEqual(
      signing.content_digest(b'{"hello": "world"}\n'),
      "sha-256=:RK/0qy18MlBSVnWgjwz6lZEWjP/lF5HF9bvEF8FabDg=:",
    )

  def test_rfc9421_no_lf_body_vector(self) -> None:
    """The 18-byte body matches the value used in RFC 9421's examples."""
    self.assertEqual(
      signing.content_digest(b'{"hello": "world"}'),
      "sha-256=:X48E9qOokqqrvdts8nOJRJN3OWDUoyWxBf7kbu9DBPE=:",
    )

  def test_matches_accepts_and_rejects(self) -> None:
    """content_digest_matches accepts the right body and rejects others."""
    body = b'{"a": 1}'
    header = signing.content_digest(body)
    self.assertTrue(signing.content_digest_matches(header, body))
    self.assertFalse(signing.content_digest_matches(header, b'{"a": 2}'))


class SignatureBaseTest(absltest.TestCase):
  """RFC 9421 signature-base construction."""

  def test_matches_rfc_b26_base(self) -> None:
    """Reconstructing the B.2.6 components yields the RFC's exact base."""
    components = [
      "date",
      "@method",
      "@path",
      "@authority",
      "content-type",
      "content-length",
    ]
    raw = (
      '("date" "@method" "@path" "@authority" "content-type" '
      '"content-length");created=1618884473;keyid="test-key-ed25519"'
    )
    values = {
      "date": "Tue, 20 Apr 2021 02:07:55 GMT",
      "@method": "POST",
      "@path": "/foo",
      "@authority": "example.com",
      "content-type": "application/json",
      "content-length": "18",
    }
    base = signing.build_signature_base(components, raw, values.get)
    self.assertEqual(base, RFC_B26_BASE)

  def test_signature_params_echoed_verbatim(self) -> None:
    """The @signature-params line echoes the member value verbatim."""
    raw = '("@method");created=5;keyid="k"'
    base = signing.build_signature_base(["@method"], raw, lambda _: "GET")
    self.assertTrue(base.endswith(f'"@signature-params": {raw}'.encode()))

  def test_unresolvable_component_returns_none(self) -> None:
    """A component the resolver cannot supply aborts base construction."""
    self.assertIsNone(
      signing.build_signature_base(["x-missing"], "()", lambda _: None)
    )


class Rfc9421VectorsTest(absltest.TestCase):
  """Byte-exact Ed25519 and verify-direction ES256 against Appendix B."""

  def test_ed25519_b26_verifies(self) -> None:
    """The RFC's published Ed25519 signature verifies through the module."""
    signing.verify_raw_signature(
      RFC_ED25519_JWK, RFC_B26_BASE, RFC_B26_SIGNATURE
    )

  def test_ed25519_b26_byte_exact_sign(self) -> None:
    """Ed25519 is deterministic: our signature equals the RFC's bytes."""
    key = ed25519.Ed25519PrivateKey.from_private_bytes(_b64u(RFC_ED25519_D))
    self.assertEqual(signing._raw_sign(key, RFC_B26_BASE), RFC_B26_SIGNATURE)

  def test_ed25519_tampered_base_fails(self) -> None:
    """A modified base no longer verifies against the RFC signature."""
    with self.assertRaises(signing.SignatureError) as ctx:
      signing.verify_raw_signature(
        RFC_ED25519_JWK, RFC_B26_BASE + b" ", RFC_B26_SIGNATURE
      )
    self.assertEqual(ctx.exception.code, "signature_invalid")

  def test_es256_roundtrip(self) -> None:
    """An ES256 signature we produce verifies with the derived JWK."""
    key = ec.generate_private_key(ec.SECP256R1())
    jwk = signing.jwk_from_public_key(key.public_key(), "k")
    sig = signing._raw_sign(key, RFC_B26_BASE)
    signing.verify_raw_signature(jwk, RFC_B26_BASE, sig)

  def test_ed25519_full_verify_request_roundtrip(self) -> None:
    """An Ed25519-signed request verifies through the full verify_request."""
    key = ed25519.Ed25519PrivateKey.generate()
    jwk = signing.jwk_from_public_key(key.public_key(), "ed-k")
    add = signing.sign_request(
      key, "ed-k", "GET", "https://m.example/p", {}, b""
    )
    headers = {
      "signature-input": add["Signature-Input"],
      "signature": add["Signature"],
    }
    keyid = signing.verify_request(
      "GET", "m.example", "/p", "", headers, b"", [jwk]
    )
    self.assertEqual(keyid, "ed-k")


class RawSignatureEncodingTest(absltest.TestCase):
  """The UCP raw-r||s ECDSA requirement (spec MUST; issue #569)."""

  def setUp(self) -> None:
    """Create a P-256 key and its JWK for the encoding tests."""
    super().setUp()
    self.key = ec.generate_private_key(ec.SECP256R1())
    self.jwk = signing.jwk_from_public_key(self.key.public_key(), "k")

  def test_der_signature_rejected(self) -> None:
    """A DER-encoded ECDSA signature must be rejected as non-conformant."""
    der = self.key.sign(RFC_B26_BASE, ec.ECDSA(hashes.SHA256()))
    with self.assertRaises(signing.SignatureError) as ctx:
      signing.verify_raw_signature(self.jwk, RFC_B26_BASE, der)
    self.assertEqual(ctx.exception.code, "signature_invalid")

  def test_raw_64_byte_accepted(self) -> None:
    """A well-formed 64-byte raw signature verifies."""
    sig = signing._raw_sign(self.key, RFC_B26_BASE)
    self.assertLen(sig, 64)
    signing.verify_raw_signature(self.jwk, RFC_B26_BASE, sig)

  def test_wrong_length_rejected(self) -> None:
    """Signatures that are not 64 bytes are rejected before verification."""
    sig = signing._raw_sign(self.key, RFC_B26_BASE)
    for bad in (sig[:-1], sig + b"\x00"):
      with self.assertRaises(signing.SignatureError) as ctx:
        signing.verify_raw_signature(self.jwk, RFC_B26_BASE, bad)
      self.assertEqual(ctx.exception.code, "signature_invalid")


class SfParserTest(absltest.TestCase):
  """RFC 8941 subset parsing of Signature-Input and Signature."""

  def test_parses_components_and_params(self) -> None:
    """A well-formed member yields components and parameters."""
    parsed = signing.parse_signature_input(
      'sig1=("@method" "content-digest");created=1;keyid="abc"'
    )
    self.assertEqual(
      parsed["sig1"]["components"], ["@method", "content-digest"]
    )
    self.assertEqual(parsed["sig1"]["params"]["keyid"], "abc")

  def test_multiple_labels(self) -> None:
    """Multiple comma-separated members are all parsed."""
    parsed = signing.parse_signature_input(
      'a=("@method");keyid="x", b=("@path");keyid="y"'
    )
    self.assertEqual(set(parsed), {"a", "b"})

  def test_signature_decodes_base64(self) -> None:
    """A Signature member decodes to raw bytes."""
    raw = base64.b64encode(b"hello").decode("ascii")
    parsed = signing.parse_signature(f"sig1=:{raw}:")
    self.assertEqual(parsed["sig1"], b"hello")

  def test_malformed_returns_none(self) -> None:
    """Malformed inputs parse to None rather than raising."""
    self.assertIsNone(signing.parse_signature_input("not a signature input"))
    self.assertIsNone(signing.parse_signature(""))

  def test_component_key_parameter(self) -> None:
    """A key parameter is kept per component; other parameters are flagged."""
    parsed = signing.parse_signature_input(
      'sig1=("@method" "signature-agent";key="sig1");keyid="k", '
      'sig2=("content-type";sf);keyid="k"'
    )
    self.assertEqual(
      parsed["sig1"]["components"], ["@method", "signature-agent"]
    )
    self.assertEqual(parsed["sig1"]["component_keys"], [None, "sig1"])
    self.assertFalse(parsed["sig1"]["unsupported"])
    self.assertTrue(parsed["sig2"]["unsupported"])

  def test_inner_list_spaces(self) -> None:
    """Leading and repeated spaces inside an inner list are skipped.

    RFC 8941 Section 4.2.1.2 allows them, so they must not fail the parse.
    """
    for value, components in (
      ('sig1=("@method"  "@path");keyid="k"', ["@method", "@path"]),
      ('sig1=( "@method");keyid="k"', ["@method"]),
      ('sig1=( );keyid="k"', []),
    ):
      with self.subTest(value):
        parsed = signing.parse_signature_input(value)
        self.assertEqual(parsed["sig1"]["components"], components)
        self.assertEqual(parsed["sig1"]["params"]["keyid"], "k")

  def test_key_only_once_on_a_field_as_a_string(self) -> None:
    """A derived-component key, a repeated key or a lone quote is flagged."""
    for value in (
      'sig1=("@method";key="a");keyid="k"',
      'sig1=("signature-agent";key="sig1";key="sig2");keyid="k"',
      'sig1=("signature-agent";key=")',
    ):
      with self.subTest(value):
        parsed = signing.parse_signature_input(value)
        self.assertTrue(parsed["sig1"]["unsupported"])


class CoverageGateTest(absltest.TestCase):
  """The UCP required-component coverage table."""

  def test_get_no_body(self) -> None:
    """A bodyless GET requires only the target components."""
    self.assertEqual(
      signing.required_components("GET", False, {}, False),
      ["@method", "@authority", "@path"],
    )

  def test_post_with_body_requires_digest_and_type(self) -> None:
    """A bodied request must cover content-digest and content-type."""
    required = signing.required_components("POST", False, {}, True)
    self.assertIn("content-digest", required)
    self.assertIn("content-type", required)

  def test_query_present(self) -> None:
    """A query string adds @query."""
    self.assertIn("@query", signing.required_components("GET", True, {}, False))

  def test_idempotency_key_header_on_get(self) -> None:
    """Coverage keys on header presence: a GET with the header covers it."""
    required = signing.required_components(
      "GET", False, {"idempotency-key": "x"}, False
    )
    self.assertIn("idempotency-key", required)

  def test_present_ucp_agent_and_signature_agent_must_be_covered(self) -> None:
    """Present ucp-agent and signature-agent headers must both be covered."""
    required = signing.required_components(
      "GET", False, {"ucp-agent": "a", "signature-agent": "b"}, False
    )
    self.assertIn("ucp-agent", required)
    self.assertIn("signature-agent", required)

  def test_alg_param_rejected_by_verify_request(self) -> None:
    """A signature carrying an alg parameter is rejected (spec MUST NOT)."""
    key = ec.generate_private_key(ec.SECP256R1())
    jwk = signing.jwk_from_public_key(key.public_key(), "k")
    add = signing.sign_request(
      key,
      "k",
      "GET",
      "https://h/p",
      {"UCP-Agent": 'profile="https://a/p"'},
      b"",
    )
    add["Signature-Input"] = add["Signature-Input"].replace(
      ";created", ';alg="ecdsa-p256-sha256";created'
    )
    headers = {
      "ucp-agent": 'profile="https://a/p"',
      "signature-input": add["Signature-Input"],
      "signature": add["Signature"],
    }
    with self.assertRaises(signing.SignatureError) as ctx:
      signing.verify_request("GET", "h", "/p", "", headers, b"", [jwk])
    self.assertEqual(ctx.exception.code, "signature_invalid")


# RFC 7638 thumbprint of RFC_ED25519_JWK; the keyid of the signatures.md
# dual-audience example.
WBA_KEYID = "poqkLGiymh_W0uP6PZFw-dvez3QJT5SolqXBCW38r0U"


class WbaShapeTest(absltest.TestCase):
  """Dual-audience signatures from the signatures.md WBA Interop section."""

  PROFILE = "https://platform.example/.well-known/ucp"
  BODY = b'{"line_items":[]}'
  COMPONENTS = (
    '"@method"',
    '"@authority"',
    '"@path"',
    '"signature-agent";key="sig1"',
    '"ucp-agent"',
    '"idempotency-key"',
    '"content-digest"',
    '"content-type"',
  )

  def _signed(
    self,
    keyid: str = WBA_KEYID,
    components: tuple = COMPONENTS,
    headers_update: dict | None = None,
    values_update: dict | None = None,
    inner: str | None = None,
    tag: str = "web-bot-auth",
  ):
    """Sign the example request over a hand-built RFC 9421 base.

    ``inner`` replaces the single-space-joined inner list of the
    Signature-Input member, and ``tag`` its tag parameter.
    """
    headers = {
      "ucp-agent": f'profile="{self.PROFILE}"',
      "signature-agent": f'sig1="{self.PROFILE}";type=jwks_uri',
      "idempotency-key": "550e8400-e29b-41d4-a716-446655440000",
      "content-type": "application/json",
      "content-digest": signing.content_digest(self.BODY),
      **(headers_update or {}),
    }
    if inner is None:
      inner = " ".join(components)
    raw = (
      f'({inner});keyid="{keyid}";created=1738617600;'
      f'expires=1738621200;tag="{tag}"'
    )
    values = {
      '"@method"': "POST",
      '"@authority"': "merchant.example.com",
      '"@path"': "/checkout-sessions",
      # RFC 9421 Section 2.1.2: the value of the sig1 member, not the field.
      '"signature-agent";key="sig1"': f'"{self.PROFILE}";type=jwks_uri',
      '"ucp-agent"': headers["ucp-agent"],
      '"idempotency-key"': headers["idempotency-key"],
      '"content-digest"': headers["content-digest"],
      '"content-type"': headers["content-type"],
      '"signature-agent"': headers["signature-agent"],
      **(values_update or {}),
    }
    lines = [f"{c}: {values[c]}" for c in components]
    base = "\n".join([*lines, f'"@signature-params": {raw}']).encode()
    key = ed25519.Ed25519PrivateKey.from_private_bytes(_b64u(RFC_ED25519_D))
    sig = base64.b64encode(key.sign(base)).decode("ascii")
    headers["signature-input"] = f"sig1={raw}"
    headers["signature"] = f"sig1=:{sig}:"
    return headers

  def _verify(self, headers: dict, kid: str = WBA_KEYID) -> str:
    jwk = dict(RFC_ED25519_JWK, kid=kid)
    return signing.verify_request(
      "POST",
      "merchant.example.com",
      "/checkout-sessions",
      "",
      headers,
      self.BODY,
      [jwk],
    )

  def test_thumbprint_vectors(self) -> None:
    """RFC 7638 thumbprints match RFC 8037 A.3 and the signatures.md keyid."""
    self.assertEqual(signing.jwk_thumbprint(RFC_ED25519_JWK), WBA_KEYID)
    self.assertEqual(
      signing.jwk_thumbprint(
        {
          "kty": "OKP",
          "crv": "Ed25519",
          "x": "11qYAYKxCrfVS_7TyWQHOg7hcvPapiMlrwIaaPcHURo",
        }
      ),
      "kPrK_qmxVWaYVA9wwBF6Iuo3vVzz7TxHCTwXBygrS4k",
    )

  def test_dictionary_member_is_reserialized(self) -> None:
    """The selected member is serialized without optional whitespace."""
    value = 'sig2="https://b.example", sig1="https://a.example";  type=jwks_uri'
    self.assertEqual(
      signing.dictionary_member(value, "sig1"),
      '"https://a.example";type=jwks_uri',
    )
    self.assertEqual(signing.dictionary_member("sig1;a, sig2", "sig1"), "?1;a")
    self.assertIsNone(signing.dictionary_member(value, "sig3"))

  def test_dual_audience_signature_verifies(self) -> None:
    """The recommended WBA-shape signature verifies via UCP-Agent keys."""
    self.assertEqual(self._verify(self._signed()), WBA_KEYID)

  def test_web_bot_auth_keyid_must_be_the_thumbprint(self) -> None:
    """Under tag=web-bot-auth a keyid other than the thumbprint is rejected."""
    headers = self._signed(keyid="test-key-ed25519")
    with self.assertRaises(signing.SignatureError) as ctx:
      self._verify(headers, kid="test-key-ed25519")
    self.assertEqual(ctx.exception.code, "signature_invalid")
    self.assertIn("thumbprint", ctx.exception.message)

  def test_present_signature_agent_must_be_covered(self) -> None:
    """A signature that leaves out the present Signature-Agent is rejected."""
    headers = self._signed(
      components=tuple(c for c in self.COMPONENTS if "signature-agent" not in c)
    )
    with self.assertRaises(signing.SignatureError) as ctx:
      self._verify(headers)
    self.assertIn("signature-agent", ctx.exception.message)

  def test_unsupported_parameter_skips_only_that_signature(self) -> None:
    """Another label's unsupported parameter does not hide a valid signature."""
    headers = self._signed()
    headers["signature-input"] = (
      'sig0=("@method";sf);keyid="x", ' + headers["signature-input"]
    )
    headers["signature"] = "sig0=:AAAA:, " + headers["signature"]
    self.assertEqual(self._verify(headers), WBA_KEYID)

  def test_inner_list_with_extra_spaces_verifies(self) -> None:
    """A signature whose inner list has extra spaces verifies as signed."""
    headers = self._signed(inner=" " + "  ".join(self.COMPONENTS))
    self.assertEqual(self._verify(headers), WBA_KEYID)

  def test_empty_inner_list_is_a_signature_error(self) -> None:
    """An inner list of only spaces fails as a SignatureError, not a crash."""
    headers = self._signed()
    headers["signature-input"] = f'sig1=( );keyid="{WBA_KEYID}"'
    with self.assertRaises(signing.SignatureError) as ctx:
      self._verify(headers)
    self.assertEqual(ctx.exception.code, "signature_invalid")

  def test_unhandled_tag_is_skipped(self) -> None:
    """A tag other than web-bot-auth is skipped (overview.md, step 1)."""
    with self.assertRaises(signing.SignatureError) as ctx:
      self._verify(self._signed(tag="other"))
    self.assertEqual(ctx.exception.code, "signature_invalid")
    self.assertIn("tag", ctx.exception.message)

  def test_unhandled_tag_skips_only_that_signature(self) -> None:
    """Another label's unhandled tag does not hide a valid signature."""
    headers = self._signed()
    headers["signature-input"] = (
      'sig0=("@method");keyid="x";tag="other", ' + headers["signature-input"]
    )
    headers["signature"] = "sig0=:AAAA:, " + headers["signature"]
    self.assertEqual(self._verify(headers), WBA_KEYID)

  def test_required_component_signed_as_one_member_is_not_covered(self) -> None:
    """A key parameter on a required component leaves the rest unbound."""
    cases = {
      # The body check finds sha-256 in the unsigned member.
      "content-digest": f"a=1, {signing.content_digest(self.BODY)}",
      "idempotency-key": "a=1, b=2",
      "ucp-agent": f'a=1, profile="{self.PROFILE}"',
    }
    for name, value in cases.items():
      with self.subTest(name):
        component = f'"{name}";key="a"'
        headers = self._signed(
          components=tuple(
            component if c == f'"{name}"' else c for c in self.COMPONENTS
          ),
          headers_update={name: value},
          values_update={component: "1"},
        )
        with self.assertRaises(signing.SignatureError) as ctx:
          self._verify(headers)
        self.assertEqual(ctx.exception.code, "signature_invalid")
        self.assertIn(name, ctx.exception.message)

  def test_signature_agent_member_must_be_the_signature_label(self) -> None:
    """signature-agent signed as another label's member is not covered."""
    component = '"signature-agent";key="other"'
    headers = self._signed(
      components=tuple(
        component if c.startswith('"signature-agent"') else c
        for c in self.COMPONENTS
      ),
      headers_update={
        "signature-agent": (
          f'sig1="{self.PROFILE}";type=jwks_uri, '
          'other="https://agent.example/keys";type=jwks_uri'
        )
      },
      values_update={component: '"https://agent.example/keys";type=jwks_uri'},
    )
    with self.assertRaises(signing.SignatureError) as ctx:
      self._verify(headers)
    self.assertEqual(ctx.exception.code, "signature_invalid")
    self.assertIn("signature-agent", ctx.exception.message)

  def test_signature_agent_signed_whole_is_covered(self) -> None:
    """signature-agent signed without a key parameter covers the field."""
    headers = self._signed(
      components=tuple(
        '"signature-agent"' if c.startswith('"signature-agent"') else c
        for c in self.COMPONENTS
      )
    )
    self.assertEqual(self._verify(headers), WBA_KEYID)

  def test_malformed_kty_is_signature_invalid(self) -> None:
    """A kty that is not a string is a malformed key, not a server error."""
    self.assertIsNone(signing.jwk_thumbprint({"kty": ["EC"]}))
    jwk = dict(RFC_ED25519_JWK, kid=WBA_KEYID, kty=["OKP"])
    with self.assertRaises(signing.SignatureError) as ctx:
      signing.verify_request(
        "POST",
        "merchant.example.com",
        "/checkout-sessions",
        "",
        self._signed(),
        self.BODY,
        [jwk],
      )
    self.assertEqual(ctx.exception.code, "signature_invalid")

  def test_dictionary_member_with_an_empty_item_is_none(self) -> None:
    """A member with no item before its parameters has no value."""
    self.assertIsNone(signing.dictionary_member("sig1=;type=jwks_uri", "sig1"))


class SsrfGuardTest(absltest.TestCase):
  """Profile-URL transport and SSRF guards."""

  def test_http_rejected_without_carveout(self) -> None:
    """Plain http is rejected unless the insecure carve-out is set."""
    with self.assertRaises(signing.SignatureError) as ctx:
      signing._assert_profile_url_allowed("http://example.com/p", False)
    self.assertEqual(ctx.exception.code, "invalid_profile_url")

  def test_metadata_address_rejected(self) -> None:
    """The cloud metadata address is rejected."""
    with self.assertRaises(signing.SignatureError):
      signing._assert_profile_url_allowed(
        "https://169.254.169.254/latest", False
      )

  def test_loopback_and_private_rejected(self) -> None:
    """Loopback and RFC 1918 hosts are rejected without the carve-out."""
    for url in ("https://127.0.0.1/p", "https://10.0.0.5/p"):
      with self.assertRaises(signing.SignatureError):
        signing._assert_profile_url_allowed(url, False)

  def test_credentials_rejected(self) -> None:
    """A URL carrying userinfo is rejected."""
    with self.assertRaises(signing.SignatureError):
      signing._assert_profile_url_allowed("https://u:p@example.com/p", False)

  def test_loopback_allowed_with_carveout(self) -> None:
    """The carve-out permits http loopback for localhost demos."""
    signing._assert_profile_url_allowed("http://127.0.0.1:8285/p", True)


class ProfileFetchTest(absltest.TestCase):
  """Key discovery from a signer profile, using a mocked transport."""

  def setUp(self) -> None:
    """Clear the key cache before each fetch test."""
    super().setUp()
    signing.clear_key_cache()

  def _fetch(self, handler) -> list:
    """Run fetch_signing_keys against a mocked httpx transport."""
    real_client = httpx.AsyncClient

    def factory(*args, **kwargs):
      kwargs["transport"] = httpx.MockTransport(handler)
      kwargs.pop("follow_redirects", None)
      return real_client(*args, follow_redirects=False, **kwargs)

    signing.httpx.AsyncClient = factory
    try:
      import asyncio

      return asyncio.run(
        signing.fetch_signing_keys(
          "https://agent.example/p", allow_insecure=True
        )
      )
    finally:
      signing.httpx.AsyncClient = real_client

  def test_reads_top_level_signing_keys(self) -> None:
    """signing_keys[] (this server's declared 2026-04-08 pin) is read.

    Read from the top level, a sibling of ucp -- not nested inside it. A
    real profile document always carries `ucp` (schema-required), so this
    is the realistic shape.
    """
    keys = self._fetch(
      lambda req: httpx.Response(
        200,
        json={"ucp": {"version": "2026-04-08"}, "signing_keys": [{"kid": "a"}]},
      )
    )
    self.assertEqual(keys[0]["kid"], "a")

  def test_reads_top_level_signing_keys_without_ucp_wrapper(self) -> None:
    """A top-level signing_keys[] array (no ucp wrapper) is read."""
    keys = self._fetch(
      lambda req: httpx.Response(200, json={"signing_keys": [{"kid": "b"}]})
    )
    self.assertEqual(keys[0]["kid"], "b")

  def test_signing_keys_nested_under_ucp_is_not_read(self) -> None:
    """signing_keys nested under ucp has no basis in the schema.

    This is not a legacy shape to tolerate -- nesting it under ucp was
    never a valid location at any pin.
    """
    with self.assertRaises(signing.SignatureError) as ctx:
      self._fetch(
        lambda req: httpx.Response(
          200, json={"ucp": {"signing_keys": [{"kid": "old"}]}}
        )
      )
    self.assertEqual(ctx.exception.code, "profile_malformed")

  def test_future_top_level_keys_is_not_yet_read(self) -> None:
    """A top-level keys[] (2026-08-25 name, ucp#566) is not yet read.

    This server has not yet moved its declared version to 2026-08-25.
    """
    with self.assertRaises(signing.SignatureError) as ctx:
      self._fetch(
        lambda req: httpx.Response(
          200, json={"ucp": {}, "keys": [{"kid": "future"}]}
        )
      )
    self.assertEqual(ctx.exception.code, "profile_malformed")

  def test_redirect_is_unreachable(self) -> None:
    """A 3xx response is treated as unreachable (no redirects allowed)."""
    with self.assertRaises(signing.SignatureError) as ctx:
      self._fetch(
        lambda req: httpx.Response(302, headers={"location": "https://x/y"})
      )
    self.assertEqual(ctx.exception.code, "profile_unreachable")

  def test_non_json_is_malformed(self) -> None:
    """A non-JSON body yields profile_malformed."""
    with self.assertRaises(signing.SignatureError) as ctx:
      self._fetch(lambda req: httpx.Response(200, text="not json"))
    self.assertEqual(ctx.exception.code, "profile_malformed")

  def test_deeply_nested_document_is_malformed(self) -> None:
    """A document nested past the limit of the decoder is profile_malformed.

    json.loads recurses once per nesting level and raises RecursionError,
    not ValueError, when the limit of the interpreter is reached, so
    response.json() let it escape the mapping. The depth that trips it sits
    a few levels under 10000 on CPython 3.12.13 and a few dozen under 1000
    on 3.11.15, and moves with the stack the call sits on; a profile is a
    document the signer publishes, so the depth is chosen by the signer.
    """
    depth = 100_000
    body = ('{"signing_keys": ' + "[" * depth + "]" * depth + "}").encode()
    with self.assertRaises(signing.SignatureError) as ctx:
      self._fetch(
        lambda req: httpx.Response(
          200, content=body, headers={"content-type": "application/json"}
        )
      )
    self.assertEqual(ctx.exception.code, "profile_malformed")

  def test_keyless_is_malformed(self) -> None:
    """A profile with no keys yields profile_malformed."""
    with self.assertRaises(signing.SignatureError) as ctx:
      self._fetch(lambda req: httpx.Response(200, json={"ucp": {}}))
    self.assertEqual(ctx.exception.code, "profile_malformed")


class DifferentialLibraryTest(absltest.TestCase):
  """Cross-check against the independent http-message-signatures library."""

  def test_es256_both_directions(self) -> None:
    """Our ES256 signature and the library's verify each other."""
    from http_message_signatures.algorithms import ECDSA_P256_SHA256

    key = ec.generate_private_key(ec.SECP256R1())
    jwk = signing.jwk_from_public_key(key.public_key(), "k")
    alg = ECDSA_P256_SHA256(private_key=key, public_key=key.public_key())
    alg.verify(signing._raw_sign(key, RFC_B26_BASE), RFC_B26_BASE)
    signing.verify_raw_signature(jwk, RFC_B26_BASE, alg.sign(RFC_B26_BASE))

  def test_ed25519_both_directions(self) -> None:
    """Our Ed25519 signature and the library's verify each other."""
    from http_message_signatures.algorithms import ED25519

    key = ed25519.Ed25519PrivateKey.generate()
    jwk = signing.jwk_from_public_key(key.public_key(), "e")
    alg = ED25519(private_key=key, public_key=key.public_key())
    alg.verify(signing._raw_sign(key, RFC_B26_BASE), RFC_B26_BASE)
    signing.verify_raw_signature(jwk, RFC_B26_BASE, alg.sign(RFC_B26_BASE))


class NormalizationTest(absltest.TestCase):
  """Verify-side normalization must match the signer's canonical base."""

  def _signed_get(self, url: str):
    key = ec.generate_private_key(ec.SECP256R1())
    jwk = signing.jwk_from_public_key(key.public_key(), "k1")
    add = signing.sign_request(key, "k1", "GET", url, {}, b"")
    headers = {
      "signature-input": add["Signature-Input"],
      "signature": add["Signature"],
    }
    return jwk, headers

  def test_authority_default_port_is_stripped(self) -> None:
    """The default port is removed per RFC 9421 Section 2.2.3.

    A signer that signs `host` still verifies when the server sees `host:443`.
    """
    jwk, headers = self._signed_get("https://merchant.example/p")
    keyid = signing.verify_request(
      "GET", "merchant.example:443", "/p", "", headers, b"", [jwk]
    )
    self.assertEqual(keyid, "k1")

  def test_empty_path_normalized_to_slash(self) -> None:
    """An empty path is the same as `/` on both sides (RFC 9421 2.2.6)."""
    jwk, headers = self._signed_get("https://merchant.example/")
    keyid = signing.verify_request(
      "GET", "merchant.example", "", "", headers, b"", [jwk]
    )
    self.assertEqual(keyid, "k1")

  def test_field_value_ows_is_trimmed(self) -> None:
    """Covered field values are OWS-trimmed per RFC 9421 Section 2.1.

    Leading or trailing whitespace on a header must not break verification.
    """
    key = ec.generate_private_key(ec.SECP256R1())
    jwk = signing.jwk_from_public_key(key.public_key(), "k1")
    body = b'{"x":1}'
    add = signing.sign_request(
      key,
      "k1",
      "POST",
      "https://m.example/o",
      {"content-type": "application/json"},
      body,
    )
    headers = {
      "content-type": "  application/json  ",  # padded OWS
      "content-digest": add["Content-Digest"],
      "signature-input": add["Signature-Input"],
      "signature": add["Signature"],
    }
    keyid = signing.verify_request(
      "POST", "m.example", "/o", "", headers, body, [jwk]
    )
    self.assertEqual(keyid, "k1")


class DigestMatchingTest(absltest.TestCase):
  """content_digest_matches rejects every malformed Content-Digest form."""

  def test_member_not_colon_wrapped(self) -> None:
    """A sha-256 member whose value is not :base64: is rejected."""
    self.assertFalse(signing.content_digest_matches("sha-256=abc", b"x"))

  def test_bad_base64_value(self) -> None:
    """A sha-256 member with undecodable base64 is rejected, not raised."""
    self.assertFalse(signing.content_digest_matches("sha-256=:@@@:", b"x"))

  def test_no_sha256_member(self) -> None:
    """A digest header without a sha-256 member does not match."""
    self.assertFalse(signing.content_digest_matches("md5=:AA==:", b"x"))


class SfEscapeTest(absltest.TestCase):
  """The structured-field splitter honours backslash escapes in strings."""

  def test_escaped_quote_inside_string(self) -> None:
    """A separator inside an escaped quoted string is not a split point."""
    parts = signing._sf_split(r'"a\"b,c" , "d"', ",")
    self.assertEqual(parts, [r'"a\"b,c"', '"d"'])


class ParserRejectionTest(absltest.TestCase):
  """Malformed Signature-Input / Signature headers return None."""

  def test_member_without_equals(self) -> None:
    """A member with no '=' is malformed."""
    self.assertIsNone(signing.parse_signature_input("sig1"))

  def test_component_not_quoted(self) -> None:
    """An unquoted component token is malformed."""
    self.assertIsNone(signing.parse_signature_input("sig1=(@method)"))

  def test_signature_member_without_equals(self) -> None:
    """A Signature member with no '=' is malformed."""
    self.assertIsNone(signing.parse_signature("sig1"))

  def test_signature_value_not_colon_wrapped(self) -> None:
    """A Signature value that is not :base64: is malformed."""
    self.assertIsNone(signing.parse_signature("sig1=abc"))

  def test_signature_bad_base64(self) -> None:
    """A Signature value with undecodable base64 is malformed."""
    self.assertIsNone(signing.parse_signature("sig1=:@@@:"))


class JwkErrorTest(absltest.TestCase):
  """public_key_from_jwk maps malformed / unsupported keys to spec codes."""

  def test_malformed_ec_jwk(self) -> None:
    """An EC JWK missing its y coordinate is signature_invalid."""
    with self.assertRaises(signing.SignatureError) as ctx:
      signing.public_key_from_jwk({"kty": "EC", "crv": "P-256", "x": "AA"})
    self.assertEqual(ctx.exception.code, "signature_invalid")

  def test_unsupported_kty(self) -> None:
    """An RSA JWK is algorithm_unsupported."""
    with self.assertRaises(signing.SignatureError) as ctx:
      signing.public_key_from_jwk({"kty": "RSA", "n": "AA", "e": "AQAB"})
    self.assertEqual(ctx.exception.code, "algorithm_unsupported")


class AuthorityHttpPortTest(absltest.TestCase):
  """_authority strips the http default port as well."""

  def test_strip_port_80(self) -> None:
    """host:80 normalises to host."""
    self.assertEqual(signing._authority("Host.Example:80"), "host.example")


class QueryAndUnresolvedTest(absltest.TestCase):
  """@query round-trips through verify; unresolvable coverage fails cleanly."""

  def test_query_signed_and_verified(self) -> None:
    """A signed request with a query string verifies (exercises @query)."""
    key = ec.generate_private_key(ec.SECP256R1())
    jwk = signing.jwk_from_public_key(key.public_key(), "k1")
    add = signing.sign_request(
      key, "k1", "GET", "https://m.example/p?a=1", {}, b""
    )
    headers = {
      "signature-input": add["Signature-Input"],
      "signature": add["Signature"],
    }
    keyid = signing.verify_request(
      "GET", "m.example", "/p", "a=1", headers, b"", [jwk]
    )
    self.assertEqual(keyid, "k1")

  def test_covered_component_absent_on_verify(self) -> None:
    """A signature covering a header absent at verify time is invalid."""
    key = ec.generate_private_key(ec.SECP256R1())
    jwk = signing.jwk_from_public_key(key.public_key(), "k1")
    # Hand-craft a Signature-Input covering a header the verifier won't have.
    raw = '("@method" "@authority" "@path" "x-custom");created=1;keyid="k1"'

    def resolve(name: str):
      table = {
        "@method": "GET",
        "@authority": "m.example",
        "@path": "/p",
        "x-custom": "v",
      }
      return table.get(name)

    base = signing.build_signature_base(
      ["@method", "@authority", "@path", "x-custom"], raw, resolve
    )
    sig = signing._raw_sign(key, base)
    headers = {
      "signature-input": f"sig1={raw}",
      "signature": "sig1=:" + base64.b64encode(sig).decode() + ":",
    }
    with self.assertRaises(signing.SignatureError) as ctx:
      signing.verify_request("GET", "m.example", "/p", "", headers, b"", [jwk])
    self.assertEqual(ctx.exception.code, "signature_invalid")


class ExtractKeysTest(absltest.TestCase):
  """_extract_keys reads the top-level signing_keys[] and tolerates junk.

  This server's declared 2026-04-08 version defines signing_keys[] as a
  sibling of ucp, never nested inside it.
  """

  def test_non_dict_document(self) -> None:
    """A non-object profile yields no keys, not an error."""
    self.assertEqual(signing._extract_keys(["not", "a", "dict"]), [])

  def test_reads_top_level_signing_keys(self) -> None:
    """Top-level signing_keys[], a sibling of ucp, is the canonical source."""
    doc = {"ucp": {"version": "2026-04-08"}, "signing_keys": [{"kid": "k"}]}
    self.assertEqual(signing._extract_keys(doc), [{"kid": "k"}])

  def test_signing_keys_nested_under_ucp_is_not_read(self) -> None:
    """signing_keys[] nested under ucp is not read.

    It is a top-level field only.
    """
    doc = {"ucp": {"signing_keys": [{"kid": "old"}]}}
    self.assertEqual(signing._extract_keys(doc), [])

  def test_keys_nested_under_ucp_is_not_read(self) -> None:
    """keys[] nested under ucp is not read.

    No schema at any pin nests keys under ucp.
    """
    doc = {"ucp": {"keys": [{"kid": "k"}]}}
    self.assertEqual(signing._extract_keys(doc), [])

  def test_future_top_level_keys_is_not_read(self) -> None:
    """A top-level keys[] (the 2026-08-25 name) is not read.

    This server declares 2026-04-08.
    """
    doc = {"ucp": {"version": "2026-04-08"}, "keys": [{"kid": "future"}]}
    self.assertEqual(signing._extract_keys(doc), [])

  def test_signing_keys_that_is_not_an_array_yields_no_keys(self) -> None:
    """A signing_keys of any other type publishes no keys and raises nothing."""
    for value in (2030, True, "xts-2030", {"kid": "k"}):
      self.assertEqual(signing._extract_keys({"signing_keys": value}), [])


class SigCapableTest(absltest.TestCase):
  """Signature-capable key filtering (ucp#566).

  The verifier resolves keyid only among keys usable for verification, skipping
  use:enc / key_ops-without-verify per RFC 7517 Sections 4.2 and 4.3.
  """

  def _signed(self, jwk_extra: dict):
    """Sign a GET with a fresh key; return (published_jwk, headers)."""
    key = ec.generate_private_key(ec.SECP256R1())
    jwk = signing.jwk_from_public_key(key.public_key(), "k1")
    jwk = {**jwk, **jwk_extra}
    add = signing.sign_request(key, "k1", "GET", "https://m.example/p", {}, b"")
    headers = {
      "signature-input": add["Signature-Input"],
      "signature": add["Signature"],
    }
    return jwk, headers

  def test_use_sig_key_verifies(self) -> None:
    """A key marked use:"sig" is signature-capable and verifies."""
    jwk, headers = self._signed({"use": "sig"})
    self.assertEqual(
      signing.verify_request("GET", "m.example", "/p", "", headers, b"", [jwk]),
      "k1",
    )

  def test_use_absent_key_verifies(self) -> None:
    """A key with no `use` member is signature-capable (use is OPTIONAL)."""
    jwk, headers = self._signed({})
    jwk.pop("use", None)
    self.assertEqual(
      signing.verify_request("GET", "m.example", "/p", "", headers, b"", [jwk]),
      "k1",
    )

  def test_use_enc_key_is_skipped(self) -> None:
    """A use:"enc" key with the matching kid is not used; key_not_found."""
    jwk, headers = self._signed({"use": "enc"})
    with self.assertRaises(signing.SignatureError) as ctx:
      signing.verify_request("GET", "m.example", "/p", "", headers, b"", [jwk])
    self.assertEqual(ctx.exception.code, "key_not_found")

  def test_key_ops_without_verify_is_skipped(self) -> None:
    """A key whose key_ops is present but omits "verify" is skipped."""
    jwk, headers = self._signed({"key_ops": ["encrypt", "decrypt"]})
    with self.assertRaises(signing.SignatureError) as ctx:
      signing.verify_request("GET", "m.example", "/p", "", headers, b"", [jwk])
    self.assertEqual(ctx.exception.code, "key_not_found")

  def test_key_ops_with_verify_is_capable(self) -> None:
    """A key whose key_ops includes "verify" is signature-capable."""
    jwk, headers = self._signed({"key_ops": ["verify"]})
    self.assertEqual(
      signing.verify_request("GET", "m.example", "/p", "", headers, b"", [jwk]),
      "k1",
    )


class KeyCacheTest(absltest.TestCase):
  """fetch_signing_keys serves a cached result on the second call."""

  def test_second_call_is_cached(self) -> None:
    """A fresh cache entry is returned without any network fetch."""
    import asyncio

    signing.clear_key_cache()
    jwk = {"kty": "EC", "crv": "P-256", "kid": "k", "x": "AA", "y": "AA"}
    url = "https://signer.example/.well-known/ucp"
    signing._KEY_CACHE[url] = (time.time() + 300, [jwk])
    keys = asyncio.run(signing.fetch_signing_keys(url, allow_insecure=False))
    self.assertEqual(keys, [jwk])
    signing.clear_key_cache()


class ProfileUrlFaultTest(absltest.TestCase):
  """Profile URL faults that the standard library or httpx raise on."""

  def test_invalid_ipv6_literal_is_invalid_profile_url(self) -> None:
    """Urlsplit raises ValueError on an unterminated IPv6 literal."""
    with self.assertRaises(signing.SignatureError) as ctx:
      signing._assert_profile_url_allowed("https://[::1", False)
    self.assertEqual(ctx.exception.code, "invalid_profile_url")

  def test_non_numeric_port_is_invalid_profile_url(self) -> None:
    """SplitResult.port raises ValueError on a port that is not a number."""
    with self.assertRaises(signing.SignatureError) as ctx:
      signing._assert_profile_url_allowed("https://example.com:xts/p", False)
    self.assertEqual(ctx.exception.code, "invalid_profile_url")

  def test_overlong_host_label_is_invalid_profile_url(self) -> None:
    """Getaddrinfo raises UnicodeError before any lookup on a label over 63."""
    with self.assertRaises(signing.SignatureError) as ctx:
      signing._assert_profile_url_allowed(
        "https://" + "a" * 70 + ".example/p", False
      )
    self.assertEqual(ctx.exception.code, "invalid_profile_url")

  def test_control_character_in_url_is_invalid_profile_url(self) -> None:
    """httpx.InvalidURL is not an HTTPError and must still map to the code."""
    import asyncio

    signing.clear_key_cache()
    with self.assertRaises(signing.SignatureError) as ctx:
      asyncio.run(
        signing.fetch_signing_keys(
          "https://platform.example/\tprofile", allow_insecure=True
        )
      )
    self.assertEqual(ctx.exception.code, "invalid_profile_url")

  def test_invalid_a_label_in_host_is_invalid_profile_url(self) -> None:
    """idna.IDNAError is a UnicodeError, not an HTTPError, and must map too.

    httpx decodes an ``xn--`` host label while preparing the request, before
    any connection, and the idna package raises on an A-label that is not
    valid Punycode. urlsplit and the host check both accept the label, so
    this is the third place a malformed profile URL surfaces.
    """
    import asyncio

    signing.clear_key_cache()
    with self.assertRaises(signing.SignatureError) as ctx:
      asyncio.run(
        signing.fetch_signing_keys("https://xn--0/profile", allow_insecure=True)
      )
    self.assertEqual(ctx.exception.code, "invalid_profile_url")


class ProxyEnvironmentTest(absltest.TestCase):
  """A malformed proxy variable on the server is a fault of the operator."""

  def test_malformed_proxy_variable_is_not_the_profile_url_fault(self) -> None:
    """Httpx parses ALL_PROXY when the client is built, before any request.

    The InvalidURL it raises names the environment of the server, not the
    profile URL the client sent, so it must not be reported as
    invalid_profile_url and must not be logged and allowed in the default
    mode. It stays a server fault, as on main.

    Every other proxy variable is removed for the duration of the call, in
    any spelling: urllib reads the variables whose name ends in ``_proxy``
    case insensitively and lets a lowercase spelling override an uppercase
    one, and httpx ignores every proxy variable once ``no_proxy`` carries a
    ``*``. Either would let the shell of whoever runs the suite turn this
    into a connection attempt and a different error.
    """
    import asyncio
    import os
    from unittest import mock

    signing.clear_key_cache()
    without_proxies = {
      name: value
      for name, value in os.environ.items()
      if not name.lower().endswith("_proxy")
    }
    with (
      mock.patch.dict(
        os.environ, without_proxies | {"ALL_PROXY": "http://[::1"}, clear=True
      ),
      self.assertRaises(httpx.InvalidURL),
    ):
      asyncio.run(
        signing.fetch_signing_keys(
          "http://127.0.0.1:9/profile", allow_insecure=True
        )
      )


class MalformedJwkTest(absltest.TestCase):
  """A profile the signer controls may publish keys of any shape.

  Every shape below escaped verify_request as AttributeError or TypeError
  before the guards, which a server answers as a bare 500 even when it is not
  enforcing signatures. Each must be a SignatureError instead.
  """

  HEADERS = {
    "signature-input": 'sig1=("@method" "@authority" "@path");keyid="k1"',
    "signature": "sig1=:AAAA:",
  }

  def _verify(self, keys: list) -> None:
    signing.verify_request(
      "POST", "merchant.test", "/checkout-sessions", "", self.HEADERS, b"", keys
    )

  def test_non_object_key_is_skipped(self) -> None:
    """A signing_keys[] entry that is not an object is not a key."""
    with self.assertRaises(signing.SignatureError) as ctx:
      self._verify(["abc", None, 5])
    self.assertEqual(ctx.exception.code, "key_not_found")

  def test_key_ops_of_the_wrong_type_is_not_signature_capable(self) -> None:
    """key_ops is an array (RFC 7517 Section 4.3); anything else is skipped.

    A number raised TypeError before the guard. A string containing verify
    and an object with a verify member passed the membership test and were
    treated as signature capable; each is skipped now, the behaviour change
    this fix discloses.
    """
    jwk = {"kid": "k1", "kty": "EC", "crv": "P-256", "x": "AA", "y": "AA"}
    for key_ops in (5, "verify", "xverifyx", {"verify": 1}):
      with self.assertRaises(signing.SignatureError) as ctx:
        self._verify([jwk | {"key_ops": key_ops}])
      self.assertEqual(ctx.exception.code, "key_not_found", repr(key_ops))

  def test_malformed_coordinates_and_curve_are_signature_invalid(self) -> None:
    """Coordinates or a curve of the wrong type are a malformed JWK."""
    for jwk in (
      {"kid": "k1", "kty": "OKP", "crv": "Ed25519", "x": 5},
      {"kid": "k1", "kty": "EC", "crv": ["P-256"], "x": "AA", "y": "AA"},
      {"kid": "k1", "kty": "EC", "crv": "P-256", "x": ["a"], "y": "AA"},
    ):
      with self.assertRaises(signing.SignatureError) as ctx:
        self._verify([jwk])
      self.assertEqual(ctx.exception.code, "signature_invalid")

  def test_kid_of_the_wrong_type_is_not_matched(self) -> None:
    """Kid is a string (RFC 7517 Section 4.5); any other shape never matches."""
    jwk = {"kty": "EC", "crv": "P-256", "x": "AA", "y": "AA"}
    with self.assertRaises(signing.SignatureError) as ctx:
      self._verify([jwk | {"kid": ["k1"]}, jwk | {"kid": {"k": 1}}])
    self.assertEqual(ctx.exception.code, "key_not_found")

  def test_key_without_kid_is_not_matched_by_a_signature_without_keyid(
    self,
  ) -> None:
    """A published key with no kid is never the key a signature names.

    A Signature-Input without a keyid parameter reads as None, and so did
    the kid of a published key that omits the member, so the lookup matched
    the two and a signature made with such a key verified. kid is a required
    string member of every signing_keys[] entry (profile_schema.json), so a
    key without one cannot be found by kid and the candidate skips as
    key_not_found, as it does for a keyid that names no key.
    """
    key = ec.generate_private_key(ec.SECP256R1())
    jwk = signing.jwk_from_public_key(key.public_key(), "k1")
    del jwk["kid"]
    components = ["@method", "@authority", "@path"]
    params = '("@method" "@authority" "@path");created=1893456000'
    resolve = {"@method": "GET", "@authority": "m.example", "@path": "/p"}.get
    base = signing.build_signature_base(components, params, resolve)
    signature = signing._raw_sign(key, base)
    # The signature itself is sound: only the lookup must turn it away.
    signing.verify_raw_signature(jwk, base, signature)
    headers = {
      "signature-input": f"sig1={params}",
      "signature": "sig1=:" + base64.b64encode(signature).decode("ascii") + ":",
    }
    with self.assertRaises(signing.SignatureError) as ctx:
      signing.verify_request("GET", "m.example", "/p", "", headers, b"", [jwk])
    self.assertEqual(ctx.exception.code, "key_not_found")

  def test_extract_keys_keeps_only_objects(self) -> None:
    """_extract_keys returns the object entries of signing_keys[] only."""
    document = {"signing_keys": [1, {"kid": "k1"}, None, "x"]}
    self.assertEqual(signing._extract_keys(document), [{"kid": "k1"}])


class SsrfResolveTest(absltest.TestCase):
  """Profile-URL host vetting: resolve failures, hostless URLs, public pass."""

  def test_unresolvable_host(self) -> None:
    """A DNS failure on the profile host is profile_unreachable (424)."""
    with self.assertRaises(signing.SignatureError) as ctx:
      signing._assert_profile_url_allowed(
        "https://nonexistent.invalid.example./x", allow_insecure=False
      )
    self.assertEqual(ctx.exception.code, "profile_unreachable")

  def test_hostless_url_rejected(self) -> None:
    """A URL with no host is invalid_profile_url."""
    with self.assertRaises(signing.SignatureError) as ctx:
      signing._assert_profile_url_allowed("https:///x", allow_insecure=False)
    self.assertEqual(ctx.exception.code, "invalid_profile_url")

  def test_public_host_allowed(self) -> None:
    """A host resolving to a public address passes the SSRF guard."""
    import socket
    from unittest import mock

    infos = [(socket.AF_INET, None, None, "", ("93.184.216.34", 443))]
    with mock.patch.object(socket, "getaddrinfo", return_value=infos):
      signing._assert_profile_url_allowed(
        "https://public.example/.well-known/ucp", allow_insecure=False
      )


class BodyWithoutDigestTest(absltest.TestCase):
  """A bodied request whose Content-Digest header is absent is rejected."""

  def test_body_without_content_digest_rejected(self) -> None:
    """Signing covers content-digest; dropping the header fails verification."""
    key = ec.generate_private_key(ec.SECP256R1())
    jwk = signing.jwk_from_public_key(key.public_key(), "k1")
    body = b'{"x":1}'
    add = signing.sign_request(
      key,
      "k1",
      "POST",
      "https://m.example/o",
      {"content-type": "application/json"},
      body,
    )
    headers = {
      "content-type": "application/json",
      "signature-input": add["Signature-Input"],
      "signature": add["Signature"],
    }  # Content-Digest deliberately omitted
    with self.assertRaises(signing.SignatureError) as ctx:
      signing.verify_request(
        "POST", "m.example", "/o", "", headers, body, [jwk]
      )
    self.assertEqual(ctx.exception.code, "digest_mismatch")


class VerifyMissingSignatureTest(absltest.TestCase):
  """verify_request handles a present-but-unusable signature header set."""

  def test_malformed_input_is_signature_missing(self) -> None:
    """A malformed Signature-Input (parses to None) yields signature_missing."""
    headers = {"signature-input": "garbage", "signature": "sig1=:AA==:"}
    with self.assertRaises(signing.SignatureError) as ctx:
      signing.verify_request("GET", "m.example", "/p", "", headers, b"", [])
    self.assertEqual(ctx.exception.code, "signature_missing")

  def test_label_without_matching_signature_is_skipped(self) -> None:
    """A label with no matching Signature member is skipped; request fails."""
    key = ec.generate_private_key(ec.SECP256R1())
    jwk = signing.jwk_from_public_key(key.public_key(), "k1")
    add = signing.sign_request(key, "k1", "GET", "https://m.example/p", {}, b"")
    # Relabel Signature-Input to sig2 while Signature stays sig1: no match.
    headers = {
      "signature-input": add["Signature-Input"].replace("sig1=", "sig2=", 1),
      "signature": add["Signature"],
    }
    with self.assertRaises(signing.SignatureError):
      signing.verify_request("GET", "m.example", "/p", "", headers, b"", [jwk])


class SfSplitEdgeTest(absltest.TestCase):
  """_sf_split trailing-separator and empty-tail handling."""

  def test_trailing_separator_has_no_empty_tail(self) -> None:
    """A trailing separator does not emit an empty final segment."""
    self.assertEqual(signing._sf_split("a,", ","), ["a"])

  def test_empty_input_returns_empty(self) -> None:
    """An empty string splits to no segments."""
    self.assertEqual(signing._sf_split("", ","), [])


class ParseEmptyTest(absltest.TestCase):
  """parse_signature_input guards empty and non-string input."""

  def test_empty_string(self) -> None:
    """An empty header parses to None."""
    self.assertIsNone(signing.parse_signature_input(""))


class ExtraComponentsTest(absltest.TestCase):
  """sign_request can cover caller-requested headers beyond the UCP minimum.

  RFC 9421 lets a signer cover any component; the UCP table is the required
  floor. Webhook deliveries use this to bind the Standard Webhooks headers
  (Webhook-Id, Webhook-Timestamp) into the signature.
  """

  def test_extra_components_are_covered_and_verify(self) -> None:
    """Requested present headers join the signed set; the result verifies."""
    key = ec.generate_private_key(ec.SECP256R1())
    jwk = signing.jwk_from_public_key(key.public_key(), "k1")
    headers = {
      "UCP-Agent": 'profile="https://m.example/.well-known/ucp"',
      "Idempotency-Key": "evt-1",
      "Webhook-Id": "evt-1",
      "Webhook-Timestamp": "1700000000",
    }
    body = b'{"id":"ord_1"}'
    add = signing.sign_request(
      key,
      "k1",
      "POST",
      "https://platform.example/hook?token=t",
      headers,
      body,
      extra_components=("webhook-id", "webhook-timestamp"),
    )
    parsed = signing.parse_signature_input(add["Signature-Input"])
    components = parsed["sig1"]["components"]
    self.assertIn("webhook-id", components)
    self.assertIn("webhook-timestamp", components)
    # The UCP required floor is still fully covered.
    for required in (
      "@method",
      "@authority",
      "@path",
      "@query",
      "content-digest",
      "content-type",
      "idempotency-key",
      "ucp-agent",
    ):
      self.assertIn(required, components)
    merged = {k.lower(): v for k, v in {**headers, **add}.items()}
    keyid = signing.verify_request(
      "POST", "platform.example", "/hook", "token=t", merged, body, [jwk]
    )
    self.assertEqual(keyid, "k1")

  def test_absent_extra_component_is_skipped(self) -> None:
    """An extra component whose header is absent is not declared as signed."""
    key = ec.generate_private_key(ec.SECP256R1())
    add = signing.sign_request(
      key,
      "k1",
      "GET",
      "https://m.example/p",
      {},
      b"",
      extra_components=("webhook-id",),
    )
    parsed = signing.parse_signature_input(add["Signature-Input"])
    self.assertNotIn("webhook-id", parsed["sig1"]["components"])

  def test_extra_component_never_duplicates_required(self) -> None:
    """A requested component already in the required set appears once."""
    key = ec.generate_private_key(ec.SECP256R1())
    headers = {"UCP-Agent": 'profile="https://m.example/.well-known/ucp"'}
    add = signing.sign_request(
      key,
      "k1",
      "GET",
      "https://m.example/p",
      headers,
      b"",
      extra_components=("ucp-agent",),
    )
    parsed = signing.parse_signature_input(add["Signature-Input"])
    self.assertEqual(parsed["sig1"]["components"].count("ucp-agent"), 1)


class ParseParenDepthTest(absltest.TestCase):
  """The component-list paren scanner handles nested and unbalanced parens."""

  def test_nested_parens_are_balanced(self) -> None:
    """Balanced inner parens drive depth >1 then back without breaking early.

    RFC 9421 component identifiers never contain '(' (they are @-derived names
    or lowercase field names), so this only exercises the scanner's depth
    accounting on adversarial input: it must find the true closing paren.
    """
    parsed = signing.parse_signature_input('sig1=("@method" "@path");created=1')
    self.assertEqual(parsed["sig1"]["components"], ["@method", "@path"])
    # An embedded '(' (not valid per RFC 9421) confuses the naive scan; it must
    # degrade safely to no usable components, never crash or over-accept.
    embedded = signing.parse_signature_input('sig1=("a(b" "c");created=1')
    self.assertTrue(embedded is None or not embedded["sig1"]["components"])

  def test_unclosed_paren_yields_no_components(self) -> None:
    """An unbalanced '(' never returns depth 0; parsing does not crash."""
    parsed = signing.parse_signature_input('sig1=("a";created=1')
    self.assertTrue(parsed is None or not parsed["sig1"]["components"])


class KeyRotationRefreshTest(absltest.TestCase):
  """Fetching Rule 6: force-refresh cached profile once per TTL floor/origin."""

  PROFILE = "https://agent.example/.well-known/ucp"
  TARGET = "https://merchant.example/checkout-sessions"
  BODY = b'{"line_items":[]}'

  def setUp(self) -> None:
    """Clear cache state and generate two distinct P-256 signing keys."""
    super().setUp()
    signing.clear_key_cache()
    self.key_v1 = ec.generate_private_key(ec.SECP256R1())
    self.jwk_v1 = signing.jwk_from_public_key(self.key_v1.public_key(), "k1")
    self.key_v2 = ec.generate_private_key(ec.SECP256R1())
    self.jwk_v2 = signing.jwk_from_public_key(self.key_v2.public_key(), "k2")

  def tearDown(self) -> None:
    """Reset module-level caches after each test."""
    signing.clear_key_cache()
    super().tearDown()

  def _signed_headers(
    self, key, kid: str, profile_url: str = PROFILE
  ) -> dict[str, str]:
    """Build lowercase signed request headers for profile verification."""
    base_headers = {
      "UCP-Agent": f'profile="{profile_url}"',
      "Idempotency-Key": "idem-1",
      "Content-Type": "application/json",
    }
    add = signing.sign_request(
      key, kid, "POST", self.TARGET, base_headers, self.BODY
    )
    return {k.lower(): v for k, v in {**base_headers, **add}.items()}

  def _with_transport(self, handler):
    """Context manager installing a mocked httpx transport on ``signing``."""
    from contextlib import contextmanager

    @contextmanager
    def _cm():
      real_client = httpx.AsyncClient

      def factory(*args, **kwargs):
        kwargs["transport"] = httpx.MockTransport(handler)
        kwargs.pop("follow_redirects", None)
        return real_client(*args, follow_redirects=False, **kwargs)

      signing.httpx.AsyncClient = factory
      try:
        yield
      finally:
        signing.httpx.AsyncClient = real_client

    return _cm()

  def _verify(self, headers: dict[str, str], profile_url: str = PROFILE) -> str:
    """Run ``verify_request_from_profile`` synchronously for a test case."""
    import asyncio

    return asyncio.run(
      signing.verify_request_from_profile(
        "POST",
        "merchant.example",
        "/checkout-sessions",
        "",
        headers,
        self.BODY,
        profile_url,
        allow_insecure=True,
      )
    )

  def test_rotated_kid_triggers_single_refetch_and_verifies(self) -> None:
    """A rotated kid against a warm cache re-fetches once and verifies."""
    published = [self.jwk_v1]
    fetches: list[str] = []

    def handler(req: httpx.Request) -> httpx.Response:
      fetches.append(str(req.url))
      return httpx.Response(200, json={"signing_keys": list(published)})

    with self._with_transport(handler):
      self.assertEqual(
        self._verify(self._signed_headers(self.key_v1, "k1")), "k1"
      )
      self.assertEqual(len(fetches), 1)

      # Signer rotates to k2 while k1's 300s cache entry is still fresh.
      published.append(self.jwk_v2)
      self.assertEqual(
        self._verify(self._signed_headers(self.key_v2, "k2")), "k2"
      )
      self.assertEqual(len(fetches), 2)

      # Subsequent k2 requests hit the updated cache without another fetch.
      self.assertEqual(
        self._verify(self._signed_headers(self.key_v2, "k2")), "k2"
      )
      self.assertEqual(len(fetches), 2)

  def test_unknown_kid_spam_capped_at_one_forced_refresh_per_floor(
    self,
  ) -> None:
    """Multiple unknown kids within 60s trigger at most one forced refresh."""
    from unittest import mock

    now = 1_700_000_000.0
    published = [self.jwk_v1]
    fetches = 0

    def handler(req: httpx.Request) -> httpx.Response:
      del req
      nonlocal fetches
      fetches += 1
      return httpx.Response(200, json={"signing_keys": list(published)})

    with (
      self._with_transport(handler),
      mock.patch.object(signing.time, "time", side_effect=lambda: now),
    ):
      self.assertEqual(
        self._verify(self._signed_headers(self.key_v1, "k1")), "k1"
      )
      self.assertEqual(fetches, 1)

      # Five attacker requests with distinct unknown kids arrive within 60s.
      now += 5.0
      for i in range(5):
        attacker = ec.generate_private_key(ec.SECP256R1())
        with self.assertRaises(signing.SignatureError) as ctx:
          self._verify(self._signed_headers(attacker, f"attacker-{i}"))
        self.assertEqual(ctx.exception.code, "key_not_found")
        now += 1.0

      # Exactly one forced refresh ran across all five unknown-kid failures.
      self.assertEqual(fetches, 2)

      # Once the 60s TTL floor elapses (still inside the 300s cache TTL), a
      # legitimate rotation can force-refresh again.
      now += 60.0
      published.append(self.jwk_v2)
      self.assertEqual(
        self._verify(self._signed_headers(self.key_v2, "k2")), "k2"
      )
      self.assertEqual(fetches, 3)

  def test_per_origin_rate_limit_shared_across_paths_and_host_spellings(
    self,
  ) -> None:
    """Different paths on the same origin share the 60s refresh budget."""
    url_a = "https://agent.example/profiles/a"
    url_b = "https://agent.example/profiles/b"
    url_c = "https://AGENT.EXAMPLE:443/profiles/c"
    other_origin = "https://other.example/profiles/a"
    fetches: list[str] = []

    def handler(req: httpx.Request) -> httpx.Response:
      fetches.append(str(req.url))
      if req.url.host == "other.example":
        return httpx.Response(
          200, json={"signing_keys": [self.jwk_v1, self.jwk_v2]}
        )
      return httpx.Response(200, json={"signing_keys": [self.jwk_v1]})

    with self._with_transport(handler):
      # Warm the cache for three URLs on agent.example and one on other.example.
      for url in (url_a, url_b, url_c, other_origin):
        self.assertEqual(
          self._verify(self._signed_headers(self.key_v1, "k1", url), url), "k1"
        )
      self.assertEqual(len(fetches), 4)

      # Unknown kid on url_a spends agent.example's 60s refresh budget.
      with self.assertRaises(signing.SignatureError) as ctx:
        self._verify(self._signed_headers(self.key_v2, "k2", url_a), url_a)
      self.assertEqual(ctx.exception.code, "key_not_found")
      self.assertEqual(len(fetches), 5)

      # url_b and url_c share agent.example's origin and must not re-fetch.
      for url in (url_b, url_c):
        with self.assertRaises(signing.SignatureError) as ctx:
          self._verify(self._signed_headers(self.key_v2, "k2", url), url)
        self.assertEqual(ctx.exception.code, "key_not_found")
      self.assertEqual(len(fetches), 5)

      # A distinct origin has its own independent refresh budget.
      signing._KEY_CACHE[other_origin] = (time.time() + 300, [self.jwk_v1])
      self.assertEqual(
        self._verify(
          self._signed_headers(self.key_v2, "k2", other_origin), other_origin
        ),
        "k2",
      )
      self.assertEqual(len(fetches), 6)

  def test_cold_cache_unknown_kid_fetches_once_without_burning_floor(
    self,
  ) -> None:
    """A cold-cache miss with an unknown kid does not immediately re-fetch."""
    published = [self.jwk_v1]
    fetches = 0

    def handler(req: httpx.Request) -> httpx.Response:
      del req
      nonlocal fetches
      fetches += 1
      return httpx.Response(200, json={"signing_keys": list(published)})

    with self._with_transport(handler):
      attacker = ec.generate_private_key(ec.SECP256R1())
      with self.assertRaises(signing.SignatureError) as ctx:
        self._verify(self._signed_headers(attacker, "nonexistent"))
      self.assertEqual(ctx.exception.code, "key_not_found")
      # Only the initial cache-miss fetch ran; no redundant second fetch, and
      # the origin's forced-refresh budget remains intact for a real rotation.
      self.assertEqual(fetches, 1)

      published.append(self.jwk_v2)
      self.assertEqual(
        self._verify(self._signed_headers(self.key_v2, "k2")), "k2"
      )
      self.assertEqual(fetches, 2)

  def test_transient_fetch_error_preserves_cached_keys_and_rate_limits(
    self,
  ) -> None:
    """A failed refresh keeps existing cached keys and enforces the 60s cap."""
    healthy = True
    fetches = 0

    def handler(req: httpx.Request) -> httpx.Response:
      del req
      nonlocal fetches
      fetches += 1
      if not healthy:
        return httpx.Response(503, text="upstream unavailable")
      return httpx.Response(200, json={"signing_keys": [self.jwk_v1]})

    with self._with_transport(handler):
      self.assertEqual(
        self._verify(self._signed_headers(self.key_v1, "k1")), "k1"
      )
      self.assertEqual(fetches, 1)

      # Profile endpoint suffers a 503 outage during an unknown-kid refresh.
      healthy = False
      with self.assertRaises(signing.SignatureError) as ctx:
        self._verify(self._signed_headers(self.key_v2, "k2"))
      self.assertEqual(ctx.exception.code, "profile_unreachable")
      self.assertEqual(fetches, 2)

      # Existing cached key k1 was not evicted and still verifies from cache.
      self.assertEqual(
        self._verify(self._signed_headers(self.key_v1, "k1")), "k1"
      )
      self.assertEqual(fetches, 2)

      # Further unknown-kid attempts within 60s do not hammer the 503 origin.
      attacker = ec.generate_private_key(ec.SECP256R1())
      with self.assertRaises(signing.SignatureError) as ctx:
        self._verify(self._signed_headers(attacker, "other-unknown"))
      self.assertEqual(ctx.exception.code, "key_not_found")
      self.assertEqual(fetches, 2)

  def test_concurrent_rotation_burst_coalesces_to_single_refetch(self) -> None:
    """Concurrent requests with a rotated kid share one in-flight refresh."""
    import asyncio

    published = [self.jwk_v1]
    fetches = 0

    async def handler(req: httpx.Request) -> httpx.Response:
      del req
      nonlocal fetches
      fetches += 1
      await asyncio.sleep(0.01)
      return httpx.Response(200, json={"signing_keys": list(published)})

    with self._with_transport(handler):
      self.assertEqual(
        self._verify(self._signed_headers(self.key_v1, "k1")), "k1"
      )
      self.assertEqual(fetches, 1)

      published.append(self.jwk_v2)

      async def burst() -> list[str]:
        return await asyncio.gather(
          *(
            signing.verify_request_from_profile(
              "POST",
              "merchant.example",
              "/checkout-sessions",
              "",
              self._signed_headers(self.key_v2, "k2"),
              self.BODY,
              self.PROFILE,
              allow_insecure=True,
            )
            for _ in range(8)
          )
        )

      results = asyncio.run(burst())
      self.assertEqual(results, ["k2"] * 8)
      self.assertEqual(fetches, 2)

  def test_multi_signature_unknown_kid_not_masked_by_later_skipped_label(
    self,
  ) -> None:
    """An unknown-kid candidate triggers refresh even if a later label skips."""
    published = [self.jwk_v1]
    fetches = 0

    def handler(req: httpx.Request) -> httpx.Response:
      del req
      nonlocal fetches
      fetches += 1
      return httpx.Response(200, json={"signing_keys": list(published)})

    with self._with_transport(handler):
      self.assertEqual(
        self._verify(self._signed_headers(self.key_v1, "k1")), "k1"
      )
      published.append(self.jwk_v2)
      headers = self._signed_headers(self.key_v2, "k2")
      # Append a second signature carrying an unhandled tag, which would
      # otherwise overwrite last_error with signature_invalid.
      headers["signature-input"] += ', sig2=("@method");keyid="x";tag="other"'
      headers["signature"] += ", sig2=:AAAA:"
      self.assertEqual(self._verify(headers), "k2")
      self.assertEqual(fetches, 2)

  def test_missing_keyid_does_not_trigger_forced_refresh(self) -> None:
    """A signature omitting keyid can never match a key and skips re-fetch."""
    fetches = 0

    def handler(req: httpx.Request) -> httpx.Response:
      del req
      nonlocal fetches
      fetches += 1
      return httpx.Response(200, json={"signing_keys": [self.jwk_v1]})

    with self._with_transport(handler):
      self.assertEqual(
        self._verify(self._signed_headers(self.key_v1, "k1")), "k1"
      )
      self.assertEqual(fetches, 1)
      headers = {
        "ucp-agent": f'profile="{self.PROFILE}"',
        "signature-input": 'sig1=("@method" "@authority" "@path" "ucp-agent")',
        "signature": "sig1=:AAAA:",
      }
      with self.assertRaises(signing.SignatureError) as ctx:
        import asyncio

        asyncio.run(
          signing.verify_request_from_profile(
            "GET",
            "merchant.example",
            "/p",
            "",
            headers,
            b"",
            self.PROFILE,
            allow_insecure=True,
          )
        )
      self.assertEqual(ctx.exception.code, "key_not_found")
      self.assertEqual(fetches, 1)


if __name__ == "__main__":
  absltest.main()
