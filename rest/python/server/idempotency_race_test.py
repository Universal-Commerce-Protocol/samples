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

"""Concurrent idempotency: one key raced against itself.

Idempotency is only a promise if it holds when the retries ARRIVE AT ONCE,
which is the case a sequential test cannot reach. Every idempotent write here
reads the record, finds none, builds its response and inserts, so requests
sharing one Idempotency-Key all finish that read before any of them writes.
Because `idempotency_records.key` is a primary key, the losers collide at
commit.

The two obligations under test, both from the idempotency contract:

  · identical bytes   every response is 2xx and they all name ONE checkout,
                      because a retry of the same request is the same request.
  · different bytes   exactly one 2xx and every other response is 409
                      idempotency_conflict, because reusing a key with new
                      parameters is a client error, not a server fault.

Concurrency is driven through httpx's ASGI transport with asyncio.gather
rather than TestClient, which serialises requests and so cannot produce the
interleaving at all. That is why the existing integration tests pass while
this one does not.
"""

import asyncio
from collections.abc import AsyncGenerator
import copy
from pathlib import Path
import shutil
import tempfile
from unittest import mock
import uuid

from absl import flags
from absl.testing import absltest
import db
import dependencies
import httpx
from server.server import app
from sqlalchemy import delete
from sqlalchemy import func
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import NullPool

RACERS = 8

# A create-checkout body in the shape integration_test builds from the SDK
# models. `id` is ucp_request: omit, so the server assigns the real one.
CHECKOUT_BODY = {
  "id": "race_checkout",
  "currency": "USD",
  "line_items": [{"item": {"id": "rose"}, "quantity": 1}],
  "payment": {"instruments": []},
  "fulfillment": {
    "methods": [
      {
        "id": "method_1",
        "type": "shipping",
        "line_item_ids": ["rose"],
        "selected_destination_id": "dest_1",
        "destinations": [
          {
            "id": "dest_1",
            "type": "shipping_address",
            "address_country": "US",
          }
        ],
        "groups": [
          {
            "id": "group_1",
            "line_item_ids": ["rose"],
            "selected_option_id": "std-ship",
          }
        ],
      }
    ]
  },
}

COMPLETE_BODY = {
  "payment": {
    "instruments": [
      {
        "id": "instr_1",
        "handler_id": "mock_payment_handler",
        "type": "card",
        "credential": {"type": "token", "token": "success_token"},
      }
    ]
  }
}


