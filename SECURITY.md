# Security policy

## Report a vulnerability

Report vulnerabilities privately. Do not open a public issue.

1. Open the **Security** tab of this repository on GitHub.
2. Select **Report a vulnerability** and describe the problem.

Include the affected commit, the operating system, the steps to reproduce the problem and its impact. Never include real keys or tokens. If a key may have leaked, revoke it first.

## Supported version

Security fixes go into the latest `main` branch only.

## Scope

See [Protections and limits](README.md#protections-and-limits) for how judge verifies saved answers. Anyone who controls the account or the host can replace the records and receipts.

Treat [backend configuration](docs/backends.md) as executable code. Use trusted files and directories. A command adapter runs with your account privileges and inherits your environment, including credentials. Only run commands you trust with those values and with the input. HTTP workers receive only the selected credential and checked settings. Keep secrets out of URLs, configuration, command arguments and inputs. Session data can contain sensitive requests, answers and rejected responses. Protect it separately from receipts.
