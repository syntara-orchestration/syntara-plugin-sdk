# Contributing

Contributions to the Syntara Plugin SDK should follow the repository guidance in
[AGENTS.md](AGENTS.md) and the [developer guide](docs/developer-guide.md).

Before submitting a change, run the relevant tests and the full local quality
check when practical:

```sh
make install
make test
make check
```

Do not include secrets, generated build output, or private infrastructure details
in commits. Contract and container ABI changes must follow the procedure in the
developer guide and include the affected fixtures, generated bindings, tests,
and documentation.
