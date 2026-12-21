import json
import os
import re
from typing import Literal, TypedDict

import httpx
from langgraph.graph import StateGraph, START, END
from pydantic import BaseModel, Field

PROVIDERS = {
    "openai": "https://api.openai.com/v1",
    "groq": "https://api.groq.com/openai/v1",
    "gemini": "https://generativelanguage.googleapis.com/v1beta/openai",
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
            "another_method or wait), a short reason, and message (brief English or "
            "Hinglish customer text). For uncertain debits wait without requesting "
            "payment. No URLs, numbers, credentials, or contact details. A separate "
            "link is attached automatically unless waiting."
        )
        response = httpx.post(base + "/chat/completions", timeout=6,
            headers={"Authorization": f"Bearer {key}"},
            json={"model": os.environ["LLM_MODEL"], "response_format": {"type": "json_object"},
                  "messages": [{"role": "user", "content": prompt}]})
        response.raise_for_status()
        data = json.loads(response.json()["choices"][0]["message"]["content"])
        choice = Decision.model_validate(data)
        if re.search(r"\d|@|https?|www|\w\.\w|\b(otp|pin|cvv|password)\b", choice.message, re.I):
            raise ValueError
        return {"source": "LLM", "decision": choice}
    except (KeyError, ValueError, TypeError, IndexError, httpx.HTTPError):
        if cause in ("payment_timed_out", "bank_technical_error"):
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
