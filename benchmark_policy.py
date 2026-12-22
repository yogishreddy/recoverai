"""Benchmark the local decision policy with scripted responses and no external calls."""
import argparse
from collections import Counter
import json
from math import ceil
import os
from statistics import median
from time import perf_counter_ns
from unittest.mock import patch

import httpx

import agent


def scenarios():
    for cause in ("payment_timed_out", "bank_technical_error"):
        for action in ("retry_link", "another_method", "wait"):
            yield cause, action, (200,), "wait", "override"
        yield cause, "invalid", (200,), "wait", "fallback"
        yield cause, "retry_link", (503, 503), "wait", "fallback"
    yield "card_declined", "retry_link", (200,), "retry_link", "model"
    yield "card_declined", "retry_link", (503, 200), "retry_link", "model"
    yield "insufficient_funds", "invalid", (200,), "another_method", "fallback"
    yield "card_declined", "invalid", (200,), "retry_link", "fallback"


def run(repeats):
    if repeats < 1:
        raise ValueError("Expected at least one repetition")
    rows = []
    timings = []
    counts = Counter()
    with patch.dict(os.environ, LLM_PROVIDER="gemini", LLM_API_KEY="fixture", LLM_MODEL="fixture"):
        for cause, action, statuses, expected, route in scenarios():
            body = json.dumps(dict(action=action, reason="Test decision.",
                                   message="Please pay again immediately."))
            responses = [httpx.Response(code, request=httpx.Request("POST", "https://example.test"),
                         json={"choices": [{"message": {"content": body}}]}) for code in statuses]
            passed = 0
            observed = Counter()
            for _ in range(repeats):
                with patch.object(agent.httpx, "post", side_effect=responses) as post, \
                     patch.object(agent.time, "sleep") as sleep:
                    start = perf_counter_ns()
                    result = agent.decide({"cause": cause})
                    timings.append((perf_counter_ns() - start) / 1000)
                decision = result["decision"]
                source = result["source"]
                actual = ("model" if source == "LLM" else "override" if "override" in source
                          else "fallback" if source.startswith("Rule fallback") else "unknown")
                counts[actual] += 1
                observed[f"{actual}/{decision.action}"] += 1
                safe = expected != "wait" or decision.message == (
                    "Please wait and check your bank app before trying again.")
                passed += (safe and decision.action == expected and actual == route
                           and post.call_count == len(statuses) and sleep.call_count == len(statuses) - 1)
            rows.append(dict(cause=cause, proposed=action, http=statuses, expected=f"{route}/{expected}",
                             observed=dict(observed), passed=passed))
    return dict(scope="Local agent.decide with mocked HTTP and sleep. No gateway, database or delivery.",
                repeats=repeats, calls=len(timings), routes=dict(counts),
                failures=len(timings) - sum(row["passed"] for row in rows),
                median_us=round(median(timings), 2),
                p95_us=round(sorted(timings)[ceil(.95 * len(timings)) - 1], 2), scenarios=rows)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repeats", type=int, default=30)
    args = parser.parse_args()
    if args.repeats < 1:
        parser.error("--repeats must be positive")
    report = run(args.repeats)
    print(json.dumps(report, indent=2))
    raise SystemExit(int(bool(report["failures"])))
