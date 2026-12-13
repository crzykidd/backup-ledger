# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Added

- Planning docs: design (`docs/design.md`), threat model (`docs/threat-model.md`),
  provider recipes (`docs/providers.md`) and the decision log (`docs/decisions.md`).
  No application code yet.

### Changed

- Design: extensible agent (source primitives, recipes, `command` source), server
  slimmed (no `log_tail`, accounts deferred behind forward-auth, self-registering jobs,
  operator-minted report tokens), key-provisioning helper planned.
- Design: skip-unchanged reinstated with server-side verification of unchanged runs and a
  `stale` state; tier ladder (`frequent`/`daily`/`weekly`/`long`, `run` renamed `daily`)
  for sub-daily schedules; interval-scaled jitter and grace, overlap reporting, hourly as
  the finest supported schedule; one sidecar = one job = one schedule.
- Design: defaults confirmed (server auth and report-token issuance deferred to 0.2);
  0.1 scope set: Forgejo on Postgres and MySQL/MariaDB (`forgejo-postgres`,
  `forgejo-mysql`), `mysql` source moved into 0.1, other app recipes deferred to later
  minor releases, a manual restore procedure until the 0.3 `restore` command, and the
  0.1 build running in parallel with the prototype checks behind explicit gates.
