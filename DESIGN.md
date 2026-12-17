# DESIGN

A delivery harness: it takes a client's request from a conversation to a released, checked, running app, then serves that app's live traffic and ships change orders while traffic continues. Humans steer; models write text and code; plain code and a held-out gate decide what is released.

## Front door (`harness.py`, `server.py`)
Implements Factory contract v1: `describe`, `submit_order`, `order_status`, `deliver`. Two transports: the Sim Hours **relay** (my laptop; `harness.py` loops `endpoint_inbox_next` -> ack -> handle -> `endpoint_reply`) and a plain **HTTP MCP server** on `$PORT` (`server.py`, used in the sandbox image). `submit_order` and `deliver` are idempotent on `order_id` and `request_id`; the first result is stored and returned again. State is a JSON file that is cleared when a new run id arrives.

## Discovery and the mold (`factory/probe.py`, `factory/stages.py`)
1. `view` lists the people. The harness reads real response samples from the practice services (`probe.py` follows ids found in the view through every read tool) and every policy page.
2. Round 1 asks each person the same set of role-neutral questions (limits and boundaries, exceptions, approvals, errors and duplicates, scheduled work, reply wording, unwritten rules). Rounds 2-4: a model reads the answers and writes specific follow-up questions at the right person, up to a total of 56 questions (the world allows 60).
3. A model turns request + interviews + policy pages into the **mold** (`mold.json`, `MOLD.md`): atomic rules, each with its source. Where nobody answered, the model writes the rule itself with `default: true`, source `default` and a reason; these are listed in `defaults_to_confirm`. Interviews are saved in `conversations/` and in the product repo.

## A home per product (`factory/gitops.py`)
One git repo per product, created by the harness under a bot identity (a separate GitHub account with its own token; in the sandbox it pushes to `SIMHOURS_GIT_REMOTE`). Issues are created per stage; every commit subject starts with its issue (`#3 ...`) and the body carries the Sim Hours run id and the ledger row id.

## Stages, routing and the ledger (`factory/router.py`, `routing.json`)
Stages: discovery, analyse, plan, implement, examine, evaluate (the gate). Each stage is routed in `routing.json` to a harness (`llm-direct`: one model call that returns text or code; `checks-gate` for evaluate) and a model, with a fallback model. If the first model fails, the fallback is used and a routing change with its reason is written to `ledger/routing_changes.jsonl`. Every stage run is one row in `ledger/ledger.jsonl`: product, stage, harness, model, tokens, cost, seconds, outcome, commit. A budget, a call cap and a kill switch (an empty file named `KILL`) are checked before every model call.

## Where the checks live, and how builders are kept from them
The examiner (`stages.examine`) uses a **different model** from the builder (enforced at start-up) and works from the mold, the interviews and the real samples. It never sees the code. Its checks are stored in a **separate repository** (`<product>-checks`) outside the product repo; the builder is a model API call that receives only the mold, plan, tool list, samples and platform notes, so it cannot read the checks. After a failed gate the builder gets only the failing **rule ids** and crash messages, not what the check expected (`orchestrator.hide_expectations`). Checks are data (fixtures + expected tool calls) and run in a separate process against a fake world (`factory/check_runner.py`).

## Gate and mutation testing (`factory/checks.py`)
A version is released only if every check passes; checks marked `money` must pass three runs in a row. After the first build, 16 planted bugs (flipped comparisons, changed numbers, and/or swaps) are run against the checks; the kill rate and surviving mutants are saved in `mutation_report.json` in the checks repo. A person can waive a check only through `GATE_WAIVER`; the waiver is written to the ledger.

## Deployment and traffic (`factory/runtime.py`)
Each released version is loaded from source and health-checked beside the live one. `deliver` goes to the live version; the answer, the serving version and the time are appended to `deliveries/<run>.jsonl`. A per-product store (shared by all versions) holds `claim(key)` so a side effect happens once even when the same event arrives under a new request id.

## Change while live
A change order is analysed against the current mold into a new mold (`superseded_rules` lists replaced rules), the examiner writes checks for changed or new rules, old checks for replaced rules are dropped, the builder edits the running app, the gate runs, the new version is deployed beside the old one and traffic is switched in one step, then `report_change_live` is called. The old version keeps serving until the switch, so no delivery waits for the build.

## Guard rails
Test mode only (the world is a simulation); customer text is data and the builder prompt says so, and the examiner writes checks with hidden instructions in customer text; any money above an approval limit waits for approval (the app requests it and returns `deferred`); budget, call cap and kill switch as above.
