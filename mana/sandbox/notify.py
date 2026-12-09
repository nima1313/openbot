#!/usr/bin/env python3
import sys
try:
    from env import get_user_id
    from notification import notify_user
    notify_user(sys.argv[2], level="info", title=sys.argv[1], url=f"https://www.mana.space/home/{get_user_id()}/apps/manabot")
except Exception as exc:
    print("notify failed:", exc, file=sys.stderr)
