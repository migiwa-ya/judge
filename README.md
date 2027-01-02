# judge

[Japanese](README.ja.md)

judge asks an AI model typed questions and saves the requests and answers in a private directory. A Python program or shell script can later check which input produced a saved answer, and apply your pass and fail rules to it, without calling the model again.

## When to use judge

Use judge when you need to keep a decision with the material you submitted. For example, a support tool could ask which team should handle a ticket, how severe the impact is and how likely it is that the ticket is urgent.

- A **choice** selects a named option.
- A **score** rates the input on an ordered scale starting at zero.
- A **noul** estimates the probability that a statement is true, from 0 to 1.

Use `ask` for a quick answer. Use `assess` when you need a receipt. A set lets you check whether the answers cover every target you listed.

Use [`gate`](docs/usage.md#apply-a-policy-to-a-verified-answer) to turn a saved assessment into `pass`, `fail` or `undetermined`. It checks the receipt, applies the rules and thresholds you wrote and returns an exit code for each verdict. Model-reported confidence is uncalibrated, and `pass` alone authorizes no action.

## Protections and limits

- judge records a reservation before sending a request. Failed attempts can use up the session budget. A new session allows 500 calls over 24 hours.
- A successful check ties the saved answer to the submitted model input, work ID, purpose and revision. Keep the receipt separately and retain the session files.
- Checks rely on local files and unsigned hashes. Anyone who can replace both the records and your receipt can fabricate a match. A match cannot establish who answered, whether the answer is correct or whether the evidence was complete.
- Answers are advisory. You decide what to do with them. Send only data the backend may receive. Calls can incur charges.
- If judge cannot confirm that a worker stopped, it blocks set retries. A service may charge for a request sent before interruption.

## Requirements

The CLI requires Python 3.11+ on Linux or 3.13+ on macOS. Without `os.waitid` it stops with `python_unsupported` before creating files. The embedded library works with Python 3.11+ on both systems. judge uses only the Python standard library. For real evaluations, supply an HTTP service or command adapter and a [backend configuration file](docs/backends.md).

## Quick start

Run these commands offline from the repository root. The [example adapter](examples/echo-adapter) returns fixed answers without evaluating the input.

```sh
umask 077
work=$(python3 -B -c 'import os,tempfile; print(os.path.realpath(tempfile.mkdtemp(prefix="judge-example-")))')
export JUDGE_CONFIG="$work/backends.json"
export JUDGE_BACKEND=demo
python3 -B -c 'import json,pathlib; print(json.dumps({"demo":{"type":"command","command":[str(pathlib.Path("examples/echo-adapter").resolve())],"model":"offline"}}))' > "$JUDGE_CONFIG"
bin/judge auth-check
session=$(bin/judge start | python3 -B -c 'import json,sys; print(json.load(sys.stdin)["session"])')
bin/judge status --session "$session"
```

Expect `auth` to be `not_required` and `reserved` to be zero. The authentication check makes no connection. Send a question to the example adapter.

```sh
printf '%s\n' '{"state":"All checkouts fail.","questions":{"urgent":{"type":"noul","instructions":"Is this urgent?"}}}' |
  bin/judge ask --session "$session"
```

Expect `answers.urgent.noul` to be `0.5`. Follow the [CLI guide](docs/usage.md) to save and verify receipts.

## Repository layout

| Path | Contents |
| --- | --- |
| [bin/judge](bin/judge) | CLI entry point |
| [judge/](judge/) | Python library, CLI and worker |
| [judge/cli_backends/](judge/cli_backends/) | Backend configuration and selection |
| [examples/](examples/) | Offline adapter with fixed answers |
| [docs/](docs/) | Guides and reference |
| [tests/](tests/) | Offline tests and fixtures |

## Documentation

- [Architecture](docs/architecture.md) · [Tested environments](docs/development.md#tested-environments)
- [CLI guide](docs/usage.md) · [Backends](docs/backends.md)
- [Embedding in Python](docs/embedding.md) · [Records and verification](docs/records.md)
- [Development and tests](docs/development.md) · [Report a vulnerability privately](SECURITY.md)

## License

[Apache-2.0](LICENSE) · [NOTICE](NOTICE)
