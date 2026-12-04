# ADR-0136: The owner approves each commit in the agent's permission prompt

Status: Accepted

## Context

An agent runs `--preview` and then `--commit` in its own shell. On the
owner's Mac a message went out without the owner seeing anything: the
preview was the only gate, and the agent answered it for itself. On
4 December 2026 the owner asked to approve every commit and to see what it
writes.

A first version showed a native macOS alert before each commit. The owner
tried it and rejected it: the approval belongs in the chat with the agent,
next to the request, not in a window outside it. It also needed a config off
switch, paused the `--timeout` clock, and covered only the Mac.

## Decision

- The approval is the agent host's own permission prompt. For Claude Code,
  `tg hook claude-code` is a `PreToolUse` hook on Bash. When a command runs
  `tg ... send|edit|delete|forward|clone init --commit ID`, the hook answers
  `ask`, with the stored preview rendered as the reason: action, chat,
  account and text (`commit_prompt`). Claude Code then shows its Allow/Deny
  prompt, in auto mode too, where an `ask` goes to the owner instead of the
  classifier.
- The text comes from the stored preview only, never from the commit's
  argv. Names and texts are neutralized as in `tgcli.mcp.untrusted` and cut
  at 600 characters or 12 lines (names at 80); the prompt says how much was
  cut. An account alias appears only as tg resolves it from the config.
- The hook fails toward asking. A commit whose preview cannot be shown (a
  shell variable or substitution for its id, `TGCLI_*` set from shell
  expressions, an unknown, expired or mismatched preview, a command tg's
  parser rejects, an error in the hook) is still asked, with the reason. It
  never answers allow or deny, so the owner's own permission rules still
  apply. Any other command gets no answer.
- It reads the command as a shell would split it: `tg` in command position
  after assignments, shell keywords and launchers (`env`, `uv run`,
  `timeout`, `xargs` and others), in chains, subshells, `$(...)`,
  backticks, here-documents fed to a shell, `sh -c` and `eval`. It parses
  the `tg` arguments with tg's own parser and honours `TGCLI_STATE_DIR`,
  `TGCLI_CONFIG` and `TGCLI_ACCOUNT` typed before `tg`.
- `tg` answers `tg hook claude-code` before its parser (`keep.entrypoint`):
  a command without `--commit` costs a stdin read, about 45 ms in all, and
  no journal row. The hook opens no session, imports no Telethon, writes no
  state and always exits 0.
- The tgcli plugin installs the hook through a script that starts `tg` only
  for commands containing `--commit` and asks without a preview when `tg`
  is missing or older than the plugin. Without the plugin the owner adds the
  same command to `~/.claude/settings.json`.
- Commits behave as before on every platform: no dialog, no config key, the
  same exit codes and deadline.
- The owner's own chat is named Saved Messages in previews and the prompt.
  Edit and delete previews store the chat's name, and `clone init` previews
  the number of chats it creates.

## Consequences

The gate is as strong as the hook's reading of a shell command. It stops a
hasty agent, not a hostile one: a commit hidden in a script file, a function
defined in an earlier command, `ssh`, `python -c`, a non-Bash tool, or a
`--commit` assembled by shell quoting is not seen. SKILL.md tells agents to
run each commit as its own Bash call with the literal preview id.

Hosts without the hook (Codex, Antigravity, the phone's MCP connector) keep
the chat rule: show the preview and commit only after the owner approves.
`tg run --write` and `clone sync`, which make no preview, are not covered.
