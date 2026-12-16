"""Run with python demo/token_accounting.py. Only the standard library is needed.

Each case describes one logical generation at one instrumentation layer.
The inputs below are synthetic span attributes, not invoices or metric samples.
"""

from __future__ import annotations

from dataclasses import dataclass

OP = "gen_ai.operation.name"
CACHED = "gen_ai.response.cached"
INPUT = "gen_ai.usage.input_tokens"
OUTPUT = "gen_ai.usage.output_tokens"
READ = "gen_ai.usage.cache_read.input_tokens"
RESPONSE = "gen_ai.response.id"


@dataclass(frozen=True)
class Comparison:
    visible: int
    inference: int | None
    reason: str


def compare(spans):
    """Compare two ways of reading a single, already grouped example."""
    visible = sum(span.get(key, 0) for span in spans for key in (INPUT, OUTPUT))
    owners = [span for span in spans if span[OP] == "chat"]
    if len(owners) != 1:
        return Comparison(visible, None, "missing or ambiguous inference")
    owner = owners[0]
    if owner.get(CACHED) is True:
        reason = "unexpected usage on full cache hit" if any(
            key.startswith("gen_ai.usage.") for key in owner
        ) else "full response cache hit"
        return Comparison(visible, 0, reason)
    if INPUT not in owner or OUTPUT not in owner:
        return Comparison(visible, None, "incomplete usage")
    # Prompt cache reads are already part of the input count.
    return Comparison(visible, owner[INPUT] + owner[OUTPUT], "one inference")


def cases():
    usage = {INPUT: 23, OUTPUT: 6}
    chat = {OP: "chat", RESPONSE: "r1", **usage}
    fetch = {OP: "fetch_response", RESPONSE: "r1"}
    completed = {**fetch, **usage}
    hit = {OP: "chat", CACHED: True}
    return (
        ("Generate once", [chat]),
        ("Read twice", [chat, completed, completed]),
        ("Poll before completion", [chat, fetch, completed]),
        ("Read without original", [completed]),
        ("Reuse full response", [hit]),
        ("Stale counts on cache hit", [{**hit, **usage}]),
        ("Reuse 8 prompt tokens", [{**chat, READ: 8}]),
        ("Missing output count", [{OP: "chat", INPUT: 23}]),
        ("Explicit zero output", [{OP: "chat", INPUT: 23, OUTPUT: 0}]),
        ("Two potential owners", [chat, chat]),
    )


if __name__ == "__main__":
    print(f"{'Case':<27} {'Span sum':>8} {'Inference':>10}   Reason")
    for title, example in cases():
        result = compare(example)
        count = "unknown" if result.inference is None else str(result.inference)
        print(f"{title:<27} {result.visible:>8} {count:>10}   {result.reason}")
