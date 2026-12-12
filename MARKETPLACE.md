# Release checklist (HACS)

- [x] Site-specific automations moved out; examples in `examples/`. Private data checked; the
      public repository starts from a fresh history.
- [x] README for users: install, options and what each sends, entities, troubleshooting.
- [x] `hacs.json`, manifest version, MIT licence, CI (HACS validation, hassfest, tests).
- [ ] CI green on GitHub.
- [ ] Repository public; description and topics (`home-assistant`, `hacs`, `cnc`, `makera`).
- [ ] Install as a custom repository on a clean HA; first release `v0.3.0` with notes.
- [ ] For the HACS default list: a PR adding the repository to the `integration` list in
      `hacs/default` (needs a release and a public repository).
