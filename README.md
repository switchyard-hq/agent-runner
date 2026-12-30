# Switchyard agent runner

**Hand in a goal, get back a drafted ticket with its sources.** The agent runner is the [Switchyard](https://github.com/switchyard-hq/switchyard) service that has a small team of AI agents research a goal in your company's files. A run takes minutes, survives a crash of the machine working on it, and has hard limits on what it may use.

[![Quality checks](https://github.com/switchyard-hq/agent-runner/actions/workflows/quality-checks.yml/badge.svg)](https://github.com/switchyard-hq/agent-runner/actions/workflows/quality-checks.yml)
[![Quality Gate](https://sonarcloud.io/api/project_badges/measure?project=switchyard-hq_agent-runner&metric=alert_status)](https://sonarcloud.io/summary/new_code?id=switchyard-hq_agent-runner)
[![Coverage](https://sonarcloud.io/api/project_badges/measure?project=switchyard-hq_agent-runner&metric=coverage)](https://sonarcloud.io/summary/new_code?id=switchyard-hq_agent-runner)
[![License](https://img.shields.io/badge/license-Apache--2.0-blue)](LICENSE)

## Where it sits

```text
app ──▶ edge ──/v1/agents/runs──▶ api ──▶ PostgreSQL (runs: also the queue) ◀── worker
                                                                                  │
                                      llm-gateway ◀── model calls ────────────────┤
                                      knowledge-base ◀── searches, text checks ───┘
```

One image runs as two processes, `api` and `worker`. Neither keeps local state: add workers to work on more runs at once.

| Contract | Role |
|---|---|
| `http/team-manager-internal.v1.yaml` | calls, to know which team a key belongs to |
| `http/llm-gateway-internal.v1.yaml` | calls, naming the team's key by its ID, so the team's budget, rate limit and usage records apply |
| `http/knowledge-base-internal.v1.yaml` | calls, to search the files the team may read, and to learn whether a text is sensitive |

The canonical contracts live in the umbrella repo's [`contracts/`](https://github.com/switchyard-hq/switchyard/tree/main/contracts); `resources/contracts/` holds this service's copy, and CI fails if it drifts (`make check-contracts`).

## The agents

```text
supervisor ──▶ researchers, side by side ──▶ analyst ──▶ writer ──▶ ticket
                       ▲                        │
                       └──── what is missing ───┘
```

| Agent | Does |
|---|---|
| Supervisor | breaks the goal into up to 4 questions |
| Researcher | one per question; searches the knowledge base, and tries other words if it finds nothing |
| Analyst | judges whether the findings are enough, and may ask for what is missing once |
| Writer | drafts the ticket from the findings, naming the source of each statement |

Only what the knowledge base answered is passed on, never a researcher's own words. The ticket is a draft: **no agent can create, change or send anything.**

## What it does

| | Behaviour | Proven by |
|---|---|---|
| Turns a goal into a ticket | With the sources each statement comes from; one that does not exist is taken out | `test_a_goal_becomes_a_ticket_with_its_sources` |
| Survives a crash | Another worker goes on with the run, and repeats only what was not finished | `test_a_killed_workers_run_is_finished_by_another` |
| Never works on a run twice | A worker that wakes up late has lost the run and changes nothing | `test_a_worker_that_wakes_up_late_changes_nothing` |
| Hands runs back | A worker that is stopped returns its runs to the queue at once | `test_a_stopping_worker_hands_its_run_back` |
| Waits | A service that is down, or a rate limit, makes a run wait and go on, not fail | `test_a_busy_gateway_is_waited_for` |
| Has limits | Steps, tokens, time and pickups per run; open runs per team | `test_a_run_that_cannot_go_on_says_why`, `test_a_run_ends_when_its_time_is_up`, `test_a_team_cannot_fill_the_queue` |
| Has the team pay | Every model call is made for the key that started the run; once that key is revoked, the run ends | `test_the_team_pays_for_every_call_by_its_keys_id` |
| Keeps teams apart | Another team's run does not exist | `test_another_teams_run_does_not_exist` |
| Refuses sensitive goals | Before anything is stored or sent to a model; if it cannot be checked, nothing starts | `test_a_goal_with_pay_is_refused_and_kept_nowhere`, `test_a_goal_that_cannot_be_checked_starts_nothing` |
| Checks the ticket too | A ticket that gives something away is written again, or the run fails | `test_a_leaked_salary_is_written_out_and_never_kept` |
| Refuses tools agents do not have | Whatever a model or a file asks for | `test_a_tool_the_agents_do_not_have_is_refused_and_the_run_goes_on` |
| Can be cancelled | No further step is taken | `test_a_run_cancelled_in_work_stops_and_leaves_nothing` |

## API

| Route | Auth | Use |
|---|---|---|
| `POST /v1/agents/runs` | team key | start a run: `{"goal": "...", "model": "smart"}`; `model` is optional. Answers 202. With an `Idempotency-Key` header, the same key again returns the first run |
| `GET /v1/agents/runs/{id}` | team key | the run, its steps so far, and its ticket once it has succeeded |
| `POST /v1/agents/runs/{id}/cancel` | team key | end the run; one that has ended stays as it is |
| `GET /health`, `GET /ready` | none | liveness; readiness (keys loaded, PostgreSQL answers) |
| `GET /metrics` | none | Prometheus metrics; keep it inside the network |
| `GET /openapi.json`, `GET /docs` | none | the spec, generated from code, and Swagger UI |

```sh
curl -X POST http://localhost:8080/v1/agents/runs -H "Authorization: Bearer $TEAM_KEY" \
  -H "Content-Type: application/json" -d '{"goal": "Find out why refunds take so long"}'
curl http://localhost:8080/v1/agents/runs/<id> -H "Authorization: Bearer $TEAM_KEY"   # again until ended_at is set
```

`api/openapi/agent-runner.json` is a copy of the spec. After changing a route, run `make docs`; CI fails if the copy is out of date.

### How a run ends

`status` is `queued`, `running`, `succeeded`, `failed` or `cancelled`. A failed run has a `reason`:

| Reason | Means |
|---|---|
| `nothing_found` | the team's files say nothing about any of the questions |
| `step_limit`, `token_limit`, `time_limit` | the run used what it may |
| `budget_exceeded` | the team's monthly budget is spent |
| `key_not_active` | the key that started the run was revoked or has expired |
| `model_refused` | the gateway or the knowledge base refuses the request, such as an unknown model |
| `malformed_reply` | the model did not answer in the expected form, twice |
| `sensitive_result` | the ticket held sensitive data, twice |
| `pickup_limit` | picked up too often: workers crashed, or a service stayed down |
| `internal_error` | a fault in this service; the log has the run's ID |

## What is kept

- **For good:** the goal, the ticket, and of each step the agent, the kind of step, its tokens and its time. The goal and the ticket have passed the knowledge base's check for sensitive data.
- **Until the run ends:** what the agents found so far, in LangGraph's checkpoint tables. It comes from the knowledge base, which has removed sensitive data. It is deleted with the run's end, whichever way it ends.
- **Never:** the team's key (only its ID), prompts, and model replies in the log. Reporting to LangSmith is off, whatever the environment says.

The check for sensitive data is not perfect; the knowledge base's README says what it finds. Runs are not deleted by age yet.

## Limits

Set in the configuration file, for every team alike:

| Setting | Default | Limits |
|---|---|---|
| `limits.steps` | 40 | model calls and searches of one run |
| `limits.tokens` | 200,000 | tokens of one run; agents already at work may finish their step, so it can end a little over |
| `limits.seconds` | 1,800 | time since the run was first picked up |
| `limits.pickups` | 6 | how often a run is picked up again |
| `limits.open_runs_per_team` | 10 | runs a team has waiting or in work |

A search has the knowledge base ask a model too. The team pays for that call and it counts as a step, but its tokens are not in `tokens_used`.

## When something is down

| Down | Effect |
|---|---|
| llm-gateway or knowledge-base | runs wait 5 s, then twice as long each time, about 5 minutes in all; after that they fail with `pickup_limit`. New runs get 503 while the knowledge base is down, as their goal cannot be checked |
| team-manager | the last known keys stay valid |
| PostgreSQL | requests get 503; workers wait, and go on with their runs |
| every worker | runs stay queued |

A worker says every 20 seconds that it still works on a run. After 60 seconds of silence (`worker.hold_seconds`) another worker takes it.

## Metrics

The `api` serves `/metrics` on `server.port`, the `worker` on `worker.metrics_port`. None holds a team or a goal.

| Metric | From | Tells |
|---|---|---|
| `switchyard_agent_open_runs{status}` | api | runs `queued` and `running`; the api reports them, so a dead worker is noticed |
| `switchyard_agent_runs_ended_total{result}` | worker | `succeeded`, or the reason of the failure |
| `switchyard_agent_runs_handed_back_total` | worker | runs put back to wait for a service, or because the worker stopped |
| `switchyard_policy_snapshot_age_seconds` | api | how old the known keys are |
| `switchyard_http_requests_total{route,method,status}`, `switchyard_http_request_duration_seconds`, `switchyard_inflight_requests` | api | as in every Switchyard service |

## Configuration

One file per profile, `resources/config/configuration-<profile>.yaml`, picked by `PROFILE` (default `local`). Secrets come from these variables, or from the files `<NAME>_FILE` points at:

| Variable | Holds |
|---|---|
| `DATABASE_URL` | the PostgreSQL address (`database.dsn_env`) |
| `SWITCHYARD_SERVICE_TOKEN` | the token the services share, 32+ characters (`internal_api.service_token_env`) |

## Development

Python 3.12, [uv](https://docs.astral.sh/uv/) and Docker (for the e2e tests and the image). `make help` lists every target; the everyday ones:

```sh
make all       # install, lint, types, unit tests: everything a PR needs without Docker
make test-e2e  # both processes over PostgreSQL, with stand-ins for the other services
make test-all  # both suites side by side
make cover     # unit and e2e coverage merged; fails under 80%
make docker    # the image, failing over its size budget
```

Layout, under `src/agent_runner`: `runs` (what a run is, and the use cases of the api and the worker), `agents` (the four roles, and the [LangGraph](https://github.com/langchain-ai/langgraph) graph that joins them), `infra` (the adapters), `bootstrap.py` (the wiring).

To run the whole system, use the umbrella repo's Docker Compose stack.

## License

[Apache 2.0](LICENSE)
