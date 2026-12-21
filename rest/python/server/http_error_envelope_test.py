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

"""Framework HTTP errors use the UCP error envelope, not {"detail": ...}."""

from absl import flags
from absl.testing import absltest
import config
from fastapi.testclient import TestClient
from server.server import app


class HttpErrorEnvelopeTest(absltest.TestCase):
  """Unknown routes and disallowed methods answer in the UCP envelope."""

  def setUp(self) -> None:
    """Parse flags and build a test client."""
    flags.FLAGS(["test"])
    super().setUp()
    self.client = TestClient(app)

  def _assert_envelope(self, response, status: int, code: str) -> None:
    self.assertEqual(response.status_code, status, response.text)
    data = response.json()
    self.assertNotIn("detail", data)
    self.assertEqual(
      data["ucp"],
      {"version": config.get_server_version(), "status": "error"},
    )
    self.assertLen(data["messages"], 1)
    message = data["messages"][0]
    self.assertEqual(message["type"], "error")
    self.assertEqual(message["code"], code)
    self.assertEqual(message["severity"], "unrecoverable")
    self.assertTrue(message["content"])

  def test_unknown_route_uses_envelope(self) -> None:
    """A path the server does not serve answers 404 in the envelope."""
    self._assert_envelope(
      self.client.get("/no-such-route"), 404, "RESOURCE_NOT_FOUND"
    )

  def test_disallowed_method_uses_envelope_and_keeps_allow(self) -> None:
    """A method the endpoint does not allow answers 405 and keeps Allow."""
    response = self.client.delete("/checkout-sessions/some-id")
    self._assert_envelope(response, 405, "METHOD_NOT_ALLOWED")
    self.assertIn("GET", response.headers.get("allow", ""))

  def test_simulation_secret_rejection_uses_envelope(self) -> None:
    """The simulation endpoint's HTTPException answers in the envelope."""
    response = self.client.post("/testing/simulate-shipping/some-id")
    self.assertNotIn("detail", response.json())
    self.assertEqual(response.json()["ucp"]["status"], "error")


if __name__ == "__main__":
  absltest.main()
