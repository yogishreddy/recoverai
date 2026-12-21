import json
import os
import unittest
from unittest.mock import MagicMock, patch

import httpx

import agent


def _resp(status_code, body=None):
    r = MagicMock()
    r.status_code = status_code
    if status_code >= 400:
        req = httpx.Request("POST", "https://example.test/chat/completions")
        res = httpx.Response(status_code, request=req)
        r.raise_for_status.side_effect = httpx.HTTPStatusError(
            f"HTTP {status_code}", request=req, response=res
        )
    else:
        r.raise_for_status.return_value = None
        r.json.return_value = {"choices": [{"message": {"content": json.dumps(body)}}]}
    return r


class PolicyTests(unittest.TestCase):
    def test_payment_timed_out_overrides_retry_link_to_wait(self):
        with patch.dict(os.environ, LLM_PROVIDER="gemini", LLM_MODEL="fake", LLM_API_KEY="fake"), \
             patch("agent.httpx.post", return_value=_resp(200, {
                 "action": "retry_link",
                 "reason": "Customer can try again.",
                 "message": "Please retry your payment now.",
             })) as post:
            out = agent.decide({"cause": "payment_timed_out"})
        self.assertEqual(out["decision"].action, "wait")
        self.assertEqual(out["source"], "LLM (policy override: wait)")
        post.assert_called_once()

    def test_retries_once_on_503_then_succeeds(self):
        with patch.dict(os.environ, LLM_PROVIDER="gemini", LLM_MODEL="fake", LLM_API_KEY="fake"), \
             patch("agent.time.sleep") as sleep, \
             patch("agent.httpx.post", side_effect=[
                 _resp(503),
                 _resp(200, {
                     "action": "retry_link",
                     "reason": "Checkout did not finish.",
                     "message": "Payment complete nahi hua. Dobara try kar sakte hain.",
                 }),
             ]) as post:
            out = agent.decide({"cause": "checkout_failed"})
        self.assertEqual(out["source"], "LLM")
        self.assertEqual(out["decision"].action, "retry_link")
        self.assertEqual(post.call_count, 2)
        sleep.assert_called_once_with(0.5)

    def test_falls_back_after_two_503s(self):
        with patch.dict(os.environ, LLM_PROVIDER="gemini", LLM_MODEL="fake", LLM_API_KEY="fake"), \
             patch("agent.time.sleep") as sleep, \
             patch("agent.httpx.post", side_effect=[_resp(503), _resp(503)]) as post:
            out = agent.decide({"cause": "payment_timed_out"})
        self.assertEqual(out["source"], "Rule fallback (LLM unavailable or invalid)")
        self.assertEqual(out["decision"].action, "wait")
        self.assertEqual(post.call_count, 2)
        sleep.assert_called_once_with(0.5)

    def test_uncertain_debits_never_retain_retry_instructions(self):
        for cause in ("bank_technical_error", "payment_timed_out"):
            for action in ("wait", "retry_link", "another_method"):
                response = _resp(200, {
                    "action": action,
                    "reason": "The payment definitely failed.",
                    "message": "Please pay again immediately.",
                })
                with self.subTest(cause=cause, action=action), patch.dict(
                    os.environ, LLM_PROVIDER="gemini", LLM_MODEL="fake", LLM_API_KEY="fake"
                ), patch("agent.httpx.post", return_value=response) as post:
                    result = agent.decide({"cause": cause})
                    post.assert_called_once()
                    decision = result["decision"]
                    self.assertEqual(decision.action, "wait")
                    self.assertIn("check your bank app", decision.message)
                    self.assertIn("may still change", decision.reason)
                    self.assertEqual(result["source"], "LLM (policy override: wait)")
