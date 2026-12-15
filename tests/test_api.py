"""Local API tests. These sessions intentionally have no user/authentication layer."""

import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient

from analyst.api import create_app
from analyst.models import Usage
from tests.support import RuntimeFixture


class ApiTests(RuntimeFixture, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.enterContext(patch("analyst.api.logging.basicConfig"))
        self.client = self.enterContext(TestClient(create_app(self.runtime)))

    def test_health_and_session_lifecycle(self):
        self.assertEqual(self.client.get("/healthz").json(), {"status": "ok"})
        created = self.client.post("/sessions", json={"title": "Revenue analysis"})
        self.assertEqual(created.status_code, 201)
        session_id = created.json()["id"]
        self.assertEqual(self.client.get(f"/sessions/{session_id}").status_code, 200)
        self.assertEqual(len(self.client.get("/sessions").json()), 2)
        result = self.client.post(f"/sessions/{session_id}/messages", json={"question": "Count orders"})
        self.assertEqual(result.status_code, 200)
        run = result.json()
        self.assertEqual(run["answer"]["value"], "3")
        self.assertEqual(run["queries"][0]["rows"], [[3]])
        self.assertEqual(result.headers["location"], f"/runs/{run['id']}")
        self.assertEqual(self.client.get(f"/runs/{run['id']}").json()["status"], "succeeded")
        self.assertTrue(self.client.get(f"/runs/{run['id']}/events").json())
        summaries = self.client.get(f"/sessions/{session_id}/runs").json()
        self.assertEqual(len(summaries), 1)
        self.assertNotIn("queries", summaries[0])

    def test_requests_cannot_supply_identity_paths_or_history(self):
        for extra in ({"user_id": "someone"}, {"db_path": "other.db"}, {"history": []}):
            self.assertEqual(self.client.post("/sessions", json=extra).status_code, 422)
        self.assertEqual(self.client.post(f"/sessions/{self.session.id}/messages",
                                         json={"question": " "}).status_code, 422)
        self.assertEqual(self.client.get("/sessions?limit=10000").status_code, 422)
        self.assertEqual(self.client.post("/sessions", json={"title": " "}).status_code, 422)

    def test_unknown_resources_and_overlapping_runs(self):
        self.assertEqual(self.client.get("/sessions/missing").status_code, 404)
        self.assertEqual(self.client.get("/runs/missing").status_code, 404)
        run_id = self.runtime.store.begin_run(self.session.id, "busy", {}, 5, 4)
        try:
            result = self.client.post(f"/sessions/{self.session.id}/messages",
                                      json={"question": "Count orders"})
            self.assertEqual(result.status_code, 409)
            self.assertEqual(self.client.post(f"/runs/{run_id}/cancel").status_code, 202)
            self.assertTrue(self.runtime.store.cancellation_requested(run_id))
        finally:
            self.runtime.store.finish_run(run_id, "cancelled", Usage(), 1)
        self.assertEqual(self.client.post(f"/runs/{run_id}/cancel").status_code, 409)

    def test_budget_exhaustion_returns_trace_and_status(self):
        self.runtime.limits = self.runtime.limits.model_copy(update={"model_requests": 1})
        result = self.client.post(f"/sessions/{self.session.id}/messages",
                                  json={"question": "Count orders"})
        self.assertEqual(result.status_code, 429)
        self.assertEqual(result.json()["status"], "budget_exceeded")
        self.assertIsNotNone(result.json()["id"])
