# Contributing to tgcli

Thanks for helping. tgcli signs in as a real Telegram account, so changes are
small, tested, and reviewed one at a time.

## Before you start

- **Bugs:** open an issue with the [bug form](https://github.com/speech115/tgcli/issues/new?template=bug_report.yml).
  Include `tg --version` and the exact command. Never paste session files,
  `api_id` / `api_hash`, phone numbers or real message text.
- **New features:** open a [feature request](https://github.com/speech115/tgcli/issues/new?template=feature_request.yml)
  first. New user-facing behavior, dependencies and subsystems are agreed
  before any code.
- **Security problems:** report privately, as [SECURITY.md](SECURITY.md) explains.
- **Questions:** use [Discussions](https://github.com/speech115/tgcli/discussions).

## Development

```sh
git clone https://github.com/speech115/tgcli && cd tgcli
uv sync
./scripts/gate.sh          # ruff, project checks, ty, pytest
./scripts/gate.sh --static # the fast checks only
```

The rules every change follows are in [AGENTS.md](AGENTS.md). In short:

- Keep `TGCLI_READONLY=1` while developing. Tests never touch a live account.
- Test at the CLI seam: `main(argv)` with `FakeClient`. A bug fix starts with a
  test that fails on `main`.
- One change per pull request to `main`, from a branch. Prefix the title with
  `Breaking:` when a JSON field or flag is removed or renamed.
- Code, docs, commit messages and CLI output are in English.

By contributing you agree that your work is released under the [MIT License](LICENSE)
and that you follow the [Code of Conduct](CODE_OF_CONDUCT.md).
