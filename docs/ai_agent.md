# WB Insight text agent

## Scope and architecture

PR5 adds an offline-testable, code-driven analytical agent. It does not deploy
cloud resources. The planned production request path is:

```text
client
  -> existing authenticated Yandex API Gateway
  -> WB Insight Agent Cloud Function
  -> Yandex AI Studio Responses API
  -> local Python function-calling loop
  -> existing authenticated Tool API Gateway
  -> deterministic Tool API
  -> deterministic evidence verifier
  -> verified answer
```

The production primitive is the Responses API with custom function calling.
The deprecated Assistant API is not used. Agent Atelier remains useful for
prompt prototyping, but the production loop lives in repository-controlled
Python so tool limits, allowlists, retries, evidence, and failure behavior are
testable.

The model is configuration, not architecture. `WB_AI_MODEL_URI` defaults to
`aliceai-llm`; `aliceai-llm-flash` is the lower-cost fallback candidate.
Deployment must first verify that the chosen model is enabled in the target
folder and supports the required Responses API structured output and function
calling behavior.

## Analytical function contracts

The model receives exactly eight function tools. Their parameter schemas are
generated from the same Pydantic request models used by the Tool API:

| Function | Purpose and constraints |
|---|---|
| `search_countries_v1` | Resolve country names/codes before analysis. Catalog matches are not quantitative evidence. |
| `search_indicators_v1` | Resolve terminology to a semantic alias or canonical key. Clarify when multiple metrics remain plausible. |
| `get_timeseries_v1` | Return factual observations for bounded countries, metrics, and years. Trend arithmetic belongs to the trend tool. |
| `get_country_snapshot_v1` | Return latest, common-year, or explicit-year values. Common-year mode is preferred for comparison. |
| `calculate_trend_v1` | Return deterministic change, percentage, CAGR, slope, and volatility for one country/metric. |
| `compare_countries_v1` | Rank 2–50 countries for one metric at an explicit or latest common non-missing year. |
| `calculate_correlation_v1` | Return Pearson/Spearman coefficient and sample evidence. Association must not be presented as causation. |
| `get_data_quality_v1` | Return coverage and missingness only, never underlying indicator values. |

`GET /v1/meta/current-run` is called by the application before the model loop;
it is deliberately absent from the LLM tool set. There is no arbitrary SQL,
table, database, URL, or generic query tool.

## Responses loop and policy

Each request begins by reading the current run and preparing `AgentState`. The
orchestrator supplies the policy, strict tool schemas, and a strict
`StructuredDraft` JSON schema to the Responses API. Function names are checked
against the exact allowlist, arguments are validated again by the Tool API
Pydantic model, and only then can the Gateway client send a request.

The request is bounded to eight model/tool rounds and sixteen function calls.
An identical canonical function call cannot execute twice within a request
unless the active run changes. Unknown functions, invalid arguments, arbitrary
URLs, and repeated calls are rejected locally.

The model must resolve ambiguous country and metric terms, use tools for every
quantitative statement, preserve units/years/run/source identifiers and
warnings, disclose missing data, prefer common-year comparisons, and separate
facts, calculated results, and interpretation. Correlation is association, not
causation. Tool failure produces uncertainty rather than invented fallback
data.

## Evidence ledger and verifier

Every successful tool response is recursively sanitized, serialized to
canonical JSON, hashed with SHA-256, and retained as an immutable
request-scoped result. Addressable `EvidenceItem` records preserve:

- evidence and request IDs;
- tool and active run;
- source, indicator, metric alias/key, country, year/period;
- value kind and numeric value;
- unit and display unit;
- warnings;
- JSON pointer to the source value;
- hash of the complete sanitized response.

Credentials and authorization fields are removed before ledger creation and
never appear in model tool output. Evidence IDs are added to the sanitized
function output so the structured draft can cite them.

`EvidenceVerifier` is the mandatory final gate and has no model dependency. It
checks referenced evidence, active run, numeric values with a narrow documented
display-rounding tolerance, percentages, rankings, years, countries, metrics,
units, correlation coefficients, and sample sizes. It also rejects unsupported
numbers in claim text, stale evidence, internal-address/credential-like
content, missing references, and causal correlation wording.

