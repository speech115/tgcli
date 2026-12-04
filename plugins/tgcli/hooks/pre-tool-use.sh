#!/bin/sh
input=$(cat)
case $input in
  *--commit*) ;;
  *) exit 0 ;;
esac
PATH="$HOME/.local/bin:$PATH"
if command -v tg >/dev/null 2>&1 &&
  printf '%s\n' "$input" | tg hook claude-code 2>/dev/null; then
  exit 0
fi
if printf '%s' "$input" | grep -Eq '(^|[^[:alnum:]_.-])tg([^[:alnum:]_.-]|$)'; then
  printf '%s\n' '{"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "ask", "permissionDecisionReason": "This looks like a Telegram commit, but tg could not check it (tg is missing or older than its plugin), so it cannot show what it writes."}}'
fi
exit 0
