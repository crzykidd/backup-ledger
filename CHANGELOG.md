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

- Design: extensible agent (source primitives, recipes, `command` source), skip-unchanged
  removed (every run uploads; the week's first bundle goes to both the run and weekly
  buckets), server slimmed (no `log_tail`, accounts deferred behind forward-auth,
  self-registering jobs, operator-minted report tokens), key-provisioning helper planned.
