# Connecting a backend

Supply a service that accepts the JSON contract below, or write an adapter that translates between that contract and your service. The [offline example](#offline-command-adapter) uses the CLI, which requires Python 3.11+ on Linux or 3.13+ on macOS.

## Configuration

Use `--config FILE`, then `JUDGE_CONFIG`, then `${XDG_CONFIG_HOME:-~/.config}/judge/backends.json` in descending order of priority. Create a regular UTF-8 file of at most 64 KiB owned by you or root. Use mode 0600. Group or other write permissions and symlink files are rejected. Keep the directory trusted.

```json
{
  "local": {"type":"http","url":"http://127.0.0.1:8080/judge","model":"example-model","timeout":30},
  "hosted": {"type":"http","url":"https://judge.example.com/v1/ask","model":"example-model","apiKeyEnv":"EXAMPLE_API_KEY"},
  "custom": {"type":"command","command":["/opt/example/judge-adapter"],"model":"example-model"}
}
```

Each entry needs a unique printable name, a transport `type` and a nonblank `model` string. Names cannot start with a hyphen. Unknown fields and duplicate keys are errors. Both types accept a numeric `timeout` in seconds, greater than zero and at most 45, default 5. This leaves time for cleanup within the worker's 60-second window between results. Optional `longContext` is a boolean, default false. It raises the input token ceiling for [large requests](records.md#limits).

Use `--backend NAME` or `JUDGE_BACKEND` to select an entry. Without either, a single entry selects itself. With multiple entries judge lists the names and stops. Sessions retain the [original backend identity](records.md#session-files). Every invocation reads the configuration again. The worker receives a checked copy of the selected entry.

### HTTP

Set `url` to an absolute HTTPS URL. Plain HTTP is limited to `localhost`, IPv4 loopback addresses and `[::1]`. Omit user information, queries and fragments. judge sends a JSON POST with `Content-Type: application/json`. Proxies and redirects are disabled.

For bearer authentication, set `apiKeyEnv` to an environment variable name such as `EXAMPLE_API_KEY`. Keep the value out of files, arguments and requests. judge reads it from the environment and sends it in the `Authorization: Bearer` header. Only the selected key enters the HTTP worker environment alongside the configuration snapshot. The name `_JUDGE_WORKER_CONFIG` is reserved.

### Command

Set `command` to an array of strings starting with an absolute executable path. Each remaining string is a literal argument. judge invokes the executable directly without a shell. It writes one UTF-8 JSON document to stdin and closes the pipe. Read through EOF, write exactly one UTF-8 JSON document to stdout and exit zero. Line breaks within the document are fine. stderr is discarded. judge stops the process group after execution or timeout.

The command worker inherits your environment so adapters can use their own credentials. The internal snapshot variable is removed before launching the adapter. Trust the executable with all inherited secrets. Never put credentials in arguments, configuration or replies.

`bin/judge auth-check` reports `present` for a nonempty configured variable, `missing` for an unset or empty one and `not_required` for commands or HTTP without a configured key. It makes no connection and runs no adapter.

## Request and reply

Both transports receive the same object. judge adds the configured model and encodes structured state as compact, sorted JSON text. The wire request limit is 256 KiB.

```json
{"model":"offline","state":"Checkout fails.","questions":{"urgent":{"type":"noul","instructions":"Is this urgent?"}}}
```

Return the exact model and one answer per question ID. The reply limit is 64 KiB. Use unique JSON keys and finite numbers.

```json
{"model":"offline","answers":{"urgent":{"type":"noul","noul":0.5}},"usage":{"input_tokens":0,"output_tokens":0}}
```

Each answer repeats its type. A `noul` gives a probability. A `choice` names a criterion. A `score` gives a zero-based rating and a `legend` mapping string indices to descriptions. Choice and score also require confidence and probabilities for all options. See [validation rules](records.md#inputs-and-answers) and a [three-type example](../tests/fixtures/questions.json). Usage counts are nonnegative integers up to 65,536 each unless the larger input limit applies.

## Failures

The CLI exits 2 for unavailable results. Inspect the JSON `reason` and local diagnostics on stderr. Failures after reservation spend a call. Missing usage stays unknown.

| Reason | Meaning |
| --- | --- |
| `input_invalid` | Invalid configuration, selection or input |
| `backend_changed` | The session entry is missing or its settings changed |
| `auth_unavailable` | Required bearer value missing or unusable |
| `transport_unavailable` | The command could not start or transport setup failed |
| `provider_failed` | HTTP or connection failure, or nonzero command exit. A command cannot select the reason through its output. |
| `timeout` | Transport time expired |
| `response_invalid`, `model_mismatch` | Oversized or invalid reply, or a different model |
| `secret_echo` | The HTTP reply echoed the bearer value |
| `worker_unavailable` | Worker output or termination could not be confirmed |

## Offline command adapter

The complete [example executable](../examples/echo-adapter) ignores state and returns fixed answers. It always selects the first option in wire order, scores zero and assigns probability 0.5 to a yes/no question. Run it directly from the repository root.

```sh
printf '%s\n' '{"model":"offline","state":"Checkout fails.","questions":{"urgent":{"type":"noul","instructions":"Is this urgent?"}}}' | examples/echo-adapter
```

The [quick start](../README.md#quick-start) writes a temporary configuration using its absolute path. The [CLI walkthrough](usage.md) also verifies receipts.
