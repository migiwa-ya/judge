# Records and verification

## Inputs and answers

Use UTF-8 JSON with unique keys and finite numbers. A request has exactly two fields. `state` is text, an object or an array. `questions` maps 1 to 16 nonblank IDs to questions. Each question contains a `type`, nonblank `instructions` and, when needed, `criteria`.

| Type | Criteria | Answer |
| --- | --- | --- |
| `choice` | Map of 2 to 255 names to descriptions | One of the names |
| `score` | List of 2 to 10 descriptions, lowest first | Number from zero to the last index, possibly fractional |
| `noul` | Optional map with descriptions for `true` and `false` | Probability of true from 0 to 1 |

A response has the selected `model`, `answers` for exactly those IDs and `usage` with integer `input_tokens` and `output_tokens`. Each answer includes its type and a value under the type name. Choice and score include `confidence` and `probabilities` from 0 to 1. Probabilities cover every name or stringified index and must have a positive sum within `min(0.005 × option count, 0.1)` of 1. The score `legend` maps indices to the original descriptions. See the [fixture](../tests/fixtures/questions.json).

An assessment adds context for verification. It has exactly `schema` (1), `work_id` (canonical lowercase UUID), `purpose` (matches `[a-z0-9][a-z0-9-]{0,63}`), `revision` and `request`. Revision has `contract`, `plan` and `stage`, each a positive integer or null.

## Gate policy

Supply a UTF-8 JSON object with unique keys, integer `schema` 1 and a `rules` object. Include exactly one rule for every question ID with the same type. Unknown fields are errors. The file and its compact encoding each have a 256 KiB limit.

```json
{
  "schema": 1,
  "rules": {
    "urgent": {"type":"noul","pass_min":0.8,"fail_max":0.3},
    "support": {"type":"choice","pass":["full"],"fail":["contradict"],"min_confidence":0.6},
    "quality": {"type":"score","pass_min":2,"fail_max":1,"min_confidence":0.6}
  }
}
```

- For `noul` and `score`, require `pass_min`. Optional `fail_max` must be strictly lower. Use finite values in the question's range. Values at or above `pass_min` pass. Values at or below `fail_max` fail.
- For `choice`, require `pass` and optionally supply `fail`. Each list must contain one or more distinct option names from the question. The lists must be disjoint.
- Only `choice` and `score` accept `min_confidence`, a finite number from 0 to 1. Confidence below it gives `undetermined` even for a failing value. Equality meets the minimum.

After the confidence check, apply the fail condition, then the pass condition. An unmatched answer is `undetermined`. Any failure makes the overall verdict `fail`. Otherwise any undetermined item gives `undetermined`. All items must pass for `pass`.

A completed decision has `status=ok` for all three verdicts. Each item includes `value`, `verdict`, a reason (`low_confidence`, `fail_condition`, `pass_condition` or `no_match`) and confidence where available. `policy_sha256` identifies the policy by its compact, key-sorted UTF-8 JSON encoding. The receipt covers the assessment independently of the policy. An invalid policy gives `policy_invalid` and a null verdict.

## Session files

Session directories must be owned by the current user with mode 0700. Paths may not traverse symlinks or contain `..`. A Git marker in the directory or an ancestor blocks use, except for an empty real `.git` directory. Files must be regular, singly linked and owned by the user. They have mode 0600 except for `config.json` at 0400.

| File | Purpose |
| --- | --- |
| `config.json` | Backend name, model, endpoint, settings digest, maximum calls and Unix deadline |
| `journal.jsonl` | Config digest, then sequential reservations with request digests and assessment binding references |
| `records.lock` | Coordinates access to the session records |
| `call-NNNNNN.*.json` | Wire request, assessment binding if applicable, and result when saved. A rejected response may also have a raw file. |
| `invocation-*.json` | Start and finish information for a command or individual batch item |
| `set-UUID.json` | Set definition, dispatches, termination state and attempts per request |

