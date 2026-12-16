# One generation, three spans, 29 tokens

A support bot generates a reply. Two people reopen it. The provider returns the
original usage on both reads. What should the dashboard count?

| Operation | Input | Output | New inference tokens |
| --- | ---: | ---: | ---: |
| `chat` | 23 | 6 | 29 |
| `fetch_response` | 23 | 6 | 0 |
| `fetch_response` | 23 | 6 | 0 |
| **Total** | **69** | **18** | **29** |

Adding the visible counts gives **87**, three times the inference usage.
You can reproduce this offline from the repository root with Python 3.9+.

```sh
python demo/token_accounting.py
```

The full-cache flag `gen_ai.response.cached` follows the proposal in [#789](https://github.com/open-telemetry/semantic-conventions-genai/pull/789).
Check the convention version used by your producer before relying on it.

The example uses synthetic span attributes. Each case is already grouped by
logical generation and uses one instrumentation layer. There are no prompts,
network calls or credentials. The example leaves Forge's queries unchanged.

## Check a dashboard

1. Trace one generation through its first read and a second read. A fetch can
   report the original usage and its own duration. Check that the **sum** of
   inference usage measurements stays at 23 input and 6 output across both
   reads. A histogram's count measures observations, not tokens.
2. Repeat with a full response cache hit. No model ran. Investigate stale
   usage on that span. A prompt cache read is different. If 8 of the 23 input
   tokens came from the prompt cache, the total is still 29.
3. Remove the generation from the trace. A fetch alone tells you what the
   provider returned. It cannot establish when or where the generation was
   counted. Report unknown when the owner is missing or ambiguous, or when
   a token total is missing. An explicit zero remains valid.

For a production panel use the inference usage metrics emitted by the owning
layer. Check for overlapping SDK and gateway sources before aggregation.
Use the response ID for trace investigation only. It is neither a universal
deduplication key nor a suitable metric label. Token volume alone cannot tell
you the invoice amount or the price of cached input.

## Evidence

- [OpenTelemetry fetched response usage](https://github.com/open-telemetry/semantic-conventions-genai/pull/516)
- [OpenTelemetry mock server, first poll in progress](https://github.com/open-telemetry/semantic-conventions-conformance/pull/504)
- [Proposed background inference example and SDK checks](https://github.com/open-telemetry/semantic-conventions-genai/pull/864)
- [Conformance regression for full response cache hits](https://github.com/open-telemetry/semantic-conventions-conformance/pull/696)
