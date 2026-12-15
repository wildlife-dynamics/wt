# Changelog

## v0.4.0 — 2026-12-15

- Set up runner logging: INFO and above go to stdout, or to Cloud Logging as structured entries on Cloud Run when `wt-runner-gcp` is installed. Before this, INFO logs were dropped ([#312](https://github.com/wildlife-dynamics/wt/pull/312))
- Run spans record `data_source.providers` and `data_source.earthranger_providers`, which name each data connection without recording its values ([#312](https://github.com/wildlife-dynamics/wt/pull/312))
- Read incoming `X-Cloud-Trace-Context` headers as trace context when `opentelemetry-propagator-gcp` is installed ([#312](https://github.com/wildlife-dynamics/wt/pull/312))
- Pass the run timeout to remote invokers as their execution deadline ([#312](https://github.com/wildlife-dynamics/wt/pull/312))
- Writing an error `result.json` is now create-only, so a failure result already written by the invoker, which names the cause, is kept ([#305](https://github.com/wildlife-dynamics/wt/pull/305))

## v0.3.4 — 2026-11-16

- Release to pick up the new `wt-invokers-gcp>=0.7.1` floor in `wt-runner-gcp`; no changes to the Python package contents

## v0.3.3 — 2026-11-09

- `/run-from-pubsub` skips Pub/Sub redeliveries of a run that is already claimed or finished, via a create-only `lock.json` claim in the results location. A claim is never released, so a run whose attempt died is not retried ([#290](https://github.com/wildlife-dynamics/wt/pull/290))
- Fix the Pub/Sub wait timeout so it is actually capped at `PUBSUB_ACK_MAX_TIMEOUT` (570s); a larger requested timeout previously passed through unchanged ([#290](https://github.com/wildlife-dynamics/wt/pull/290))

## v0.3.2 — 2026-11-03

- Release to pick up the new `wt-invokers-gcp>=0.7.0` floor in `wt-runner-gcp`; no changes to the Python package contents

## v0.3.1 — 2026-10-08

- Release to pick up the new `wt-invokers-gcp>=0.6.0` floor in `wt-runner-gcp`; no changes to the Python package contents

## v0.3.0 — 2026-05-28

- Add `GET /params` endpoint that returns the workflow's `params.json` by proxying the compiled CLI's new `get params` metadata attribute ([#178](https://github.com/wildlife-dynamics/wt/pull/178))

## v0.2.0 — 2026-05-13

- Register the new `SandboxInvoker` and `CloudRunJobsSandboxInvoker` in the `INVOKERS` dispatch map ([#164](https://github.com/wildlife-dynamics/wt/pull/164))
- Rewrite `_convert` to consume the compiled CLI's single-key envelope (`{"result": ...}` or `{"validation_errors": [...]}`), raising `wt_contracts.ValidationError` on schema-validation failure. Remove the obsolete `_is_422` helper ([#164](https://github.com/wildlife-dynamics/wt/pull/164))
- Standardize ruff lint config to enforce type annotations and Google-style docstrings ([#155](https://github.com/wildlife-dynamics/wt/pull/155))

## v0.1.5 — 2026-03-27

- Fix errant injection of `wt-task` into the wt-runner conda environment

## v0.1.4 — 2026-03-18

- Constrain Python to `<3.14` for ecoscope-eda-core compatibility
- Bundle ecoscope-eda-core transitive dependencies (`aiohttp`, `pydantic`, `stamina`) in `[gcp]` extras

## v0.1.3 — 2026-03-13

- Remove direct git reference from `wt-runner[gcp]` extras to fix PyPI publishing ([#71](https://github.com/wildlife-dynamics/wt/pull/71))

## v0.1.2 — 2026-03-13

- Bootstrap release for prefix.dev conda channel

## v0.1.1 — 2026-03-05

- Fix incorrect license metadata

## v0.1.0 — 2026-03-05

- Initial release
