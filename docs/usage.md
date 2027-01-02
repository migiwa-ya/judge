# CLI guide

Use Python 3.11+ on Linux or 3.13+ on macOS. If `os.waitid` is missing, the CLI prints a diagnostic on stderr and returns `python_unsupported` with exit code 2 before creating files or reserving calls.

Run the blocks in order from the repository root in the same shell. This walkthrough uses the [fixed-answer adapter](../examples/echo-adapter) offline. Only `ask`, `ask-batch`, `assess` and `assess-set` send data. Stop if a command fails. Exit code 0 means success and 2 means invalid input or an unavailable result. `gate` also uses 1 for fail and 3 for undetermined. Inspect the JSON `reason` and any diagnostics on stderr.

## Choose a backend

Supply a [configuration file](backends.md) with `--config FILE` before or after the subcommand, or set `JUDGE_CONFIG`. The default is `${XDG_CONFIG_HOME:-~/.config}/judge/backends.json`. For `start`, `auth-check` and `build-set`, use `--backend NAME` or set `JUDGE_BACKEND`. The flag wins. With neither, judge selects a sole backend or lists the choices and stops. Help and `guide` work without configuration.

Session commands use the saved backend regardless of `JUDGE_BACKEND`. Keep supplying the same backend settings. Where accepted, an explicit backend must match. A conflicting `--backend` returns `target_mismatch` before creating a set record or lock. For `auth-check` and `build-set`, choose either `--session` or `--backend`. The offline auth check reports `not_required`, `present` or `missing` without testing credentials or starting a command.

## Start a session

```sh
umask 077
work=$(python3 -B -c 'import os,tempfile; print(os.path.realpath(tempfile.mkdtemp(prefix="judge-example-")))')
export JUDGE_CONFIG="$work/backends.json"
export JUDGE_BACKEND=demo
python3 -B -c 'import json,pathlib; print(json.dumps({"demo":{"type":"command","command":[str(pathlib.Path("examples/echo-adapter").resolve())],"model":"offline"}}))' > "$JUDGE_CONFIG"
bin/judge start > "$work/start.json"
session=$(python3 -B -c 'import json,sys; print(json.load(sys.stdin)["session"])' < "$work/start.json")
bin/judge auth-check --session "$session"
bin/judge status --session "$session"
```

The session starts with zero reservations. Save its absolute path. It stays tied to its backend even if you change the environment. Keep inputs, output and receipts outside the session. Avoid symlinks in file paths. Temporary storage may be cleared by the OS.

## Ask directly

```sh
cat > "$work/question.json" <<'JSON'
{"state":"Checkout fails for all customers.","questions":{"team":{"type":"choice","instructions":"Who should respond?","criteria":{"sales":"Sales","support":"Support"}},"impact":{"type":"score","instructions":"Rate the impact.","criteria":["Minor","Major"]},"urgent":{"type":"noul","instructions":"Is this urgent?"}}}
JSON
bin/judge ask --session "$session" --request "$work/question.json"
cat "$work/question.json" "$work/question.json" | bin/judge ask-batch --session "$session"
```

Read the values at `answers.team.choice`, `answers.impact.score` and `answers.urgent.noul`. The batch returns one JSON object per line in input order. You can also use `--requests` with a JSON Lines file. Direct questions have no receipt.

## Save and verify an assessment

Use a distinct work UUID for your own task. Keep the same assessment file for verification. Save the receipt object separately from the full output.

```sh
cat > "$work/assessment.json" <<'JSON'
{"schema":1,"work_id":"00000000-0000-4000-8000-000000000001","purpose":"triage","revision":{"contract":1,"plan":null,"stage":null},"request":{"state":"Checkout fails for all customers.","questions":{"urgent":{"type":"noul","instructions":"Is this urgent?"}}}}
JSON
bin/judge assess --session "$session" --assessment "$work/assessment.json" > "$work/result.json"
run=$(python3 -B -c 'import json,sys; print(json.load(sys.stdin)["run_id"])' < "$work/result.json")
python3 -B -c 'import json,sys; print(json.dumps(json.load(sys.stdin)["receipt"]))' < "$work/result.json" > "$work/receipt.json"
bin/judge check --session "$session" --assessment "$work/assessment.json" --run-id "$run" --receipt "$work/receipt.json"
```

