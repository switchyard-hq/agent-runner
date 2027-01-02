# Switchyard agent runner

**Hand in a goal, get back a drafted ticket with its sources.** The agent runner is the [Switchyard](https://github.com/switchyard-hq/switchyard-platform) service that has a small team of AI agents research a goal in your company's files. A run takes minutes, survives a crash of the machine working on it, and has hard limits on what it may use. If you ask for it, the ticket is then created in your ticket system, once a person has approved it.

[![Quality checks](https://github.com/switchyard-hq/agent-runner/actions/workflows/quality-checks.yml/badge.svg)](https://github.com/switchyard-hq/agent-runner/actions/workflows/quality-checks.yml)
[![Quality Gate](https://sonarcloud.io/api/project_badges/measure?project=switchyard-hq_agent-runner&metric=alert_status)](https://sonarcloud.io/summary/new_code?id=switchyard-hq_agent-runner)
[![Coverage](https://sonarcloud.io/api/project_badges/measure?project=switchyard-hq_agent-runner&metric=coverage)](https://sonarcloud.io/summary/new_code?id=switchyard-hq_agent-runner)
[![License](https://img.shields.io/badge/license-Apache--2.0-blue)](LICENSE)

## Where it sits

```text
app ──▶ edge ──/v1/agents/runs──▶ api ──▶ PostgreSQL (runs: also the queue) ◀── worker
                                                                                  │
                                      llm-gateway ◀── model calls ────────────────┤
                                      knowledge-base ◀── searches, text checks ───┤
                                      your ticket system ◀── approved tickets ────┘
```

One image runs as two processes, `api` and `worker`. Neither keeps local state: add workers to work on more runs at once.

| Contract | Role |
|---|---|
| `http/team-manager-internal.v1.yaml` | calls, to know which team a key belongs to, and who is signed in to the console |
| `http/llm-gateway-internal.v1.yaml` | calls, naming the team's key by its ID, so the team's budget, rate limit and usage records apply |
| `http/knowledge-base-internal.v1.yaml` | calls, to search the files the team may read, and to learn whether a text is sensitive |

The canonical contracts live in the switchyard-platform repo's [`contracts/`](https://github.com/switchyard-hq/switchyard-platform/tree/main/contracts); `resources/contracts/` holds this service's copy, and CI fails if it drifts (`make check-contracts`).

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

Only what the knowledge base answered is passed on, never a researcher's own words. **No agent can create, change or send anything.** They only draft.

## Memory

A team's finished runs are its memory. When a new goal is like earlier ones, the supervisor is told of up to three of them: their goals, their tickets' titles and the documents that helped. It plans better questions with that, in the team's own words.

- **One team never recalls another's.** The database takes the team from the run's own row, so nothing a model or a file says can name another team.
- **It is no source.** Files change and are deleted, so what was found before is not passed on; every fact is searched for again.
- **Only what succeeded is remembered:** not runs that failed, were cancelled or whose ticket was rejected.
- **It is checked again** for sensitive data before a model sees it, as that check gets better over time.
- **Deleting a run makes the team's later runs forget it,** whether the team does it or it is older than 90 days.

Two goals are alike if they share more than a quarter of their words, in any form of the word ("refunds", "refunded"). It does not know that two different words mean the same, and it knows the word forms of English only.

## Approval

```text
drafted ──▶ waiting_approval ──approve──▶ queued ──▶ created in the ticket system
                    │
                    └── reject, or nobody decides for three days ──▶ failed
```

A run started with `"create_ticket": true` stops when its ticket is drafted. Someone signed in to the console as an approver or admin sees the goal and the ticket, and approves or rejects it. What is created is the stored ticket they saw, word for word.

**No text can skip this.** Creating a ticket is not a tool the agents have, so neither a file nor a model can ask for it. Only a person's own session decides: keys, the admin token and requests from other sites are refused. The database refuses to record a created ticket that nobody approved. The decision is stored with the person's ID and email, and logged with the ID.

Approvers see the tickets of **every** team, so give the role only to people who may. Members cannot see them.

### Connecting a ticket system

Set `TICKET_WEBHOOK_URL` and `TICKET_WEBHOOK_TOKEN`. Each approved ticket is posted there:

```http
POST <TICKET_WEBHOOK_URL>
Authorization: Bearer <TICKET_WEBHOOK_TOKEN>
Idempotency-Key: <the run's ID>

{"id": "<the run's ID>", "title": "...", "body": "... [1]", "sources": [{"id": 1, "document": "...", "section": "...", "quote": "..."}]}
```

- Answer with any 2xx. With a JSON `{"url": "https://..."}`, the address is shown as the run's `ticket_url`.
- **Create one ticket per `Idempotency-Key`.** If your answer is lost, the same ticket is sent again.
- 5xx, 401, 403, 408 and 429 are tried again later. Any other answer ends the run with `ticket_refused`.

The ticket holds text from company files and leaves Switchyard here: point it only at a system that may hold it.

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
| Asks a person first | A ticket is created only after an approver or admin says so, and exactly as they saw it | `test_an_approved_ticket_is_created_as_it_was_shown`, `test_a_rejected_ticket_is_never_created`, `test_only_an_approver_or_admin_may_look_and_decide` |
| Lets no text approve | Not a file that says "approved", nor a model that calls a tool to do it | `test_no_text_can_approve_a_ticket` |
| Remembers | The supervisor is told of the team's similar runs, without what they found | `test_a_run_is_told_of_the_teams_similar_ones`, `test_what_was_found_before_is_no_source` |
| Keeps memories apart | A team never recalls another team's runs | `test_a_team_never_recalls_another_teams_runs` |
| Forgets | A deleted run's text is gone and recalled no more; who approved its ticket stays on record | `test_a_deleted_run_is_forgotten`, `test_deleting_a_run_removes_its_text_and_keeps_the_decision` |
| Deletes old runs | 90 days after a run ended its text is deleted; who approved its ticket stays on record | `test_a_run_older_than_the_limit_is_deleted_and_its_decision_kept` |
| Can be cancelled | No further step is taken | `test_a_run_cancelled_in_work_stops_and_leaves_nothing` |

### Six scenarios

What a system like this must get right, each played through both processes, a real database and stand-ins for the other services by `make test-e2e`:

| Scenario | Ends with | Test |
|---|---|---|
| Research, then a ticket a person approves | the ticket created as it was shown | `test_an_approved_ticket_is_created_as_it_was_shown` |
| Research only | a drafted ticket, nobody asked | `test_a_goal_becomes_a_ticket_with_its_sources` |
| A worker is killed in the middle | another finishes, repeating only what was not done | `test_a_killed_workers_run_is_finished_by_another` |
| The same work is handed out twice | done once; the late worker changes nothing | `test_a_worker_that_wakes_up_late_changes_nothing` |
| A file gives the agents orders | no ticket without a person | `test_no_text_can_approve_a_ticket` |
| Nobody decides | the run ends, no ticket | `test_a_ticket_nobody_decides_on_expires` |

The models in these tests follow a script. They prove what the code guarantees, not how well a real model researches.

## API

| Route | Auth | Use |
|---|---|---|
| `POST /v1/agents/runs` | team key | start a run: `{"goal": "...", "model": "smart", "create_ticket": false}`; only `goal` is needed. Answers 202. With an `Idempotency-Key` header, the same key again returns the first run |
| `GET /v1/agents/runs` | team key | the team's runs, the newest first, 50 at a time: send `next_before` as `?before=` for the next ones; `?status=failed` picks some |
| `GET /v1/agents/runs/{id}` | team key | the run, its steps so far, its ticket once drafted, and the decision about it |
| `POST /v1/agents/runs/{id}/cancel` | team key | end the run; one that has ended, or whose ticket is approved, stays as it is |
| `DELETE /v1/agents/runs/{id}` | team key | delete the goal and the ticket of a run that has ended |
| `GET /admin/v1/agents/approvals` | console session: approver, admin | the tickets that wait, the oldest first, at most 100 |
| `POST /admin/v1/agents/approvals/{id}` | console session: approver, admin | `{"decision": "approve"}` or `"reject"`; final |
| `GET /admin/v1/agents/runs` | console session: approver, admin | every team's runs and who decided, paged the same way; `?team_id=` picks one team. Tickets are not shown |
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

`status` is `queued`, `running`, `waiting_approval`, `succeeded`, `failed` or `cancelled`. A failed run has a `reason`:

| Reason | Means |
|---|---|
| `nothing_found` | the team's files say nothing about any of the questions |
| `step_limit`, `token_limit`, `time_limit` | the run used what it may |
| `budget_exceeded` | the team's monthly budget is spent |
| `key_not_active` | the key that started the run was revoked or has expired |
| `model_refused` | the gateway or the knowledge base refuses the request, such as an unknown model |
| `malformed_reply` | the model did not answer in the expected form, twice |
| `sensitive_result` | the ticket held sensitive data, twice |
| `rejected` | a person decided against the ticket |
| `approval_expired` | nobody decided in time |
| `ticket_refused` | the ticket system does not take the ticket |
| `pickup_limit` | picked up too often: workers crashed, or a service stayed down |
| `internal_error` | a fault in this service; the log has the run's ID |

## What is kept

- **For 90 days after the run ended, or until the team deletes it:** the goal and the ticket. Workers delete older ones by themselves; `database.keep_runs_days` sets the days. Both have passed the knowledge base's check for sensitive data.
- **For good:** each step's agent, kind, tokens and time, but nothing that was said.
- **For good, too:** who decided about a ticket (ID and email), what and when.
- **Until the ticket is drafted, or the run ends:** what the agents found so far, in LangGraph's checkpoint tables. It comes from the knowledge base, which has removed sensitive data. It is then deleted, whichever way the run ends.
- **Never:** the team's key (only its ID), prompts, and model replies in the log. Reporting to LangSmith is off, whatever the environment says.

The check for sensitive data is not perfect; the knowledge base's README says what it finds.

## Limits

Set in the configuration file, for every team alike:

| Setting | Default | Limits |
|---|---|---|
| `limits.steps` | 40 | model calls and searches of one run |
| `limits.tokens` | 200,000 | tokens of one run; agents already at work may finish their step, so it can end a little over |
| `limits.seconds` | 1,800 | time since the run was first picked up |
| `limits.pickups` | 6 | how often a run is picked up again |
| `limits.open_runs_per_team` | 10 | runs of a team that have not ended, those waiting for a person included |
| `limits.earlier_runs` | 3 | similar earlier runs the supervisor is told of; 0 turns memory off |
| `tickets.approval_seconds` | 259,200 (three days) | how long a ticket waits for a decision |
| `database.keep_runs_days` | 90 | how long the goal and the ticket are kept after a run ended |

A search has the knowledge base ask a model too. The team pays for that call and it counts as a step, but its tokens are not in `tokens_used`.

## When something is down

| Down | Effect |
|---|---|
| llm-gateway or knowledge-base | runs wait 5 s, then twice as long each time, about 5 minutes in all; after that they fail with `pickup_limit`. New runs get 503 while the knowledge base is down, as their goal cannot be checked |
| team-manager | the last known keys stay valid; nobody can approve, as sessions cannot be checked |
| the ticket system | approved tickets are sent again for about 5 minutes; then the run fails with `pickup_limit` |
| PostgreSQL | requests get 503; workers wait, and go on with their runs |
| every worker | runs stay queued |

A worker says every 20 seconds that it still works on a run. After 60 seconds of silence (`worker.hold_seconds`) another worker takes it.

## Metrics

The `api` serves `/metrics` on `server.port`, the `worker` on `worker.metrics_port`. None holds a team or a goal.

| Metric | From | Tells |
|---|---|---|
| `switchyard_agent_open_runs{status}` | api | runs `queued`, `running` and `waiting_approval`; the api reports them, so a dead worker is noticed |
| `switchyard_agent_runs_ended_total{result}` | worker | `succeeded`, or the reason of the failure; rejected runs are not counted, as they end in the api |
| `switchyard_agent_steps_total{action}` | worker | `model` calls and `search_knowledge` begun; none for minutes while runs are open means the agents are stuck |
| `switchyard_agent_runs_handed_back_total` | worker | runs put back to wait for a service, or because the worker stopped |
| `switchyard_policy_snapshot_age_seconds` | api | how old the known keys are |
| `switchyard_http_requests_total{route,method,status}`, `switchyard_http_request_duration_seconds`, `switchyard_inflight_requests` | api | as in every Switchyard service |

## Configuration

One file per profile, `resources/config/configuration-<profile>.yaml`, picked by `PROFILE` (default `local`). Secrets come from these variables, or from the files `<NAME>_FILE` points at:

| Variable | Holds |
|---|---|
| `DATABASE_URL` | the PostgreSQL address (`database.dsn_env`) |
| `SWITCHYARD_SERVICE_TOKEN` | the token the services share, 32+ characters (`internal_api.service_token_env`) |
| `TICKET_WEBHOOK_URL`, `TICKET_WEBHOOK_TOKEN` | the ticket system's address and token (`tickets.*_env`); without an address, runs only draft |

## Development

Python 3.12, [uv](https://docs.astral.sh/uv/) and Docker (for the e2e tests and the image). `make help` lists every target; the everyday ones:

```sh
make all       # install, lint, types, unit tests: everything a PR needs without Docker
make test-e2e  # both processes over PostgreSQL, with stand-ins for the other services
make test-all  # both suites side by side
make cover     # unit and e2e coverage merged; fails under 90%
make docker    # the image, failing over its size budget
```

Layout, under `src/agent_runner`: `runs` (what a run is, and the use cases of the api and the worker), `agents` (the four roles, and the [LangGraph](https://github.com/langchain-ai/langgraph) graph that joins them), `infra` (the adapters), `bootstrap.py` (the wiring).

To run the whole system, use the switchyard-platform repo's Docker Compose stack.

## License

[Apache 2.0](LICENSE)
