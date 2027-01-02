# Architecture

```mermaid
flowchart LR
    CLI[CLI] -->|checked settings and requests| Worker[Worker]
    Worker <-->|HTTP| Service[HTTP service]
    Worker <-->|stdin and stdout| Adapter[Command adapter]
    Worker -->|reservations and results| Files[(Private session records)]
    CLI <-->|record and verify| Files
    Host[Embedding host] <-->|Python API| Library[Embedded library]
    Library <-->|host send callback| Host
    Library <-->|record and verify| Files
    CLI <-->|issue and check| Receipts[Receipts kept separately]
    Library <-->|issue and check| Receipts
    Policy[Your policy] --> Gate[Gate]
    CLI -->|verified answers| Gate
    Library -->|verified answers| Gate
    Gate --> Verdict[pass, fail or undetermined]
```

The CLI starts a worker for evaluation. The worker uses one configured transport. A command adapter runs in a separate process group. The embedded library uses the host's sender and starts no processes.

Both paths reserve calls before sending. An assessment receipt covers the finished invocation, including the digest of the saved input binding for a reserved call. A set receipt covers the definition and member receipts. [Verification](records.md) reads local files and makes no service request.

The gate runs inside the CLI or the embedded library. It applies [your policy](records.md#gate-policy) only to answers that passed verification. judge supplies no default rules. Callers own the questions, the thresholds, the document formats and what happens after a verdict.