class IdempotencyRaceTest(absltest.TestCase):
  """Eight concurrent writes under one Idempotency-Key."""

  def setUp(self) -> None:
    """Only the temporary directory and the dependency overrides.

    The engines are built INSIDE the event loop that runs the race, not
    here. aiosqlite keeps a worker thread bound to the loop that opened
    each connection, so an engine created under one `asyncio.run` and used
    under the next hands back a pooled connection whose loop is gone; that
    surfaces as "attempt to write a readonly database" on the idempotency
    insert and looks exactly like the defect under test. NullPool below
    removes the reuse entirely.
    """
    flags.FLAGS(["test"])
    super().setUp()
    self.test_dir = Path(tempfile.mkdtemp())

    async def override_get_products_db() -> AsyncGenerator[AsyncSession, None]:
      async with self.products_session_factory() as session:
        yield session

    async def override_get_transactions_db() -> AsyncGenerator[
      AsyncSession, None
    ]:
      async with self.transactions_session_factory() as session:
        yield session

    app.dependency_overrides[dependencies.get_products_db] = (
      override_get_products_db
    )
    app.dependency_overrides[dependencies.get_transactions_db] = (
      override_get_transactions_db
    )

  def tearDown(self) -> None:
    """Drop the overrides and the temporary databases."""
    app.dependency_overrides.clear()
    shutil.rmtree(self.test_dir, ignore_errors=True)
    super().tearDown()

  async def _prepare(self) -> None:
    """Engines, schemas, and one product with stock well above RACERS."""
    self.products_engine = create_async_engine(
      f"sqlite+aiosqlite:///{self.test_dir / 'products.db'}",
      echo=False,
      poolclass=NullPool,
    )
    self.products_session_factory = sessionmaker(
      self.products_engine, expire_on_commit=False, class_=AsyncSession
    )
    self.transactions_engine = create_async_engine(
      f"sqlite+aiosqlite:///{self.test_dir / 'transactions.db'}",
      echo=False,
      poolclass=NullPool,
    )
    self.transactions_session_factory = sessionmaker(
      self.transactions_engine, expire_on_commit=False, class_=AsyncSession
    )
    async with self.products_engine.begin() as conn:
      await conn.run_sync(db.ProductBase.metadata.create_all)
    async with self.transactions_engine.begin() as conn:
      await conn.run_sync(db.TransactionBase.metadata.create_all)
    async with self.products_session_factory() as session:
      await session.execute(delete(db.Product))
      session.add(
        db.Product(
          id="rose",
          title="Red Rose",
          price=1000,
          image_url="http://rose.com",
        )
      )
      await session.commit()
    async with self.transactions_session_factory() as session:
      await session.execute(delete(db.Inventory))
      session.add(db.Inventory(product_id="rose", quantity=100))
      await session.commit()

  async def _dispose(self) -> None:
    await self.products_engine.dispose()
    await self.transactions_engine.dispose()

  @staticmethod
  def _headers(key: str) -> dict[str, str]:
    return {
      "UCP-Agent": 'profile="https://agent.example/profile"',
      "request-signature": "test",
      "idempotency-key": key,
      "request-id": str(uuid.uuid4()),
    }

  async def _race(self, bodies: list[dict]) -> list[httpx.Response]:
    """One POST per body, all at once, under a single Idempotency-Key."""
    key = f"race-{uuid.uuid4()}"
    # raise_app_exceptions=False so an unhandled server exception becomes
    # the 500 a real client sees instead of being re-raised into the test.
    # These two tests are about the STATUS a racing caller is given, and a
    # propagated traceback would hide it behind an error of our own.
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    async with httpx.AsyncClient(
      transport=transport, base_url="http://samples.test"
    ) as client:
      return await asyncio.gather(
        *(
          client.post(
            "/checkout-sessions", headers=self._headers(key), json=body
          )
          for body in bodies
        )
      )

  def _run_race(self, bodies: list[dict]) -> list[httpx.Response]:
    """Prepare, race and dispose inside ONE loop (see setUp for why)."""

    async def scenario() -> list[httpx.Response]:
      await self._prepare()
      try:
        return await self._race(bodies)
      finally:
        await self._dispose()

    return asyncio.run(scenario())

  @staticmethod
  def _summary(responses: list[httpx.Response]) -> str:
    counts: dict[int, int] = {}
    for r in responses:
      counts[r.status_code] = counts.get(r.status_code, 0) + 1
    return ", ".join(f"{n}x{code}" for code, n in sorted(counts.items()))

  def test_identical_bodies_all_succeed_and_name_one_checkout(self) -> None:
    """A retry of the same request is the same request, even at once."""
    bodies = [copy.deepcopy(CHECKOUT_BODY) for _ in range(RACERS)]
    responses = self._run_race(bodies)

    server_errors = [r for r in responses if r.status_code >= 500]
    self.assertEqual(
      server_errors,
      [],
      "losing a primary-key race is not a server fault; got "
      f"{self._summary(responses)}",
    )
    for r in responses:
      self.assertLess(
        r.status_code,
        300,
        f"every identical retry must be 2xx; got {r.status_code}",
      )
    ids = {r.json().get("id") for r in responses}
    self.assertLen(
      ids, 1, f"identical retries must name ONE checkout; got {ids}"
    )

  def test_different_bodies_conflict_rather_than_crash(self) -> None:
    """Reusing a key with new parameters is a 409, never a 500."""
    bodies = []
    for i in range(RACERS):
      body = copy.deepcopy(CHECKOUT_BODY)
      body["line_items"][0]["quantity"] = i + 1  # each request differs
      bodies.append(body)
    responses = self._run_race(bodies)

    server_errors = [r for r in responses if r.status_code >= 500]
    self.assertEqual(
      server_errors,
      [],
      "an idempotency conflict is a 409, not a server fault; got "
      f"{self._summary(responses)}",
    )
    accepted = [r for r in responses if r.status_code < 300]
    conflicts = [r for r in responses if r.status_code == 409]
    self.assertLen(
      accepted, 1, f"exactly one racer may win; got {self._summary(responses)}"
    )
    self.assertLen(
      conflicts,
      RACERS - 1,
      "every loser must see 409 idempotency_conflict; got "
      f"{self._summary(responses)}",
    )

  def _run_final_race(
    self, action: str, bodies: list[dict]
  ) -> tuple[list[httpx.Response], int, int]:
    """Race one key on complete or cancel of a single ready checkout.

    Returns the responses, the number of orders placed and the stock left.
    """

    async def scenario() -> tuple[list[httpx.Response], int, int]:
      await self._prepare()
      try:
        transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
        async with httpx.AsyncClient(
          transport=transport, base_url="http://samples.test"
        ) as client:
          created = await client.post(
            "/checkout-sessions",
            headers=self._headers(str(uuid.uuid4())),
            json=CHECKOUT_BODY,
          )
          self.assertEqual(created.status_code, 201, created.text)
          self.assertEqual(created.json()["status"], "ready_for_complete")
          url = f"/checkout-sessions/{created.json()['id']}/{action}"
          key = f"race-{uuid.uuid4()}"
          responses = await asyncio.gather(
            *(
              client.post(url, headers=self._headers(key), json=body)
              for body in bodies
            )
          )
        async with self.transactions_session_factory() as session:
          orders = await session.scalar(
            select(func.count()).select_from(db.Order)
          )
          stock = await db.get_inventory(session, "rose")
        return responses, orders, stock
      finally:
        await self._dispose()

    return asyncio.run(scenario())

  def test_identical_completes_all_return_the_one_order(self) -> None:
    """A complete retried while the first is running gets the same order."""
    responses, orders, stock = self._run_final_race(
      "complete", [copy.deepcopy(COMPLETE_BODY) for _ in range(RACERS)]
    )

    self.assertEqual(
      [r.status_code for r in responses],
      [200] * RACERS,
      f"every identical retry must be 200; got {self._summary(responses)}",
    )
    self.assertLen({r.json()["order"]["id"] for r in responses}, 1)
    self.assertEqual(orders, 1)
    self.assertEqual(stock, 99)

  def test_different_completes_conflict_on_the_key(self) -> None:
    """A racing complete with another payload is an idempotency conflict."""
    bodies = []
    for i in range(RACERS):
      body = copy.deepcopy(COMPLETE_BODY)
      body["payment"]["instruments"][0]["id"] = f"instr_{i}"
      bodies.append(body)
    responses, orders, _ = self._run_final_race("complete", bodies)

    conflicts = [r for r in responses if r.status_code == 409]
    self.assertLen(conflicts, RACERS - 1, self._summary(responses))
    for r in conflicts:
      self.assertEqual(r.json()["messages"][0]["code"], "IDEMPOTENCY_CONFLICT")
    self.assertEqual(orders, 1)

  def test_identical_cancels_all_return_canceled(self) -> None:
    """A cancel retried while the first is running is answered the same."""
    responses, orders, stock = self._run_final_race("cancel", [{}] * RACERS)

    self.assertEqual(
      [r.status_code for r in responses],
      [200] * RACERS,
      f"every identical retry must be 200; got {self._summary(responses)}",
    )
    self.assertEqual({r.json()["status"] for r in responses}, {"canceled"})
    self.assertEqual(orders, 0)
    self.assertEqual(stock, 100)

  def test_cart_cancel_retry_after_the_cart_is_gone(self) -> None:
    """A retry that misses the record, then the cart, gets the cached cart."""
    get_cart_session = db.get_cart_session

    async def scenario() -> tuple[httpx.Response, httpx.Response]:
      await self._prepare()
      try:
        transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
        async with httpx.AsyncClient(
          transport=transport, base_url="http://samples.test"
        ) as client:
          created = await client.post(
            "/carts",
            headers=self._headers(str(uuid.uuid4())),
            json={"line_items": [{"item": {"id": "rose"}, "quantity": 1}]},
          )
          self.assertEqual(created.status_code, 201, created.text)
          url = f"/carts/{created.json()['id']}/cancel"
          key = f"race-{uuid.uuid4()}"
          first = []

          async def finish_first_request(*args):
            # The retry has found no record. Let the first request run to its
            # end here, before the retry looks for the cart.
            if not first:
              first.append(None)
              first[0] = await client.post(url, headers=self._headers(key))
            return await get_cart_session(*args)

          with mock.patch.object(db, "get_cart_session", finish_first_request):
            retry = await client.post(url, headers=self._headers(key))
        return first[0], retry
      finally:
        await self._dispose()

    first, retry = asyncio.run(scenario())

    self.assertEqual(first.status_code, 200, first.text)
    self.assertEqual(retry.status_code, 200, retry.text)
    self.assertEqual(retry.json(), first.json())


if __name__ == "__main__":
  absltest.main()