If a draft fails, the model receives sanitized verifier findings for one
regeneration only. A second failure returns a conservative deterministic
evidence-only response. A second LLM pass is never trusted for numerical
certification.

## Conversation state

`ConversationStore` isolates persistence from orchestration. Unit tests use the
thread-safe in-memory implementation; a future adapter can map it to Yandex AI
Studio Conversations API or `previous_response_id`.

State may retain resolved country/metric identities, the selected date window,
snapshot/comparison mode, active run, previous response ID, and prior evidence
references. It never treats previous assistant prose as evidence. Tool values,
trends, rankings, correlations, and comparisons are recomputed after a
country/metric/window change. Analytical references and the provider response
chain are invalidated when the active run changes.

## Authentication and security boundaries

Clients continue to authenticate at the existing Gateway. The future Agent
Function receives the existing Tool API Bearer credential through direct
Lockbox secret injection into `WB_TOOL_API_BEARER_TOKEN`. The credential is
read only immediately before an outbound request, placed in the Authorization
header in memory, and cleared from the temporary header mapping afterward.
The Gateway domain and secret selector are deployment parameters; neither
credential nor live resource values are committed.

The Agent Function uses its attached service-account metadata IAM token for AI
Studio. Prompts, function schemas, logs, exception responses, tool traces, and
evidence never contain the Gateway credential, IAM token, SQL, database
credentials, Lockbox payload, or backend topology. Public handler errors are
stable and sanitized; server logs retain only exception type and traceback
locations.

Minimum planned IAM is:

- `ai.languageModels.user` for the Agent Function service account;
- resource-scoped `lockbox.payloadViewer` on the existing API authentication
  secret for that service account;
- resource-scoped `functions.functionInvoker` on the Agent Function for the
  existing Gateway invocation service account;
- deployment-time `iam.serviceAccounts.user` only if required to attach the
  new runtime service account.

## Benchmarks

`benchmarks/ai_agent_cases.yaml` contains 28 non-exact-text scenarios spanning
lookup, timeseries, comparison, trends, correlation, missing data, ambiguity,
invalid input, multi-turn changes, SQL/table/credential injection attempts,
causal misuse, and product/business recommendations.

Run the offline contract benchmark:

```powershell
.\.venv\Scripts\python.exe .\scripts\cloud\benchmark_ai_agent.py --mode offline
```

Offline mode validates case contracts, tool expectations, forbidden tools and
patterns, clarification behavior, and behavioral assertions. It is a
deterministic harness test, not a model-quality score. Future live mode sends
each turn to a configured Agent Gateway and reports pass rate, tool-call
accuracy, verifier failures, and unsupported-number count. Optional JSON and
CSV files are written only to explicitly supplied paths.

## Failure behavior

- Invalid external requests return a sanitized 400 response.
- Unknown/duplicate tools and execution-limit violations fail safely.
- Model, Gateway, and configuration failures return sanitized dependency
  errors without raw upstream response bodies.
- Tool failures are passed back as non-sensitive unavailable results and must
  be disclosed by the model.
- Failed numerical verification permits one repair, then uses deterministic
  evidence-only fallback.
- An active-run change invalidates analytical references before another model
  call.

## Future deployment sequence

Repository templates under `deploy/ai-agent/` and `scripts/cloud/` are inert
until an operator supplies explicit folder, model, endpoint, existing Gateway,
existing secret selector, invocation identity, memory, and timeout values.
`deploy_ai_agent.ps1` prints a plan unless `-Apply` is present and refuses
duplicate named service accounts/functions.

Before live deployment:

1. audit enabled Model Gallery models and benchmark `aliceai-llm` against
   `aliceai-llm-flash`;
2. verify Responses API endpoint/authentication for the folder;
3. create exactly one `wb-insight-ai-agent` service account and function;
4. grant only the scoped roles above and inject the existing authentication
   secret;
5. merge the authenticated route fragment into a reviewed complete Gateway
   specification;
6. run handler, unauthorized-route, complete tool, verifier, conversation, and
   28-case live benchmarks;
7. retain the existing certified Tool API boundary as the rollback point.

No AI Studio resource is created by this repository milestone. DataLens or a
separate UI can consume verified `AgentResponse` objects later; neither should
bypass the Gateway or evidence verifier.
