# Development

The tests require Git. Run from the repository root with Python 3.11+ on Linux or 3.13+ on macOS. No model or credentials are needed. Without `os.waitid`, CLI tests skip with a reason. Use `-v` to see it.

```sh
python3 -B -m unittest discover -s tests
```

Use a writable temporary directory on a filesystem that permits execution. Set `TMPDIR` to an absolute path outside Git with no symlinks in any component. On macOS, use the physical path, for example `/private/tmp` if writable. A test that adopts orphaned descendants with Linux `prctl` runs only on Linux. Add `-v` to see its skip reason. Tests deliberately exercise invalid records and may print diagnostics.

[CLI tests](../tests/test_judge_cli.py) cover worker dispatch and timeouts. [HTTP tests](../tests/test_judge_core.py) use a fake opener. [Command tests](../tests/test_judge_command.py) use temporary executables. [Configuration tests](../tests/test_judge_config.py) cover the offline adapter and checked worker settings. [Set tests](../tests/test_judge_documented_sample.py) read the examples in the guide. Keep these tests offline. Use the test configuration from `judge_tmpdir` so tests never select personal backends.

When changing shared code, run the [copy test](../tests/test_package.py) as part of the suite. Keep [embed.json](../judge/embed.json) self-contained. Changes to request encoding, response validation or record formats can change which saved answers verify.

## Tested environments

| Environment | Python | Verification |
| --- | --- | --- |
| Ubuntu 26.04 | 3.14 | Test suite run |
| Linux | 3.11 | Test suite run |
| macOS on Apple silicon | 3.13 and 3.14 | Test suite run |
| macOS on Apple silicon | 3.11 | CLI refusal and tests independent of the CLI |
| WSL2 | — | Unverified |
| Real inference services | — | Unverified |
