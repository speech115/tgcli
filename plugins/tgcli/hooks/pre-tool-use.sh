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
  printf '%s\n' '{"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "ask", "permissionDecisionReason": "Похоже на запись в Telegram, но tg не смог её проверить (tg нет или он старше плагина), поэтому текст не показан."}}'
fi
exit 0
