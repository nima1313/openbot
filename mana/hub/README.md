# ManaBot hub

One server that serves several Mana accounts. Each account runs a small helper inside its own Mana
sandbox; the helper connects **out** to the hub, so nothing in Mana has to be reachable from outside.

```
Hub server (/opt/manahub)                         Mana account N (its sandbox)
  hub.py  :8790 (127.0.0.1)   <── HTTPS ───────  mana/helper/mana_helper.py run
    per-account model gateway :8800+N               - mints 30-day Mana passes, renews at <10 days
      (mana/gateway + shim/, reads passes.json)     - pushes Studio session metadata every 5 s
    SQLite: accounts, passes, sessions, work,       - long-polls orders and runs them as the owner
            orders, audit
  manahub CLI  (admin, local only)
  OpenBot agents: one per account, custom provider http://127.0.0.1:<gateway port>/v1
```

## Install on the hub server
1. `sudo mana/hub/install-hub.sh` (Python 3.10+, systemd). Settings: `/opt/manahub/env`
   (`HTTPS_PROXY=` when the server cannot reach `https://server-prod.mana.space` directly).
2. Publish **only** `/api/helper/` over HTTPS through the reverse proxy, for example nginx:
   `location /manabot-hub/api/helper/ { proxy_pass http://127.0.0.1:8790/api/helper/; proxy_read_timeout 90s; }`
   The admin API (`/api/admin/`) must stay local.

## Add a Mana account
1. On the hub: `manahub add <id> --name "<label>"`. It prints the helper token once.
2. In that account's sandbox (a Mana Studio release ships the helper and keeps it running; by hand:)
   `MANA_HUB_TOKEN=<token> python mana_helper.py enroll --hub https://<host>/manabot-hub --account <id>`, then keep
   `python mana_helper.py run` running (supervisord in ManaBot's sandbox).
3. `manahub accounts` shows the helper's last contact, its passes and the account's gateway URL.
4. In OpenBot on the hub: add a custom OpenAI-compatible provider per account with that URL and the key in
   `gateway_key_file`, and give the account's agent that provider.

## Use it (hub agents)
`manahub sessions [acct]`, `manahub messages acct SID`, `manahub send acct SID 'text'`, `manahub stop acct SID`,
`manahub sh acct 'cmd'`, `manahub order acct data.read '{"path":"<uid>/file-system/..."}'`, `manahub audit`.
Set `HUB_ACTOR=<agent name>` so the audit log shows who acted. Orders run with the account owner's rights.

## Limits, by design
- Passes live 30 days at most (Mana's limit). If an account's sandbox stays off longer, its agent stops until the
  helper runs again.
- Chat text is not mirrored; only session metadata and work counters. Read messages on demand.
- Mana data orders only touch the account's own uid; there is no delete order.
- A stolen helper token lets someone queue nothing (orders come only from the admin API) but lets them post fake
  session data for that account (passes must point to Mana's server, so model calls cannot be redirected); rotate with `manahub add <id> --rotate`.
