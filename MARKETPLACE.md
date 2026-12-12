# Release checklist (HACS)

- [x] Site-specific automations moved out; examples in `examples/`. Private data checked; the
      public repository starts from a fresh history.
- [x] README for users: install, options and what each sends, entities, troubleshooting.
- [x] `hacs.json`, manifest version, MIT licence, CI (HACS validation, hassfest, tests).
- [x] CI green on GitHub.
- [x] Repository public; description and topics (`home-assistant`, `hacs`, `cnc`, `makera`).
- [x] Install as a custom repository on a clean HA; first release `v0.3.0` with notes.
- [x] For the HACS default list: a PR adding the repository to the `integration` list in
      `hacs/default`: https://github.com/hacs/default/pull/16278 (opened 2026-12-13, waiting for review).
