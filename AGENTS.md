# tgcli — agent rules

Run `./scripts/gate.sh` to verify all checks (ruff, check-bans, check-comments, ty, pytest).

1. **The live account is real.** Keep `TGCLI_READONLY=1`. Run Telegram writes (`send`, `edit`, `delete`, `clone` writes, `tg run --write`, `login`) only when the owner explicitly asked in this session, with `TGCLI_READONLY=0`. Never open `.session` files with bare `python3`.
2. **Test at the CLI seam** (`main(argv)` + `FakeClient`). Bug fixes start with a test that fails on `main`.
3. **Ask the owner first** before adding new user-facing behavior, a new dependency, or a new subsystem.
4. **Git & Language:** branch `claude/<topic>`, one change per PR to `main`, never push to `main`, enable squash auto-merge, `Breaking:` PR title if removing/renaming a JSON field or flag, release only when asked. Talk to the owner in Russian; code, docs, commits, and CLI output in English.
