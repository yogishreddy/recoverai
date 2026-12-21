import json
import os
import re
import time
from typing import Literal, TypedDict

import httpx
from langgraph.graph import StateGraph, START, END
from pydantic import BaseModel, Field

PROVIDERS = {
    "openai": "https://api.openai.com/v1",
    "groq": "https://api.groq.com/openai/v1",
    "gemini": "https://generativelanguage.googleapis.com/v1beta/openai",
}
UNCERTAIN_DEBIT_CAUSES = ("payment_timed_out", "bank_technical_error")
DECISION_SCHEMA = {
    "type": "json_schema",
    "json_schema": {
        "name": "decision",
        "strict": True,
        "schema": {
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "enum": ["retry_link", "another_method", "wait"],
                },
                "reason": {"type": "string"},
                "message": {"type": "string"},
            },
            "required": ["action", "reason", "message"],
            "additionalProperties": False,
        },
    },
}


class Decision(BaseModel):
    action: Literal["retry_link", "another_method", "wait"]
    reason: str = Field(min_length=3, max_length=160)
    message: str = Field(min_length=3, max_length=200)


class State(TypedDict, total=False):
    cause: str
    decision: Decision
    source: str


def decide(state):
    cause = state["cause"]
    try:
        base = PROVIDERS[os.environ["LLM_PROVIDER"].lower()]
        key = os.environ["LLM_API_KEY"]
        if not key:
            raise ValueError
        prompt = (
            f"Test checkout failed: {cause}. Return JSON with action (retry_link, "
            "another_method or wait), reason (one plain sentence telling a payments ops "
            "reviewer why this action fits this failure; do not just repeat the failure "
            "code; under 120 characters), and message (brief, friendly English or "
            "Hinglish customer text). For payment_timed_out or bank_technical_error "
            "(uncertain debits), ALWAYS choose wait and never retry_link or "
            "another_method to avoid double debits. No URLs, numbers, credentials, "
            "or contact details. A separate link is attached automatically unless waiting."
        )
        payload = {"model": os.environ["LLM_MODEL"], "response_format": DECISION_SCHEMA,
                   "messages": [
                       {"role": "system", "content": "For payment_timed_out and bank_technical_error, always return action='wait' without requesting payment."},
                       {"role": "user", "content": prompt},
                   ]}
        headers = {"Authorization": f"Bearer {key}"}
        for attempt in range(2):
            response = httpx.post(base + "/chat/completions", timeout=4.5, headers=headers, json=payload)
            if response.status_code == 503 and attempt == 0:
                time.sleep(0.5)
                continue
            break
        response.raise_for_status()
        data = json.loads(response.json()["choices"][0]["message"]["content"])
        choice = Decision.model_validate(data)
        if re.search(r"\d|@|https?|www|\w\.\w|\b(otp|pin|cvv|password)\b", choice.message, re.I):
            raise ValueError
        source = "LLM"
        if cause in UNCERTAIN_DEBIT_CAUSES and choice.action != "wait":
            choice = Decision(
                action="wait",
                reason="Bank status may still change (policy override).",
                message="Please wait and check your bank app before trying again.",
            )
            source = "LLM (policy override: wait)"
        return {"source": source, "decision": choice}
    except (KeyError, ValueError, TypeError, IndexError, httpx.HTTPError):
        if cause in UNCERTAIN_DEBIT_CAUSES:
            choice = Decision(action="wait", reason="Bank status may still change.",
                              message="Please wait and check your bank app before trying again.")
        elif cause == "insufficient_funds":
            choice = Decision(action="another_method", reason="Another method may succeed.",
                              message="Payment failed. You can try another method at checkout.")
        else:
            choice = Decision(action="retry_link", reason="Checkout did not complete.",
                              message="Payment complete nahi hua. Link se dobara try kar sakte hain.")
        return {"source": "Rule fallback (LLM unavailable or invalid)", "decision": choice}


def build_agent(deliver):
    graph = StateGraph(State)
    graph.add_node("decide", decide)
    graph.add_node("enforce_and_deliver", deliver)
    graph.add_edge(START, "decide")
    graph.add_edge("decide", "enforce_and_deliver")
    graph.add_edge("enforce_and_deliver", END)
    return graph.compile()
