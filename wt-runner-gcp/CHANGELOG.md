# Changelog

## v0.4.0 — 2026-12-15

- Lockstep release with wt-runner v0.4.0
- Add `wt_runner_gcp.logging_setup`, which sends runner logs to Cloud Logging on Cloud Run, and the `google-cloud-logging` and `opentelemetry-propagator-gcp` dependencies
- Raise the `wt-runner` floor to `>=0.4.0` and the `wt-invokers-gcp` floor to `>=0.8.0`

## v0.3.4 — 2026-11-16

- Lockstep release with wt-runner v0.3.4
- Raise the `wt-runner` floor to `>=0.3.4` and the `wt-invokers-gcp` floor to `>=0.7.1`

## v0.3.2 — 2026-11-03

- Lockstep release with wt-runner v0.3.2
- Raise the `wt-runner` floor to `>=0.3.2` and the `wt-invokers-gcp` floor to `>=0.7.0`

## v0.3.1 — 2026-10-08

- Lockstep release with wt-runner v0.3.1
- Raise floors to `wt-runner>=0.3.1` and `wt-invokers-gcp>=0.6.0`

## v0.2.0 — 2026-05-13

- Lockstep release with wt-runner v0.2.0
- Adopt the standardized ruff lint config ([#155](https://github.com/wildlife-dynamics/wt/pull/155))

## v0.1.5 — 2026-03-27

- Lockstep release with wt-runner v0.1.5

## v0.1.4 — 2026-03-18

- Constrain Python to `<3.14` for ecoscope-eda-core compatibility
- Bundle ecoscope-eda-core transitive dependencies (`aiohttp`, `pydantic`, `gcloud-aio-pubsub`, `stamina`)
- Add dev dependencies, test configuration, and import verification tests
