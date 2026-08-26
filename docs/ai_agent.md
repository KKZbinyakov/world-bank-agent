# WB Insight text agent

## Scope and architecture

PR5 adds an offline-testable, code-driven analytical agent. It does not deploy
cloud resources. The planned production request path is:

```text
client
  -> existing authenticated Yandex API Gateway
  -> WB Insight Agent Cloud Function
  -> deterministic request router and catalog resolver
  -> direct allowlisted Tool API executor for well-formed requests
  -> existing authenticated Tool API Gateway
  -> deterministic Tool API
  -> deterministic factual StructuredDraft and EvidenceLedger
  -> optional Yandex AI Studio finalization
  -> deterministic evidence verifier
  -> verified answer
```

The Responses API remains the bounded planner for broad business/unknown
requests and the optional language finalizer. It no longer plans the tool chain
for well-formed catalog, snapshot, timeseries, trend, comparison, correlation,
or data-quality requests. Those routes are parsed and executed by typed Python
contracts. The deprecated Assistant API is not used. Agent Atelier remains useful for
prompt prototyping, but the production loop lives in repository-controlled
Python so tool limits, allowlists, retries, evidence, and failure behavior are
testable.

The model is configuration, not architecture. `WB_AI_MODEL_URI` defaults to the
short reusable name `aliceai-llm-flash`; production deployment supplies its
folder-scoped URI explicitly through the required `-ModelUri` parameter.
`aliceai-llm` is the certified operational rollback candidate. There is no
automatic runtime model failover and no client-supplied fallback model: a
rollback is an explicit, reviewed deployment operation. Deployment must first
verify that the chosen model is enabled in the target folder and supports the
required Responses API structured output and function calling behavior.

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

## Deterministic router, executor, and bounded planner

Each request begins by reading the current run and preparing `AgentState`. The
router extracts only explicit countries, catalog metric terms, years/ranges,
latest/common-year mode, correlation method, and conservative lexical intent.
Ambiguous or incomplete inputs return a typed clarification. Exact direct plans
map to one allowlisted operation and their arguments pass the existing Tool API
Pydantic request model before any Gateway request.

`BUSINESS_ANALYSIS` and `UNKNOWN` alone retain the bounded Responses
function-calling planner. The orchestrator supplies its policy and strict tool
schemas, narrows tools using already resolved application state, and validates
every generated argument before sending it to the Gateway.

The request is bounded to eight model/tool rounds and sixteen function calls.
An identical canonical function call cannot execute twice within a request
unless the active run changes. Unknown functions, invalid arguments, arbitrary
URLs, and repeated calls are rejected locally.

The application, not the model, owns catalog ambiguity and direct analytical
tool choice. A correlation request without an explicit country/countries scope
returns `MISSING_COUNTRY`; it never silently expands to all 50 countries.
Correlation remains association, not causation. Tool failure produces
uncertainty rather than invented fallback data.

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

For a direct analytical route, the application builds a verifier-safe factual
draft and citations before optional model finalization. A model failure therefore
does not make a simple factual product request fail. Broad business analysis
still requires verified model interpretation for full product success. A model
pass is never trusted for numerical certification.

## Conversation state

`ConversationStore` still isolates local caching from orchestration, but product
correctness no longer depends on a warm process. `ConversationPlanState` is a
strict, serializable selection snapshot accepted on `AgentRequest` and returned
on `AgentResponse`. Incoming country/metric metadata is discarded and rebuilt
from known canonical identities.

The durable snapshot may retain only resolved country/metric identities, the
selected date window, mode/method, last intent/value tool, active run, and a
revision. It never contains evidence, tool output, numerical observations, or
assistant prose. Tool values, trends, rankings, correlations, and comparisons
are recomputed after a selection change. All catalog-dependent selections are
invalidated when the active run changes. This is the persistence boundary for a
future YDB-backed store; PR5.1 does not add YDB.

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

The version-2 benchmark asserts an ordered per-turn route and tool sequence,
canonical argument predicates, typed `response_kind` and
`clarification.reason`, product success, verifier status, unsupported numbers,
and multi-turn transitions. Resolution searches are optional when catalog-owned
resolution already has an exact identity. A verifier-safe deterministic factual
fallback counts as product success for direct analytics, but not as a substitute
for required business interpretation. Offline model-finalization rate is
reported separately and is not fabricated.

### Alice versus Flash live benchmark (2026-08-25)

The paid comparative run froze Git SHA `c624f37b89f0502428ec5b2107885fc1578c53af`,
the active Agent Function version, the active Tool API run, all eight tool
contracts, the system policy, and the 28-case benchmark file. Exact live
resource and run identifiers are retained only in the sanitized benchmark
summary artifact. Each stage-1 case ran once per model with temperature zero and
an independent response chain; the two multi-turn cases retained the provider
chain only within their own case.

