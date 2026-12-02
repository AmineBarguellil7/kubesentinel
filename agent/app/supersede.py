"""One-off: mark old Slack incident messages as superseded and remove their buttons.

    python -m app.supersede --note "why" <incident id>:<slack ts> ...
"""

from __future__ import annotations

import argparse
import sys

from .config import load_settings
from .notifier import SlackNotifier
from .slack_blocks import build_superseded_message


def main(argv: list[str], notifier: SlackNotifier) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--note", required=True)
    ap.add_argument("messages", nargs="+")
    args = ap.parse_args(argv)
    failed = 0
    for item in args.messages:
        inc_id, _, ts = item.partition(":")
        try:
            notifier.replace_message(ts, *build_superseded_message(inc_id, args.note))
            print(f"superseded incident={inc_id} ts={ts}")
        except Exception as exc:
            failed += 1
            print(f"FAILED incident={inc_id} ts={ts}: {exc}")
    return 1 if failed else 0


if __name__ == "__main__":
    s = load_settings()
    sys.exit(main(sys.argv[1:], SlackNotifier(s.slack_bot_token, s.slack_channel_id)))