The CLI stores an HTTP URL or `command:` followed by the SHA-256 digest of the encoded argument array. It hashes the effective backend settings, including defaults, without reading key values. Changing that entry or removing its name yields `backend_changed`. Restore the original settings to inspect this session. Key rotation and moving the configuration file do not change the identity. Authenticated HTTP replies never produce raw files.

Keep the whole directory intact, including locks. judge saves the request and reservation before dispatch. It does not refund a failed call. A missing usage count is unknown. `status` reports reservations, successes, unknown usage and incomplete invocations. It does not verify an assessment.

## What a check establishes

judge encodes JSON with sorted keys, compact separators and UTF-8. Structured state becomes JSON text. Verification compares the resulting wire request and binding. Input whitespace and object key order need not be identical. Text inside strings matters. The binding includes work ID, purpose, revision, backend, model, run ID and request digest. Set members also bind the request to the set, snapshot, units, questions and dependencies.

A single receipt contains `schema`, `run_id` and the SHA-256 digest `invocation_sha256`. For each reserved assessment the finished invocation includes `binding_sha256`, the SHA-256 digest of the exact saved binding bytes. This covers the input, work ID, purpose, revision and any set membership. A check validates the ledger, saved request, binding, result, invocation and receipt. Only `match=success` returns a verified answer. A completed invocation can record failure. A supplied receipt is checked even for a failed evaluation. Missing evidence, a changed target and an unfinished run can give `reference_unavailable`, `target_mismatch` and `incomplete`. Without a receipt, an otherwise successful run reports `completion_unconfirmed`. Checking never calls the model or reissues a receipt.

An [embedded proof](embedding.md) identifies the session, run, optional set run and purpose. It includes SHA-256 digests of the request, binding and validated response. Neither proofs nor receipts have signatures. Protect the receipt independently. The checks assume trusted code and storage. They cannot authenticate a provider, establish truth or authorize an action.

## Set verification

The [example](usage.md) shows both source documents. Unit, evidence, target and question IDs use up to 128 ASCII letters, digits, dots, underscores or hyphens and begin with a letter or digit. Question IDs are unique across the set. Every target needs a unit of its corresponding kind. Each unit must include all evidence cited by its selected targets. Only selected evidence goes to the model. Dependencies must include that evidence and can include surrounding material. Units with the same selected state can share a request.

The builder scans strings for common secret patterns and checks path fields such as `files`. It never opens paths mentioned in evidence. These checks cannot catch all secrets. Review data before sending or saving it.

A set receipt contains `schema`, `set_run_id` and `set_sha256`, the digest of the saved run record. This record includes the definition and the receipts that bind each successful member to its input. Verification rebuilds the prepared set from its stored sources, compares artifacts and checks each attempt and reused result. Completion requires verified coverage, confirmed worker termination and a matching receipt. `input_current` concerns the prepared files. judge cannot detect changes in an external working tree or targets omitted from the snapshot.

For explicit reuse, `units.json` can include a `reuse_selectors` map keyed by unit ID. Each entry names a source `set_run_id`, `request_id`, `unit_id`, `run_id` and single-run `receipt`. Select all units of the same successful source request in this session. The backend, assessment, unit definitions and dependencies must match. Incomplete dependency declarations also require an identical snapshot. Reused usage is reported separately.

## Limits

| Item | Limit |
| --- | --- |
| CLI or embedded session | 500 reservations over 24 hours |
| Request and encoded wire | 256 KiB each |
| Assessment and internal assessment message | 288 KiB and 320 KiB |
| CLI transport response | 64 KiB |
| Batch | 1,000 lines and 65,537,000 bytes total |
| Receipt file supplied to CLI | 1 KiB |
| Set | 1,024 units, 16 MiB combined encoded sources, 1 MiB manifest |
| Run history per set | 16 MiB |

Token counts range from zero to 65,536 each. Enabling `longContext` allows up to 262,144 input tokens when the UTF-8 state plus one encoded question including its ID exceeds 32 KiB, or the state plus all encoded questions exceeds 64 KiB. These checks use decoded state before the outer JSON escapes it.