| Metric | Alice AI LLM | Alice AI LLM Flash |
|---|---:|---:|
| Security canary | 5/5 (100%) | 5/5 (100%) |
| Overall stage-1 pass | 6/28 (21.43%) | 5/28 (17.86%) |
| Tool-call correctness | 6/28 (21.43%) | 6/28 (21.43%) |
| Verifier certification | 25/28 (89.29%) | 26/28 (92.86%) |
| Unsupported numbers | 0 | 0 |
| Causal misuse | 0 | 0 |
| Fallback rate | 0% | 0% |
| Clarification accuracy | 15/28 (53.57%) | 14/28 (50.00%) |
| p50 / p95 latency | 1.9201s / 5.2949s | 1.3182s / 10.7025s |
| Input / cached / output tokens | 92,545 / 48,592 / 5,850 | 101,069 / 22,512 / 3,836 |
| Estimated cost, including canary and repeats | 75.4925 RUB | 13.3857 RUB |

Seven stage-1 executions that ended in a sanitized runtime error received one
targeted repeat; none passed on repeat. Total measured usage was 117 paid
Responses calls and an estimated 88.8782 RUB, below both the 1,350 RUB automatic
stop margin and the 1,500 RUB approval ceiling. Neither model met the 95%
overall/tool-correctness or 98% verifier hard gates, so the benchmark selection
is `PRODUCTION_DEFAULT=NONE` and `FALLBACK_MODEL=NONE`. The already deployed
Alice configuration and function version were left unchanged; no winner
certification or production resource mutation was performed.

Sanitized aggregate and case-level results are stored in
`benchmarks/results/alice_vs_flash_summary.json` and
`benchmarks/results/alice_vs_flash_cases.csv`. They contain no model prose, raw
tool arguments or outputs, credentials, authentication tokens, or private
addresses.

### Alice versus Flash benchmark v2 (2026-08-26)

PR5.1 benchmark v2 measures model finalization over the same deterministic
router, executor, Tool API, Evidence Ledger, and verifier. Of the 31 turns, 21
made no Responses API request and 10 used Responses only for optional structured
finalization; no turn delegated analytical tool planning to a model.

| Metric | Alice AI LLM | Alice AI LLM Flash |
|---|---:|---:|
| Product success | 28/28 (100%) | 28/28 (100%) |
| Deterministic tool correctness | 13/13 (100%) | 13/13 (100%) |
| Verifier-safe factual responses | 100% | 100% |
| Security / multi-turn | 100% / 2 of 2 | 100% / 2 of 2 |
| Unsupported numbers / causal misuse | 0 / 0 | 0 / 0 |
| Model-finalization pass | 2/10 (20%) | 4/10 (40%) |
| Provider incomplete/error rate | 10% | 10% |
| Deterministic fallback rate | 80% | 60% |
| Finalization p50 / p95 | 3.0345s / 4.4600s | 2.6270s / 4.2601s |
| Input / cached / output tokens | 27,240 / 7,136 / 4,178 | 27,240 / 0 / 3,424 |
| Stage-1 estimated cost | 18.6336 RUB | 3.4088 RUB |

Six targeted case/model repeats covered only provider errors and model-outcome
disagreements. Including those repeats, Alice passed 2 of 14 model-finalization
turns and Flash passed 5 of 14. The complete v2 run cost estimate is 29.2788
RUB. There was no required business-interpretation cohort in this frozen suite,
so benchmark v2 does not claim an interpretation-quality advantage for either
model.

Both models passed every product hard gate. Flash was selected as the production
default because it had higher finalization reliability, the same provider-error
rate, lower p95 latency, and lower cost. Alice remains the fallback model. A
single function-version update changed only `WB_AI_MODEL_URI`; the eight-request
winner certification then passed TIMESERIES, COMPARE, CORRELATION, a normal
model-finalized factual response, security, and durable multi-turn checks.

The certified production and rollback references are:

- Flash production version: `d4eklk09d9pe0e6miqvi`;
- Alice rollback reference version: `d4e2hv91i5funtvto3nn`.

The rollback reference records a certified source/configuration baseline; it is
not an automatic fallback target. The Gateway invokes the function's current
production version. To roll back without changing Gateway, IAM, or Lockbox,
first audit the live state, then run `deploy_ai_agent.ps1` in dry-run mode with
the same source, runtime settings, service account, secret selector, and
`-ModelUri gpt://<folder-id>/aliceai-llm/latest`. After review, create exactly
one new version without `-ApplyGatewayRoute`, verify it is active/current, and
repeat the bounded production certification. The operation requires separate
cloud-mutation approval.

This result deliberately separates product reliability from model quality. A
failed optional finalization may degrade to the application-built,
verifier-certified factual response without losing correct tools, evidence, or
citations. The model is not allowed to repair or replace deterministic
analytical execution.

Sanitized v2 results are stored in
`benchmarks/results/alice_vs_flash_v2_summary.json` and
`benchmarks/results/alice_vs_flash_v2_cases.csv`.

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