Look for `status` equal to `ok` and `match` equal to `success`. The saved answer is under `result.answers`. A changed revision gives `target_mismatch`. Omitting the receipt lets you inspect a run but cannot confirm success.

## Apply a policy to a verified answer

Use the assessment, run ID and receipt from the previous step. `gate` performs the same verification as `check` and requires the receipt. It reads local files without reserving a call or contacting the backend. Use it for a single assessment. The command does not support sets.

The offline adapter always returns 0.5 for this question. The inclusive threshold below gives `pass` and exit code 0.

```sh
cat > "$work/policy.json" <<'JSON'
{"schema":1,"rules":{"urgent":{"type":"noul","pass_min":0.5,"fail_max":0.2}}}
JSON
code=0
bin/judge gate --session "$session" --assessment "$work/assessment.json" \
  --run-id "$run" --receipt "$work/receipt.json" --policy "$work/policy.json" || code=$?
case "$code" in
  0) echo "Passed" ;;
  1) echo "Failed" ;;
  3) echo "Undetermined" ;;
  2) echo "Invalid input or unavailable result" >&2 ;;
  *) echo "Unexpected termination" >&2 ;;
esac
```

Read `verdict` and the per-question `items` in the JSON output. A null verdict means no decision was available. Exit code 1 without this JSON means that judge could not start. Even `gate --help` exits 2 to reserve 0 for a written, flushed pass. You choose the [rules and thresholds](records.md#gate-policy) and are responsible for their suitability. Confidence comes from the model and is uncalibrated. A `pass` is advisory and authorizes no action by itself.

## Build and check a set

The snapshot lists evidence and targets. Each unit asks questions about selected targets. A unit covers only targets of its own kind. This example covers one requirement, change, finding and relation in a single request. Replace the sample descriptions with actual evidence before using the answers.

```sh
cat > "$work/snapshot.json" <<'JSON'
{
  "schema": 1,
  "snapshot_id": "00000000-0000-4000-8000-000000000002",
  "work_id": "00000000-0000-4000-8000-000000000001",
  "purpose": "implementation-return",
  "revision": {"contract": 2, "plan": 2, "stage": 2},
  "policy_version": "r1",
  "mapping_version": "r1",
  "evidence": {
    "original": {"kind": "instruction", "content": "Add timeout; preserve retry."},
    "delta": {"kind": "diff", "content": {"files": ["config.py", "client.py", "test_client.py", "timeout.md"], "text": "new and modified files"}},
    "review": {"kind": "review", "content": "The timeout must be used."},
    "surrounding": {"kind": "code", "content": {"path": "retry.py", "text": "unchanged retry"}}
  },
  "targets": {
    "requirements": {"r": {"evidence_ids": ["original", "delta"], "definition": {"description": "requirements"}}},
    "changes": {"c": {"evidence_ids": ["original", "delta"], "definition": {"description": "changes"}}},
    "findings": {"f": {"evidence_ids": ["review"], "definition": {"description": "findings"}}},
    "relations": {"r": {"evidence_ids": ["original", "delta"], "definition": {"description": "relations"}}}
  }
}
JSON
cat > "$work/units.json" <<'JSON'
{
  "schema": 1,
  "units": [
    {"id":"u0","kind":"requirement","targets":{"requirements":["r"],"changes":["c"],"findings":["f"],"relations":["r"]},"evidence_ids":["delta","original","review"],"dependency_ids":["delta","original","review","surrounding"],"dependencies_complete":true,"questions":{"q0":{"type":"noul","instructions":"Is this consistent?"}}},
    {"id":"u1","kind":"change","targets":{"requirements":["r"],"changes":["c"],"findings":["f"],"relations":["r"]},"evidence_ids":["delta","original","review"],"dependency_ids":["delta","original","review","surrounding"],"dependencies_complete":true,"questions":{"q1":{"type":"noul","instructions":"Is this consistent?"}}},
    {"id":"u2","kind":"finding","targets":{"requirements":["r"],"changes":["c"],"findings":["f"],"relations":["r"]},"evidence_ids":["delta","original","review"],"dependency_ids":["delta","original","review","surrounding"],"dependencies_complete":true,"questions":{"q2":{"type":"noul","instructions":"Is this consistent?"}}},
    {"id":"u3","kind":"relation","targets":{"requirements":["r"],"changes":["c"],"findings":["f"],"relations":["r"]},"evidence_ids":["delta","original","review"],"dependency_ids":["delta","original","review","surrounding"],"dependencies_complete":true,"questions":{"q3":{"type":"noul","instructions":"Is this consistent?"}}}
  ]
}
JSON
bin/judge build-set --session "$session" --snapshot "$work/snapshot.json" --units "$work/units.json" --output-dir "$work/prepared"
```

The new directory contains `set.json`, copies of the inputs and generated assessments. Expect `unit_count` of 4 and `request_count` of 1. Keep this directory for verification.

```sh
manifest="$work/prepared/set.json"
bin/judge assess-set --session "$session" --set "$manifest" > "$work/set-result.json"
set_run=$(python3 -B -c 'import json,sys; print(json.load(sys.stdin)["set_run_id"])' < "$work/set-result.json")
python3 -B -c 'import json,sys; print(json.dumps(json.load(sys.stdin)["receipt"]))' < "$work/set-result.json" > "$work/set-receipt.json"
bin/judge check-set --session "$session" --set "$manifest" --set-run-id "$set_run" --receipt "$work/set-receipt.json"
bin/judge status --session "$session"
```

Check that `execution_complete`, `coverage_complete` and `input_current` are true. Read the answers under `units`. This walkthrough uses five reservations if all calls succeed.

## Resume a partial set

Skip this section for a completed run. For a partial run, use its `set_run_id` and original manifest. If interruption prevented output, find the ID in the corresponding `set-UUID.json` in the session. Inspect the report even when the command exits with code 2.

```sh
bin/judge check-set --session "$session" --set "$manifest" --set-run-id "$set_run"
```

Stop if the reason is `execution_unconfirmed`. For `set_incomplete`, look under `units` and collect every distinct `request_id` whose `match` is `failed`, `unconfirmed` or `dispatched`. Omit successful and unstarted requests. For example, if only `request-0001` failed in the example above, run the following command.

```sh
bin/judge assess-set --session "$session" --set "$manifest" \
  --resume-set-run "$set_run" --reassess-request request-0001 > "$work/resumed.json"
```

For a larger set, repeat `--reassess-request` once for each additional ID. Each retry uses another reservation. Save the new receipt and run `check-set` with it as above.

## Interruptions

On SIGINT, SIGTERM, timeout or error, the CLI asks an active worker to stop. It allows five seconds for cleanup before forcing a stop. The worker stops the command adapter's process group and reaps the adapter. HTTP requests run inside the worker. A service may still charge for a request it already received.

SIGKILL of the CLI can leave the worker running. If the worker dies unexpectedly or the CLI must kill it after the grace period, the adapter may still be running. Without confirmed termination, judge blocks resume and new set runs in that session. Check for outstanding work before starting another session. A process that leaves the adapter group is outside judge's control. See [Records](records.md) for the checks and limits.

Keep the session, prepared set and receipts as long as you need them. When finished, remove the private directories you created. The session lives under its own `judge-task-` directory. The example inputs live under `judge-example-`.
