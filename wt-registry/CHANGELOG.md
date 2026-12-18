# Changelog

## v0.4.0 — 2026-12-17

- Add opt-in validation of bound task arguments through ValidatePartial and the registry CLI. ([#321](https://github.com/wildlife-dynamics/wt/pull/321))
- Preserve declared argument constraints and return safe validation diagnostics. ([#321](https://github.com/wildlife-dynamics/wt/pull/321))

## v0.3.1 — 2026-11-04

- Fix: `Field(default=...)` values surfaced into a task's JSON schema are now serialised the way pydantic would serialise them, so defaults like a list of models produce valid JSON instead of live instances ([#284](https://github.com/wildlife-dynamics/wt/pull/284))

## v0.3.0 — 2026-11-03

- Registry entries now report whether each task's return type declares a resolvable cache codec. A bad declaration is recorded in `cache_declaration_error` instead of failing registry output ([#275](https://github.com/wildlife-dynamics/wt/pull/275))
- Raise the `wt-contracts` floor to `>=0.3.0`

## v0.2.2 — 2026-05-13

- Standardize ruff lint config to enforce type annotations and Google-style docstrings; convert docstrings and example scripts accordingly ([#155](https://github.com/wildlife-dynamics/wt/pull/155))

## v0.2.1 — 2026-04-14

- Fix `SurfacesDescriptionSchema` to serialize `BaseModel` default values via `.model_dump()` instead of storing the raw model instance in the JSON schema

## v0.2.0 — 2026-03-13

- Add `auto_discover()` for entry-point-based task module discovery ([#60](https://github.com/wildlife-dynamics/wt/pull/60))
- CLI now auto-discovers task modules via `wt_registry` entry points before processing explicit `--package` args ([#60](https://github.com/wildlife-dynamics/wt/pull/60))

## v0.1.0 — 2026-03-05

- Initial release
