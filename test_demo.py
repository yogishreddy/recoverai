import hashlib
import hmac
import json
import os
import secrets
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch

import httpx
import psycopg
from fastapi.testclient import TestClient

import agent
import app


class Demo(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        url = os.environ["TEST_DATABASE_URL"]
        schema = "test_" + secrets.token_hex(8)
        def sql(query):
            with psycopg.connect(url) as conn:
                conn.execute(query)
        sql("CREATE SCHEMA " + schema)
        cls.addClassCleanup(sql, "DROP SCHEMA " + schema + " CASCADE")
        conninfo = psycopg.conninfo.make_conninfo(url, options="-csearch_path=" + schema)
        env = patch.dict(os.environ, DATABASE_URL=conninfo, LLM_API_KEY="",
                         RAZORPAY_WEBHOOK_SECRET="test-hook")
        env.start()
        cls.addClassCleanup(env.stop)
        app.initialize()

    def setUp(self):
        with app.db() as c:
            c.execute("TRUNCATE events, cases")
        app.buckets.clear()
        self.client = TestClient(app.app)
        self.enterContext(patch.object(app, "SIM_ONLY", False))
        self.enterContext(patch.object(app, "KEY", "rzp_test_fake"))
        self.gateway = self.enterContext(patch.object(app, "gateway", return_value={"id":"order_demo"}))
        self.client.get("/api/cases")
        self.oid = self.client.post("/api/start").json()["id"]
        self.gateway.reset_mock()
        self.gateway.return_value = {"id":"plink_one","short_url":"https://rzp.io/test"}
        self.fail = dict(order_id=self.oid, id="pay_first")
        self.paid = dict(id=self.oid, status="paid", amount_paid=app.AMOUNT, currency="INR")

    def case(self):
        return self.client.get("/api/cases").json()["cases"][0]

    def post(self, kind, obj, eid, corrupt=False):
        raw = json.dumps({"event":kind, "payload":{kind.split(".")[0]:{"entity":obj}}}).encode()
        sig = hmac.new(b"test-hook", raw, hashlib.sha256).hexdigest()
        return self.client.post("/webhooks/razorpay", content=raw + (b" " if corrupt else b""),
            headers={"X-Razorpay-Signature":sig,"X-Razorpay-Event-Id":eid})

    def test_signature(self):
        self.assertEqual(self.post("order.paid", self.paid, "a", True).status_code, 401)
        self.assertEqual(self.post("order.paid", self.paid, "").status_code, 400)
        self.assertFalse(self.case()["paid"])
        self.assertEqual(self.post("order.paid", self.paid, "a").status_code, 200)
        self.assertTrue(self.case()["paid"])

    def test_duplicate_concurrency(self):
        with ThreadPoolExecutor(6) as pool:
            results = list(pool.map(lambda _: app.ingest("x","payment.failed",self.fail),range(12)))
            self.assertEqual(results.count("accepted"),1)
            self.assertEqual(app.ingest("y","payment.failed",self.fail),"duplicate")
            self.assertEqual(sum(pool.map(lambda _: app.process_one(),range(5))),1)
        self.assertEqual(len(self.case()["messages"]),1)
        self.gateway.assert_called_once()

    def test_parallel_replays_with_distinct_event_ids(self):
        # A gateway may resend a payment failure under a new event ID.
        start = threading.Barrier(8, timeout=10)

        def replay(i):
            start.wait()
            return app.ingest(f"evt_{i % 4}", "payment.failed", self.fail)

        with ThreadPoolExecutor(8) as pool:
            outcomes = list(pool.map(replay, range(8)))
            self.assertEqual(outcomes.count("accepted"), 1)
            self.assertEqual(outcomes.count("duplicate"), 7)
            self.assertEqual(sum(pool.map(lambda _: app.process_one(), range(8))), 1)
        case = self.case()
        self.assertEqual(case["attempts"], 1)
        self.assertEqual(len(case["messages"]), 1)
        self.gateway.assert_called_once()

    def test_wait_decision_cannot_deliver_retry_text(self):
        for cause in ("bank_technical_error", "payment_timed_out"):
            failure = dict(self.fail, id="pay_" + cause, error_reason=cause)
            self.assertEqual(self.post("payment.failed", failure, cause).status_code, 200)

        response = httpx.Response(200, request=httpx.Request("POST", "https://example.test"),
            json={"choices": [{"message": {"content": json.dumps({
                "action": "wait", "reason": "Payment failed.",
                "message": "Please pay again immediately.",
            })}}]})
        with patch.dict(os.environ, LLM_PROVIDER="gemini", LLM_MODEL="fake", LLM_API_KEY="fake"), \
             patch("agent.httpx.post", return_value=response) as post:
            self.assertTrue(app.process_one())
            self.assertTrue(app.process_one())
            self.assertFalse(app.process_one())
            self.assertEqual(post.call_count, 2)

        case = self.case()
        self.assertEqual(len(case["messages"]), 2)
        for message in case["messages"]:
            self.assertFalse(message["attach"])
            self.assertIn("check your bank app", message["text"])
            self.assertNotIn("pay again", message["text"])
        self.gateway.assert_not_called()

    def test_limits_and_cancel(self):
        with ThreadPoolExecutor(5) as pool:
            list(pool.map(lambda i: app.ingest(str(i),"payment.failed",dict(self.fail,id=str(i))),range(6)))
            list(pool.map(lambda _: app.process_one(),range(4)))
        case = self.case()
        self.assertEqual((case["attempts"],len(case["messages"])),(2,2))
        self.gateway.assert_called_once()
        self.post("order.paid", self.paid, "paid")
        self.post("order.paid", self.paid, "paid2")
        self.gateway.side_effect = [{"status":"created"},{"status":"cancelled"}]
        self.assertTrue(app.process_one())
        self.assertFalse(app.process_one())
        self.gateway.assert_called_with("payment_links/plink_one/cancel",{})
        self.assertIsNone(self.case()["url"])

    def test_late_during_model(self):
        entered, release = threading.Event(), threading.Event()
        decide = agent.decide
        def slow(state):
            entered.set()
            self.assertTrue(release.wait(6))
            return decide(state)
        self.post("payment.failed",self.fail,"f")
        with patch.object(agent,"decide",slow), ThreadPoolExecutor(1) as pool:
            future = pool.submit(app.process_one)
            self.assertTrue(entered.wait(5))
            self.post("order.paid",self.paid,"p")
            release.set()
            future.result()
        self.assertTrue(self.case()["paid"])
        self.assertFalse(self.case()["messages"])
        self.gateway.assert_not_called()

    def test_link_paid_then_failure(self):
        self.post("payment.failed",self.fail,"f")
        app.process_one()
        obj = dict(self.paid, id="plink_one", reference_id=self.oid)
        self.post("payment_link.paid",obj,"p")
        self.post("payment.failed",dict(self.fail,id="pay_late"),"late")
        self.assertFalse(app.process_one())
        self.assertTrue(self.case()["paid"])
        self.assertEqual(self.case()["attempts"],1)

    def test_scope_and_simulations(self):
        self.assertEqual(self.client.post("/api/sim/pay?oid="+self.oid).status_code,404)
        oid = self.client.post("/api/sim/late").json()["id"]
        other = TestClient(app.app)
        self.assertEqual(other.get("/api/cases").json()["cases"],[])
        self.assertEqual(other.post("/api/sim/pay?oid="+oid).status_code,404)
        app.process_one()
        self.client.post("/api/sim/duplicate?oid="+oid)
        self.assertTrue(self.case()["paid"])
        self.assertIn("Duplicate",self.case()["timeline"][-1][1])
        self.assertIn("fallback",str(self.case()["timeline"]))

    def test_live_key_and_rate_limit(self):
        with patch.object(app,"KEY","rzp_live_wrong"), self.assertRaises(RuntimeError):
            app.validate()
        for _ in range(12):
            response = self.client.post("/api/sim/unknown")
        self.assertEqual(response.status_code,429)

    def test_failed_cancel_does_not_block_queue(self):
        self.post("payment.failed",self.fail,"f")
        app.process_one()
        self.post("order.paid",self.paid,"paid")
        self.gateway.side_effect = httpx.TimeoutException("timeout")
        app.process_one()
        self.assertTrue(self.case()["paid"])
        self.assertIn("queued for retry",str(self.case()["timeline"]))
        self.client.post("/api/sim/fail")
        self.assertTrue(app.process_one())
        self.assertEqual(len(self.case()["messages"]),1)
        with app.db() as c:
            c.execute("UPDATE events SET due=now() WHERE task='cancel'")
        self.gateway.side_effect = [{"status":"cancelled"}]
        app.process_one()
        self.assertFalse(app.process_one())

    def test_model(self):
        with patch.dict(os.environ,LLM_PROVIDER="openai",LLM_MODEL="fake",LLM_API_KEY="fake"),                 patch("agent.httpx.post") as post:
            post.return_value.json.return_value={"choices":[{"message":{"content":json.dumps(
                dict(action="wait",reason="Pending status",message="Please wait."))}}]}
            self.post("payment.failed", self.fail, "f")
            app.process_one()
            self.assertEqual(self.case()["messages"],[dict(text="Please wait.",attach=False)])
            self.gateway.assert_not_called()
            post.side_effect=httpx.TimeoutException("timeout")
            self.assertIn("fallback",agent.decide({"cause":"unknown"})["source"])

    def test_simulated_reasons_and_link_payment(self):
        self.assertEqual(self.client.post("/api/sim/fail?reason=bogus").status_code, 400)
        oid = self.client.post("/api/sim/fail?reason=payment_timed_out").json()["id"]
        app.process_one()
        case = self.case()
        self.assertIn("payment_timed_out", str(case["timeline"]))
        self.assertEqual([m["attach"] for m in case["messages"]], [False])
        self.assertIsNone(case["link"])
        oid = self.client.post("/api/sim/fail?reason=card_declined").json()["id"]
        app.process_one()
        self.assertTrue(self.case()["link"])
        self.client.post("/api/sim/pay?oid=" + oid)
        case = self.case()
        self.assertTrue(case["paid"])
        self.assertIn("payment_link.paid", str(case["timeline"]))
        self.assertNotIn("Cancellation", str(case["timeline"]))
        self.assertFalse(app.process_one())
