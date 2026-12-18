# Changelog

## v0.14.0 — 2026-12-17

- Validate opted-in literal task arguments before generating workflow DAGs. ([#321](https://github.com/wildlife-dynamics/wt/pull/321))
- Preserve explicit empty collections in generated asynchronous DAGs. ([#321](https://github.com/wildlife-dynamics/wt/pull/321))
- Document supported compilation entry points and actionable registry errors. ([#321](https://github.com/wildlife-dynamics/wt/pull/321))

## v0.13.0 — 2026-12-15

- Generated sequential DAGs free each task result after its last use, instead of keeping every result in memory until the run ends ([#304](https://github.com/wildlife-dynamics/wt/pull/304))
- The generated dispatch logs a failed run's exception to stderr, so a failed sandbox run leaves a record in its job logs ([#311](https://github.com/wildlife-dynamics/wt/pull/311))
- Generated tasks apply `.with_tracing()` after `.skipif()`, so skipped steps are traced and labelled ([#312](https://github.com/wildlife-dynamics/wt/pull/312))
- The generated `.cli` span records `data_source.providers` and `data_source.earthranger_providers` (connection names and whether each EarthRanger connection uses the warehouse or the API, never connection values) ([#312](https://github.com/wildlife-dynamics/wt/pull/312))
- Raise the default `wt-task` floor to `>=0.4.0` and the `wt-runner` floor to `>=0.4.0`

## v0.12.0 — 2026-12-03

- Add an optional top-level `channels:` list to `spec.yaml`: ordered conda channels (highest priority first) that replace the default channel list. Channels named by requirements or injected dependencies are always kept, so a default left out of the list is demoted to lowest priority, not removed. Task discovery and the compiled `pixi.toml` now use the same channel list, so discovery no longer adds `ecoscope-workflows-custom` or local `file://` channels unless a requirement or `channels:` names them. Specs without `channels:` get the same `pixi.toml` channels as before ([#301](https://github.com/wildlife-dynamics/wt/pull/301))

## v0.11.2 — 2026-11-16

- Raise the bundled default env-injection floor to `wt-runner>=0.3.4`

## v0.11.1 — 2026-11-09

- Cached DAGs now return `materialize(_main(...))` inside `run_scope`, so a run whose final step is a lazy hit still returns the value. Generated packages now require `wt-task>=0.3.0` ([#287](https://github.com/wildlife-dynamics/wt/pull/287))
- Raise the bundled default env-injection floors to `wt-task>=0.3.0` and `wt-runner>=0.3.3`

## v0.11.0 — 2026-11-03

- Add `--with-caching`: each step is wrapped in `.cached()` with a minimal `CacheSpec`, the DAG runs inside `run_scope`, and `cache-report.json` is written beside `result.json`. The result envelope is unchanged. A compile-time cache report lists uncacheable and unservable steps; a codec declaration error fails the compile only under `--with-caching` ([#275](https://github.com/wildlife-dynamics/wt/pull/275))
- Add `wt-compiler compile --from-env`: discovers tasks from the registry installed in the current interpreter instead of solving an ephemeral environment. `--discover-package` imports extra modules for registration. The compiled package is pinned to the installed versions with `==`: the generated CLI refuses to run where they differ, and a version that doesn't satisfy the spec fails the compile before anything is imported ([#276](https://github.com/wildlife-dynamics/wt/pull/276))
- Expose `compile_workflow_from_env`, `discover_tasks_in_process`, `populate_known_tasks_in_process` and `load_default_injections` for callers that run their own build loop. In-process discovery needs the new `hot` extra (`wt-registry>=0.3.0`) ([#276](https://github.com/wildlife-dynamics/wt/pull/276))
- `--from-env --update` bumps `VERSION.yaml` without requiring or writing a `pixi.lock` ([#276](https://github.com/wildlife-dynamics/wt/pull/276))
- Fix `Spec` construction under pydantic <2.10 by dropping a PEP 695 `type` alias ([#276](https://github.com/wildlife-dynamics/wt/pull/276))
- Raise the bundled default env-injection floors to `wt-task>=0.2.0` and `wt-runner>=0.3.2`
- Raise the `wt-contracts` floor to `>=0.3.0`

## v0.10.3 — 2026-10-16

- Fix `TypeError` when writing `VERSION.yaml` with newer ruamel-yaml releases: `VersionYaml.dump` now opens the file in text mode, because ruamel's C emitter writes `str` even when an encoding is set ([#261](https://github.com/wildlife-dynamics/wt/pull/261))

## v0.10.2 — 2026-10-08

- Make generated-code formatting deterministic regardless of where the compiler runs: ruff is invoked with `--isolated`, an explicit line length (88) and target version (`py310`), from an empty working directory, so it no longer picks up the caller's ruff config or treats nearby modules (e.g. `conftest.py`) as first-party. The `UP` rules are now applied to generated code alongside `B006,I` ([#256](https://github.com/wildlife-dynamics/wt/pull/256))
- Pin the `ruff` dependency to exactly `==0.16.6` (previously `>=0.1.0`) to keep codegen reproducible ([#256](https://github.com/wildlife-dynamics/wt/pull/256))
- Bump `wt-runner` floor to `>=0.3.1` in `default-env-injections.toml` to match this release's downstream versions

## v0.10.1 — 2026-09-08

- Change the base image in the generated `Dockerfile` from `bitnami/minideb:bullseye` to `debian:bookworm-slim` (Debian 12) for the `fetch` and `install` stages ([#252](https://github.com/wildlife-dynamics/wt/pull/252))

## v0.10.0 — 2026-09-07

- **Breaking:** the generated `pixi.toml` no longer emits a `[system-requirements]` table (deprecated in pixi v0.71.0). The 4.4.0 minimum Linux kernel is now pinned inline on the `[workspace].platforms` linux entries as a "rich platform" (`{platform = "linux-64", linux = "4.4.0"}`), so **compiled workflows now require pixi >= 0.71**. `PixiToml.system_requirements` is removed and `PixiWorkspace.platforms` is retyped to `WorkspacePlatformType`; `PlatformWithLinuxRequirement`, `WorkspacePlatformType`, `DEFAULT_WORKSPACE_PLATFORMS` and `LINUX_KERNEL_VERSION` are new in `wt_compiler.requirements` ([#247](https://github.com/wildlife-dynamics/wt/pull/247))
- Fix the generated `docker-build` task to trail each line with `&&` rather than lead the next line with it — pixi >= 0.68 parses multi-line tasks with `deno_task_shell`, which treats a newline as a command separator and rejects a line beginning with `&&` ([#247](https://github.com/wildlife-dynamics/wt/pull/247))
- `get_data_connection_property_names()` in the generated `metadata.py` now resolves `$ref`s transitively through `$defs`, so connections nested inside referenced models are discovered; keys are emitted in sorted order and self-referential schemas no longer recurse forever ([#242](https://github.com/wildlife-dynamics/wt/pull/242))

## v0.9.1 — 2026-08-21

- Fix `_iframe_widgets_from_response_json` in the generated conftest template to properly handle both versions of the dashboard contract ([#237](https://github.com/wildlife-dynamics/wt/pull/237))

## v0.9.0 — 2026-08-17

- Add optional `metadata` field to the workflow `Spec` — new `Metadata` and `Maintainer` models for catalog discovery and attribution. Extra fields are allowed and retained, the maintainer list must be non-empty, and `metadata` is excluded from the workflow `sha256` so adding it never changes an existing workflow's hash ([#231](https://github.com/wildlife-dynamics/wt/pull/231))
- Fix Windows path handling in the generated CLI: route `file://` results URLs through `url2pathname` before constructing the OS path ([#232](https://github.com/wildlife-dynamics/wt/pull/232))
- Generated test `conftest` now supports both the old and new dashboard-contract JSON shapes ([#230](https://github.com/wildlife-dynamics/wt/pull/230))
- Update generated CI/tag workflow templates: bump `actions/checkout` v6→v7 and reject invalid `0.0.0` tags ([#215](https://github.com/wildlife-dynamics/wt/pull/215))

## v0.8.3 — 2026-07-17

- Fix data-connection property name extraction in the generated `get_data_connection_property_names()`: use `removeprefix("#/$defs/")` / `removesuffix("Connection")` instead of `lstrip`/`rstrip`, which operate on character sets rather than literal affixes and could corrupt `$ref` names (e.g. mangling keys whose trailing characters overlap with `"Connection"`) ([#219](https://github.com/wildlife-dynamics/wt/pull/219))

## v0.8.2 — 2026-06-26

- Allow custom (e.g. prefix.dev) conda channels without hardcoding them in an allowlist: explicit channel URLs in `requirements:` now pass through generically and are emitted into the generated `pixi.toml` workspace channels, while unknown bare channel names still raise to guard against typos ([#203](https://github.com/wildlife-dynamics/wt/issues/203))

## v0.8.1 — 2026-06-15

- Rework the generated `test_dashboard_json` snapshot test to mask ephemeral values — UUIDs and tmp-output paths — with a custom matcher, replacing the previous `no_data`/`path_type` field-exclusion approach so nested dashboard JSON snapshots compare robustly ([#184](https://github.com/wildlife-dynamics/wt/pull/184))

## v0.8.0 — 2026-05-28

- Add `params` choice to the `wt-compiler get <metadata_attribute>` CLI, exposing the workflow's `params.json` schema alongside the existing `rjsf` and `data-connection-property-names` attributes ([#178](https://github.com/wildlife-dynamics/wt/pull/178))
- Bump `wt-runner` floor to `>=0.3.0` in `default-env-injections.toml` to match the new `/params` endpoint added in `wt-runner` v0.3.0

## v0.7.0 — 2026-05-14

- Drop `rjsf-overrides` `$defs` propagation to the flat `params.json` artifact; overrides now apply only to `rjsf.json`. Removes `ReactJSONSchemaFormOverrides.apply_defs_only()` ([#173](https://github.com/wildlife-dynamics/wt/pull/173))
- Validate compiled `params.json` and `rjsf.json` against the JSON Schema meta-schema at compile time; invalid artifacts now raise `wt_contracts.ValidationError` naming the offending artifact ([#173](https://github.com/wildlife-dynamics/wt/pull/173))
- Bump `wt-contracts` dependency floor to `>=0.2.0` ([#173](https://github.com/wildlife-dynamics/wt/pull/173))

## v0.6.0 — 2026-05-13

- Pluggable environment injection: new `default-env-injections.toml` ships with the package as the baseline conda/pypi spec; spec `requirements:` entries suppress same-name baseline entries; user `--env-overrides` files take final precedence. New `env_overrides` and `pixi_toml_fragment` modules implement the layered merge ([#156](https://github.com/wildlife-dynamics/wt/pull/156))
- Export `compute_merged_default_feature` from the top-level package ([#156](https://github.com/wildlife-dynamics/wt/pull/156))
- Compiled workflow artifacts now include `pyproject.toml` and `hatch_build.py` so the templated package can be built as a wheel. `PackageDirectory` drops the standalone `params.py` / `formdata.py` artifact fields ([#164](https://github.com/wildlife-dynamics/wt/pull/164))
- Add snapshot-update step to the generated `ci.yml` template; error on failed upload ([#162](https://github.com/wildlife-dynamics/wt/pull/162))
- Fix deferred dispatcher imports ([#159](https://github.com/wildlife-dynamics/wt/pull/159))
- Revert `to_windows_safe_path` ([#158](https://github.com/wildlife-dynamics/wt/pull/158))
- Remove the standalone `pypi_source.py` module (functionality folded into the new env-injection layer) ([#156](https://github.com/wildlife-dynamics/wt/pull/156))
- Standardize ruff lint config to enforce type annotations and Google-style docstrings ([#155](https://github.com/wildlife-dynamics/wt/pull/155))
- Bump `wt-task` floor to `>=0.1.3` and `wt-runner` floor to `>=0.2.0` in `default-env-injections.toml` to match this release's downstream versions

## v0.5.2 — 2026-04-29

- Fix `VariableValuesDict` to resolve `${{ ... }}` refs inside nested partial arguments (dict-in-dict, dict-in-list, list-in-dict); rewrites the `handle_async_partial_arg` Jinja macros to recurse through nested structures ([#140](https://github.com/wildlife-dynamics/wt/pull/140))

## v0.5.1 — 2026-04-28

- Fix `PyPIRequirement.to_pip_install_arg()` to emit extras for local path requirements, both editable and non-editable ([#137](https://github.com/wildlife-dynamics/wt/pull/137))

## v0.5.0 — 2026-04-14

- Fix shallow copy in `KnownTask.parameters_jsonschema` to prevent schema mutation across task uses ([#129](https://github.com/wildlife-dynamics/wt/pull/129))
- Fix `--no-interactive` mode to correctly evaluate top-level `wizard.condition` gates before checking for missing required flags ([#114](https://github.com/wildlife-dynamics/wt/pull/114))
- Add `label` field to loop questions so wizard confirm prompts display user-friendly singular labels (e.g. "Add a requirement?" instead of "Add a requirements?") ([#115](https://github.com/wildlife-dynamics/wt/pull/115))
- Update `.gitignore` template generated by `wt-compiler init` ([#118](https://github.com/wildlife-dynamics/wt/pull/118))
- Fix string serialization in `InlineValue` to use `repr()`, correctly handling strings with embedded quotes or backslashes

## v0.4.0 — 2026-03-27

- Add `wt-compiler scaffold init` command for scaffolding new workflow projects with interactive (questionary) and `--no-interactive` batch modes ([#84](https://github.com/wildlife-dynamics/wt/pull/84), [#103](https://github.com/wildlife-dynamics/wt/pull/103))
- Add custom wizard provider plugin system — third-party packages can ship providers via the `wt_compiler.wizard_providers` entry point ([#103](https://github.com/wildlife-dynamics/wt/pull/103))
- Add `questionary>=2.0.0,<3.0.0` dependency for interactive prompts ([#103](https://github.com/wildlife-dynamics/wt/pull/103))
- Update compiled wt-runner lower bound to `>=0.1.5`

## v0.3.0 — 2026-03-19

- Add CI and Tag GitHub Actions workflow templates to the wizard scaffold ([#83](https://github.com/wildlife-dynamics/wt/pull/83))
- Add `.gitignore` template to the wizard scaffold ([#83](https://github.com/wildlife-dynamics/wt/pull/83))
- Add `linux-aarch64` platform support ([#83](https://github.com/wildlife-dynamics/wt/pull/83))
- Fix wizard template rendering for nested output paths ([#83](https://github.com/wildlife-dynamics/wt/pull/83))
- Pin compiled output version bounds for wt-task (`>=0.1.2`) and wt-runner (`>=0.1.4`) ([#96](https://github.com/wildlife-dynamics/wt/pull/96))
- Remove errant injection of wt-task into wt-runner conda environment ([#96](https://github.com/wildlife-dynamics/wt/pull/96))
- Pin `datamodel-code-generator` to `==0.42.1` ([#96](https://github.com/wildlife-dynamics/wt/pull/96))

## v0.2.0 — 2026-03-13

- Support PyPI dependencies (`git`/`path`/`url` sources) in workflow specs, emitted as `[pypi-dependencies]` in compiled `pixi.toml` ([#60](https://github.com/wildlife-dynamics/wt/pull/60))
- Generalize compiled `ResponseModel.result` from `DashboardJson | OutputFiles` to `Any`, removing hard dependency on `ecoscope_workflows_core` types ([#61](https://github.com/wildlife-dynamics/wt/pull/61))
- Make Graphviz graph generation best-effort — warns instead of failing when `dot` binary is unavailable ([#60](https://github.com/wildlife-dynamics/wt/pull/60))
- Add `wt_registry` entry-point auto-discovery to task discovery pipeline ([#60](https://github.com/wildlife-dynamics/wt/pull/60))

## v0.1.1 — 2026-03-05

- Fix incorrect license metadata

## v0.1.0 — 2026-03-05

- Initial release
