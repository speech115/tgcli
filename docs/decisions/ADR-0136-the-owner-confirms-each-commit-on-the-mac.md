# ADR-0136: The owner confirms each commit on the Mac

Status: Accepted

## Context

An agent runs `--preview` and then `--commit` in its own shell. On the
owner's Mac a message went out without the owner seeing anything: the
preview was the only gate, and the agent answered it for itself. On
4 December 2026 the owner asked for a native dialog before every commit.

## Decision

- Every handshake commit (`send`, `edit`, `delete`, `forward`, `clone init`)
  on a Mac with `osascript` first shows a native alert with the action,
  chat, account and text. Only a click on its button (Send, Edit, Delete,
  Forward, Create) runs the commit. Cancel is the default button and the
  Escape key. No answer in 110 s, or an alert that cannot be shown (no GUI
  session over SSH), declines as well. A decline exits 2: nothing reaches
  Telegram, no audit row is written, and the preview stays until its TTL.
- The gate runs in `cli._execute_network`, once the config and account are
  known and before the before-audit and the session. Commits through
  `tg-serve` are asked too, and a commit waiting for the owner holds no
  session.
- The alert is rendered from the stored preview only (`commit_prompt`);
  arguments beside `--commit` are already a usage error. Names and texts
  are neutralized as in `tgcli.mcp.untrusted` and cut at 600 characters or
  12 lines (names at 80), and the alert says how much was cut. The script
  reaches `osascript` on stdin, never argv, with every string escaped as an
  AppleScript literal.
- The wait is not counted against `--timeout` (`deadline.paused`). Under
  the 60 s default the alarm would otherwise close the alert and turn an
  unanswered dialog into exit 1, which agents are told to rerun. 110 s keeps
  a commit inside the default 2-minute tool timeout of Claude Code.
- The off switch is `[commit] dialog = false` in the owner's config, not an
  environment variable or flag an agent could add to the same command.
  `TGCLI_CONFIG` still points tgcli at another config file, so an agent that
  forges a whole config can skip the dialog, as it could edit the owner's
  config. The dialog stops a hasty agent, not a hostile one that has the
  owner's shell.
- Linux and Android, including `tg-serve` on the phone, show nothing and
  behave as before; the phone's MCP connector asks in its own form.
- The owner's own chat is named Saved Messages in the alert and in a
  preview's `to.name`, not by the owner's first name. Edit and delete
  previews store the chat's name for the alert.
- Not covered: `tg run --write` and `clone sync`, which make no preview.

## Consequences

An unattended commit on a Mac now ends in exit 2 after 110 s unless the
owner turns the dialog off. In the owner's audit log the last commit by a
session role (`job`) was on 26 October 2026, and none of the 45 commits
since 1 November used a role. No launchd job or crontab entry runs
`--commit`; the one that writes uses `tg run --write` and is not affected.
A scheduled agent on the primary session would leave the same audit rows,
so one is not ruled out.

Tests run as on Linux unless they opt in (`no_native_dialogs` in
`tests/conftest.py`); the dialog tests fake `osascript` at `subprocess.run`.
