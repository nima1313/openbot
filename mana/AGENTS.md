# Agent guidance for mana/

- `mana/` belongs to the ManaBot fork. It never exists upstream, so changes here cannot conflict with
  upstream merges. Put Mana-specific code here.
- Keep changes outside `mana/` to the minimum that configuration cannot do. Each extra upstream file
  that we touch can conflict at every release.
- The upstream rules in the root `AGENTS.md` still apply to code outside `mana/`.
- Deployed copies live in the Mana sandbox under `/workspace/manabot` (`bin/`, `gateway/`, `control/`).
  `sandbox/install.sh` copies this folder there.
