# Release checklist (Marketplace / HACS)

- [x] Site-specific automations moved out; examples in `examples/`. Private data checked; the
      public repository starts from a fresh history.
- [x] README for users: install, options and what each sends, entities, troubleshooting.
- [x] `hacs.json`, manifest version, MIT licence, CI (HACS validation, hassfest, tests).
- [x] CI green on GitHub.
- [x] Repository public; description and topics (`home-assistant`, `hacs`, `cnc`, `makera`).
- [x] Install as a custom repository on a clean HA; first release `v0.3.0` with notes.
- [x] For the catalogue: a PR adding the repository to the `integration` list in
      `hacs/default`: https://github.com/hacs/default/pull/16278 (opened 2026-12-13; the first
      review asked for two changes, made in 0.5.4). Since Home Assistant 2026.11 the built-in Marketplace reads this same list, so
      the one PR covers both the Marketplace and HACS on older versions.
- [x] Manifest `categories` and `connectivity`, which the Marketplace filters on.
