# Embed judge in Python

The embedded package supports Python 3.11+ on Linux and macOS without `os.waitid`.

The files named in [embed.json](../judge/embed.json) form a self-contained package. Load them from a judge checkout, or copy them from `judge/` into one package directory, keeping their names. The package works under a different prefix and needs neither the CLI nor a provider module. The [copy test](../tests/test_package.py) runs it in a fresh interpreter.

Subclass `judge.backends.QuestionFormat` and supply `NAME`, `MODEL` and `ENDPOINT`. Keep all three stable for the session. Embedded callers provide their own transport and do not read CLI configuration. Set `LONG_CONTEXT = True` directly on the subclass to opt into the [larger input limit](records.md#limits).

## Offline example

Run this from the repository root. The sender returns a fixed probability and never connects to a service. This example uses a temporary directory and discards the records after verification.

```python
import tempfile
import uuid
from pathlib import Path
from judge import Session, proof
from judge.backends import QuestionFormat

class Example(QuestionFormat):
    NAME = "example"
    MODEL = "offline"
    ENDPOINT = "example:local"

sent = []

def send(session_id, binding, wire):
    response = {
        "model": wire["model"],
        "answers": {q: {"type": "noul", "noul": 0.75} for q in wire["questions"]},
        "usage": {"input_tokens": 1, "output_tokens": 1},
    }
    sent.append(proof(session_id, binding, response))
    return response

assessment = {
    "schema": 1, "work_id": str(uuid.uuid4()), "purpose": "triage",
    "revision": {"contract": 1, "plan": None, "stage": None},
    "request": {"state": "Checkout fails.", "questions": {
        "urgent": {"type": "noul", "instructions": "Is this urgent?"}}},
}

with tempfile.TemporaryDirectory(prefix="judge-example-") as directory:
    api = Session(Path(directory).resolve(), Example, send)
    path = api.start()["session"]
    result = api.assess(path, assessment)
    checked = api.check(path, result["run_id"], assessment, result["receipt"])
    assert checked["status"] == "ok" and checked["proof"] == sent[0]
    print(checked["result"]["answers"]["urgent"]["noul"])
```

Expect `0.75`. In an application, check each status before using its result and handle exceptions from invalid inputs and filesystem operations.

## Storage and sender

Use an owner-only root directory outside Git. Its parent must exist. Each start creates a UUID directory. Pass the returned path to `status`, `assess` and `check`. The assessment may be a dictionary or JSON bytes. Supply a unique canonical UUID as `run_id` to `assess` if the caller needs to allocate it. To load a private file under the root, use `api.read_input(path, role)` with role `assessment`, `receipt` or `policy`.

The synchronous sender receives the session directory name, saved binding and wire dictionary after the reservation is durable. Enforce timeouts in your sender. Return the model, answers and usage in the [validated format](records.md). A raised `TimeoutError` reports `timeout`. A failed send still consumes the reservation.

`proof(session_id, binding, response)` uses the validated response fields. Extra provider fields can change its digest, so normalize the response before computing your own proof. Compare it with the proof from a successful check.

## Sets

`Session` exposes its `judge.session.EmbeddedCore` as `api.core`. It holds a one-backend registry, the set root and the embedded limits. To validate and expand inputs in memory, call `judge.sets.prepare(api.core, snapshot, units)`. It returns the definition and generated file contents.

1. Create `sets` and a work directory inside it under the private root, both with mode 0700. The `set_directory` constructor argument can change the name `sets`.
2. Call `api.build_set(snapshot, units, output_dir)` with a new directory directly under the work directory. Use the returned `set` path as the manifest.
3. Call `api.assess_set(path, manifest)`. Keep the returned `set_run_id` and `receipt`. Embedded execution sends one request at a time. The optional arguments `resume_set_run` and `reassess_requests` follow the [CLI rules](usage.md).
4. Call `api.check_set(path, manifest, set_run_id, receipt)`. On success inspect `units` and `proofs`. Keep the prepared files and any source sets used for reuse.

## Apply a policy

For the single assessment above, call `api.gate(path, result["run_id"], assessment, result["receipt"], policy)` while the session exists. Supply a [policy](records.md#gate-policy) as a dictionary or UTF-8 JSON bytes. The method checks the receipt and returns the same report as the CLI. Inspect `status` before using `verdict`. A pass is advisory.

For a set, use the original unit definitions and answers from a successful `check_set`. This example applies a separate caller-supplied policy to each unit. The host decides how to combine the results.

```python
from judge.gate import validate_policy, apply_policy

checked = api.check_set(path, manifest, set_run_id, receipt)
if checked["status"] == "ok":
    for unit in units["units"]:
        uid = unit["id"]
        policy = validate_policy(policies[uid], unit["questions"])
        verdict, items = apply_policy(policy, checked["units"][uid]["answers"])
        print(uid, verdict, items)
```

Both functions run in memory. `validate_policy` raises `ValueError` for an invalid policy. Give `apply_policy` the returned policy and verified answers for those same questions.
