# Contributing to claimd

Thanks for helping improve claimd. This project is intentionally small and
dependency-free, so contributions should stay focused and easy to audit.

## Requirements

- **Python 3.11+** is required.
- **Runtime code must remain standard-library-only.** Do not add third-party
  runtime dependencies. `pyproject.toml` declares no runtime `dependencies`,
  and that must not change.
- External integration is limited to host CLIs: `git`, `gh` (authenticated via
  `gh auth login`), and `claude`. Do not introduce other external services or
  libraries.

## Running the tests

Run the complete suite locally:

```bash
python -m unittest discover -s tests -v
```

Tests use temporary directories and local bare Git repositories. They must not
touch real GitHub Issues/PRs, the network, or invoke a model. Please keep new
tests hermetic in the same way, and prefer `unittest` over third-party test
frameworks.

## Optional editable-install smoke check

To verify packaging and the CLI entry point:

```bash
python -m pip install -e .
claimd --help
```

## Guidelines

- Keep changes minimal and scoped; avoid unrelated refactors.
- Match the existing style and standard-library usage.
- Run the full test suite before opening a pull request.
- Describe the behavior change and the tests that cover it in your PR.

## License

By contributing, you agree that your contributions are licensed under the MIT
License (see [LICENSE](./LICENSE)).
