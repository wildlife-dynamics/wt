"""Workflow compiler for generating DAG artifacts from specifications."""

import hashlib
import io
import json
import logging
import os
import pathlib
import tempfile
from collections import Counter
from collections.abc import Callable
from pathlib import Path
from typing import Any, Literal, NamedTuple

import jsonschema
import pydot as dot
import ruamel.yaml
from jinja2 import Environment, FileSystemLoader
from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, computed_field
from rattler import Channel, MatchSpec, NamelessMatchSpec
from wt_contracts import ValidationError
from wt_contracts.params import LATEST_RULES as CANONICAL_PARAMS_RULES

from wt_compiler.artifacts import (
    Dags,
    Feature,
    PackageDirectory,
    PixiToml,
    PixiWorkspace,
    Tests,
    WorkflowArtifacts,
)
from wt_compiler.artifacts import (
    Environment as PixiEnvironment,
)
from wt_compiler.discovery import (
    populate_known_tasks,
    populate_known_tasks_in_process,
    registry_executable,
    validate_registry_argument,
)
from wt_compiler.env_overrides import load_env_overrides_file
from wt_compiler.formatting import ruff_formatted
from wt_compiler.installed import resolve_installed_requirements
from wt_compiler.jsonschema import ReactJSONSchemaFormConfiguration, find_referenced_defs
from wt_compiler.pixi_toml_fragment import (
    FeatureSection,
    PixiTomlFragment,
    merge_features,
)
from wt_compiler.progress import spinner
from wt_compiler.requirements import (
    ChannelType,
    resolve_channels,
)
from wt_compiler.spec import (
    DagTypes,
    KnownTaskArgName,
    PyPIRequirement,
    Spec,
    SpecRequirement,
    TaskGroup,
    TaskInstance,
    TaskInstanceId,
    TaskTag,
    _conda_or_pypi,
    literal_partial,
)

yaml = ruamel.yaml.YAML(typ="safe")

logger = logging.getLogger(__name__)

# Template directory
TEMPLATES = pathlib.Path(__file__).parent / "templates"

# Bundled per-feature dependency baseline (see "Injected Dependencies" in
# docs/content/reference/wt-compiler.md).
DEFAULT_INJECTIONS_PATH = pathlib.Path(__file__).parent / "default-env-injections.toml"


def load_default_injections() -> PixiTomlFragment:
    """Load the bundled default-env-injections.toml as a fragment."""
    return PixiTomlFragment.from_file(
        DEFAULT_INJECTIONS_PATH, diagnostic_label="default-env-injections"
    )


def _check_artifact_is_valid_jsonschema(schema: dict[str, Any], artifact_name: str) -> None:
    """Validate a compiled artifact against the JSON Schema meta-schema.

    Args:
        schema: Compiled artifact contents to validate.
        artifact_name: Human-readable artifact name (e.g. ``"params.json"``)
            used in the surfaced error message.

    Raises:
        ValidationError: If ``schema`` is not a valid JSON Schema. The wrapped
            ``jsonschema.SchemaError`` is surfaced as a single
            :class:`wt_contracts.ValidationErrorItemDict` so the failure travels
            through the project's existing error wire format.
    """
    try:
        jsonschema.Draft202012Validator.check_schema(schema)
    except jsonschema.SchemaError as e:
        raise ValidationError(
            [
                {
                    "message": (
                        f"Compiled artifact {artifact_name!r} is not a valid "
                        f"JSON Schema: {e.message}"
                    ),
                    "path": list(e.absolute_path),
                    "schema_path": list(e.absolute_schema_path),
                    "validator": e.validator if isinstance(e.validator, str) else None,
                    "input": e.instance,
                }
            ]
        ) from e


def compute_merged_default_feature(
    default_env_injections: PixiTomlFragment,
    spec_supplied_names: set[str],
    env_overrides: PixiTomlFragment | None = None,
) -> FeatureSection:
    """Merge the bundled default feature with env-overrides, suppressing spec-supplied names.

    This is the single point of truth for the merged ``default``-feature
    dep set: the same :class:`FeatureSection` is fed into the
    wt-compiler discovery env and into the compiled package's runtime
    ``pixi.toml``, so JSON schema generation runs against the same
    library versions the compiled package will run against.

    Args:
        default_env_injections: Parsed bundled ``default-env-injections.toml``
            fragment (Layer A).
        spec_supplied_names: Names already supplied by ``spec.yaml
            requirements:`` (directly or transitively); these are
            suppressed from Layer A so the spec wins.
        env_overrides: Optional parsed env-overrides fragment (Layer C).
            When provided, its ``default`` feature displaces same-name
            entries on either side of Layer A.

    Returns:
        The merged :class:`FeatureSection` for the ``default`` feature.
    """
    overrides_default = (
        env_overrides.get_feature("default") if env_overrides is not None else FeatureSection()
    )
    return merge_features(
        base=default_env_injections.get_feature("default"),
        overrides=overrides_default,
        suppress_names=spec_supplied_names,
    )


def _injected_channels(sections: list[FeatureSection]) -> list[Channel]:
    """Return the channels pinned by the conda deps in *sections*, in order."""
    return [
        spec.channel for section in sections for spec in section.conda if spec.channel is not None
    ]


def _apply_variant_suffix(
    section: FeatureSection,
    variant: str | None,
    variant_packages: tuple[str, ...] = ("wt-task", "wt-runner"),
) -> FeatureSection:
    """Append ``-{variant}`` to bundled variant-aware package names.

    Variant aliases (e.g. ``gcp``) ship as separate conda packages named
    ``wt-task-gcp`` / ``wt-runner-gcp``. The bundled defaults carry the
    base names; the compiler rewrites them post-parse so that the variant
    selection lives in one place (the ``--variant`` CLI flag) rather than
    in the data file.

    The default *variant_packages* tuple lists exactly the variant-aware
    names that appear by name in ``default-env-injections.toml``:
    ``wt-task`` (default feature) and ``wt-runner`` (runner feature).
    ``wt-invokers`` is also variant-aware (``wt-invokers-gcp`` exists),
    but it is never injected by name in the bundled defaults — its
    ``-gcp`` form arrives transitively as a dependency of
    ``wt-runner-gcp``, so it does not need rewriting here.

    Args:
        section: A parsed :class:`FeatureSection`.
        variant: Variant suffix, or ``None`` for no rewrite.
        variant_packages: Names that should be rewritten when *variant* is
            set.

    Returns:
        A new :class:`FeatureSection` with rewritten names.
    """
    if not variant:
        return section
    rewritten_conda: list[MatchSpec] = []
    for spec in section.conda:
        if spec.name is None:
            rewritten_conda.append(spec)
            continue
        name = str(spec.name.normalized)
        if name in variant_packages:
            channel_url = spec.channel.base_url if spec.channel else None
            version = str(spec.version) if spec.version else "*"
            new_name = f"{name}-{variant}"
            spec_str = (
                f"{channel_url}::{new_name} {version}" if channel_url else f"{new_name} {version}"
            )
            rewritten_conda.append(MatchSpec(spec_str))
        else:
            rewritten_conda.append(spec)
    return FeatureSection(conda=rewritten_conda, pypi=list(section.pypi))


def _remove_functionally_irrelevant_keys(
    data: dict[str, Any] | list[Any],
) -> dict[str, Any] | list[Any] | Any:  # noqa: ANN401  # recursive structure walks through any leaf
    """Remove keys from JSON schema that are irrelevant to fingerprinting.

    This removes documentation-related keys like title, description, default, and uiSchema
    to get an accurate hash of the functional structure.

    Args:
        data: JSON schema dict or list

    Returns:
        Cleaned data structure

    Examples:
        >>> schema = {"title": "My Field", "type": "string", "default": "foo"}
        >>> cleaned = _remove_functionally_irrelevant_keys(schema)
        >>> "title" in cleaned
        False
        >>> "type" in cleaned
        True
    """
    if isinstance(data, dict):
        return {
            key: _remove_functionally_irrelevant_keys(value)
            for key, value in data.items()
            if key not in {"title", "description", "default", "uiSchema"}
        }
    if isinstance(data, list):
        return [_remove_functionally_irrelevant_keys(item) for item in data]
    return data


def _build_installed_requirements(
    spec_requirements: list[SpecRequirement],
    records: list[Any],  # list[RepoDataRecord] from rattler solve()
) -> list[SpecRequirement]:
    """Build installed requirements from spec requirements and solved records.

    For each spec requirement, finds the solved version from records and creates
    a new SpecRequirement with the exact pinned version and resolved channel.

    Args:
        spec_requirements: Original spec requirements
        records: Solved RepoDataRecord objects from rattler

    Returns:
        List of SpecRequirement with pinned versions (e.g., ==1.2.3)

    Examples:
        >>> # records = [...]  # RepoDataRecord from rattler solve  # doctest: +SKIP
        >>> # reqs = [SpecRequirement(requirement="pandas>=2.0")]  # doctest: +SKIP
        >>> # installed = _build_installed_requirements(reqs, records)  # doctest: +SKIP
        >>> # installed[0].version.version  # "==2.2.3"  # doctest: +SKIP
    """
    # Build lookup: normalized package name -> version string
    solved_versions: dict[str, tuple[str, str]] = {}
    for r in records:
        name = str(r.name.normalized)
        version = str(r.version)
        channel = str(r.channel)
        solved_versions[name] = (version, channel)

    installed: list[SpecRequirement] = []
    for req in spec_requirements:
        if req.name in solved_versions:
            version, channel = solved_versions[req.name]
            installed.append(
                SpecRequirement(
                    name=req.name,
                    version=f"=={version}",  # type: ignore[arg-type]
                    channel=channel,  # type: ignore[arg-type]
                )
            )

    return installed


class Fingerprint(BaseModel):
    """A fingerprint of the spec and its artifacts.

    Used for version management and change detection.
    """

    spec: Spec
    wa: WorkflowArtifacts
    installed_requirements: list[SpecRequirement] = Field(default_factory=list)

    @computed_field  # type: ignore[prop-decorator]
    @property
    def spec_sha256(self) -> str:
        """SHA256 hash of the spec."""
        return self.spec.sha256

    @computed_field  # type: ignore[prop-decorator]
    @property
    def params_sha256(self) -> str:
        """SHA256 hash of the parameters model.

        This is used to determine if parameters have changed in a way that
        would require users to reconfigure existing workflows.
        """
        cleaned = _remove_functionally_irrelevant_keys(self.wa.package.params_json)
        return hashlib.sha256(json.dumps(cleaned, sort_keys=True).encode()).hexdigest()

    def _get_artifacts_sha256(self, exclude: set[str]) -> str:
        """Get SHA256 hash of artifacts with specific exclusions."""
        unsortedjson = self.wa.model_dump_json(
            exclude={"spec_relpath", "pydot_graph", "readme_md"} | exclude
        ).encode()
        sortedjson = json.dumps(json.loads(unsortedjson), sort_keys=True)
        return hashlib.sha256(sortedjson.encode()).hexdigest()

    @computed_field  # type: ignore[prop-decorator]
    @property
    def artifacts_sha256_basic(self) -> str:
        """Basic artifact hash excluding dockerfile and pixi.toml."""
        return self._get_artifacts_sha256(exclude={"dockerfile", "pixi_toml"})

    @computed_field  # type: ignore[prop-decorator]
    @property
    def artifacts_sha256_strict(self) -> str:
        """Strict artifact hash including all files."""
        return self._get_artifacts_sha256(exclude=set())

    def to_yaml(self) -> str:
        """Serialize fingerprint to YAML."""
        stream = io.StringIO()
        yaml.dump(self.model_dump(exclude={"spec", "wa"}), stream)
        return stream.getvalue()


def _cache_spec_literal(t: TaskInstance) -> str:
    """Spell one step's `CacheSpec`, naming only what differs from the default.

    Everything the runtime can work out for itself — the task's module and
    name, its return structure, which method it runs, the parameters it was
    given — is deliberately absent.
    """
    args = [f'signature="{t.known_task.signature}"', f'fixed_inputs="{t.cache_fixed_inputs}"']
    if t.cache_upstream_inputs:
        args.append(f"upstream_inputs={t.cache_upstream_inputs}")
    if t.cache_env:
        args.append(f"env={t.cache_env}")
    if not t.known_task.is_cacheable:
        args.append("servable=False")
    if TaskTag.io in t.known_task.tags:
        args.append("io=True")
    return f"CacheSpec({', '.join(args)})"


def _release_table(spec: Spec) -> dict[str, list[str]]:
    """Map each task id to the results the DAG can drop once that task has run.

    Kept off `Spec` because `Spec.sha256` hashes the dumped model, so a new field would move
    every workflow's fingerprint.
    """
    deps = spec.task_instance_dependencies
    last_use = {tid: tid for tid in deps}
    for consumer, upstreams in deps.items():
        for upstream in upstreams:
            last_use[upstream] = consumer
    table: dict[str, list[str]] = {tid: [] for tid in deps}
    final = next(reversed(deps), None)
    for tid, user in last_use.items():
        if tid != final:
            table[user].append(tid)
    return table


class CacheabilityRow(NamedTuple):
    """One step's compile-time cache verdict.

    Attributes:
        task_instance_id: The step's id in the spec.
        status: `cacheable`, `unservable` (runs but is never served), or
            `uncacheable` (nothing below it can be served either).
        reason: Why, for anything but `cacheable`.
    """

    task_instance_id: str
    status: str
    reason: str | None


class DagCompiler(BaseModel):
    """Main compiler class for converting workflow specs to DAG artifacts.

    This class handles the complete compilation pipeline:
    1. Parse workflow specification
    2. Discover tasks from requirements
    3. Generate parameter schemas
    4. Render DAG code from templates
    5. Generate pixi.toml, Dockerfile, tests
    6. Create complete workflow package
    """

    model_config = ConfigDict(arbitrary_types_allowed=True)

    spec: Spec
    registry_executable: Path | None = Field(default=None, exclude=True)
    env_overrides: PixiTomlFragment | None = Field(default=None, exclude=True)
    installed_requirement_names: set[str] = Field(default_factory=set, exclude=True)
    variant: str | None = None
    jinja_templates_dir: pathlib.Path = TEMPLATES
    pkg_name_prefix: str = "wt"
    results_env_var: str = "WT_RESULTS"
    # `report` wraps every step and logs the cache report; `strict` also fails
    # the compile on a codec declaration a return type cannot honour.
    caching: Literal["off", "report", "strict"] = "off"

    @property
    def caching_enabled(self) -> bool:
        """Whether the generated DAG wraps its steps in the step cache."""
        return self.caching != "off"

    def get_dag_config(self, dag_type: DagTypes, mock_io: bool) -> dict[str, Any]:
        """Get configuration dict for rendering a DAG.

        Args:
            dag_type: Type of DAG to generate (async, sequential)
            mock_io: Whether to use mock I/O for testing

        Returns:
            Configuration dictionary for template rendering
        """
        config = self.model_dump(
            exclude={"jinja_templates_dir"},
            context={"mock_io": mock_io},
        )
        # Only the sequential DAG caches: an async method hands back a future,
        # which has no stored form.
        config["cache"] = self.caching_enabled and dag_type == "sequential"
        if config["cache"]:
            config["cache_specs"] = self._cache_specs()
        if dag_type == "sequential":
            config["release_after"] = _release_table(self.spec)
        return config

    def _cache_specs(self) -> dict[str, str]:
        """Per-task-instance `CacheSpec(...)` literal, for the DAG templates.

        Rendered here rather than in the template so that the defaults can be
        left out without a trailing comma, which the formatter would read as a
        request to explode the call across lines.

        Passed beside the dumped spec rather than as computed fields on the
        spec models: `Spec.sha256` hashes the serialized spec, so a new
        serialized field would move every existing workflow's fingerprint.
        """
        return {t.id: _cache_spec_literal(t) for t in self.spec.flat_workflow}

    def cacheability_report(self) -> list[CacheabilityRow]:
        """Which steps this spec can cache, and why the rest cannot.

        A claim about declared return types, computed before anything runs.
        What a *value* did at run time — a union with no matching arm, a codec
        that declined — is `wt_task.cache.run_report()` instead.

        Returns:
            One row per step, in workflow order.
        """
        rows: list[CacheabilityRow] = []
        blocked: set[str] = set()
        for t in self.spec.flat_workflow:
            known = t.known_task
            upstream = next(
                (d for d in self.spec.task_instance_dependencies[t.id] if d in blocked), None
            )
            if known.cache_declaration_error is not None:
                status, reason = "uncacheable", known.cache_declaration_error
            elif not known.declares_codec:
                status, reason = "uncacheable", "return type has no codec"
            elif upstream is not None:
                status, reason = "uncacheable", f"upstream {upstream} uncacheable"
            elif not known.is_cacheable:
                status, reason = "unservable", "no-cache tag"
            else:
                status, reason = "cacheable", None
            if status == "uncacheable":
                # Only uncacheability propagates: an unservable step still
                # digests and promotes its output, so its dependents keep
                # hitting.
                blocked.add(t.id)
            rows.append(CacheabilityRow(task_instance_id=t.id, status=status, reason=reason))
        return rows

    def _check_cache_declarations(self) -> None:
        """Fail the compile if a task in this spec declares a codec it cannot honour.

        Only under `--with-caching=strict`: a bad declaration may sit in a task
        library the spec author does not own, so by default it is a report row
        and the step runs uncached.

        Raises:
            ValueError: Naming the task and the field that breaks the round trip.
        """
        broken = {
            t.known_task.importable_reference: t.known_task.cache_declaration_error
            for t in self.spec.flat_workflow
            if t.known_task.cache_declaration_error is not None
        }
        if broken:
            detail = "; ".join(f"{ref}: {err}" for ref, err in sorted(broken.items()))
            raise ValueError(f"Cannot compile with caching: {detail}")

    def log_cacheability_report(self) -> None:
        """Log one line per step, with the reason for any it cannot serve, plus a summary count."""
        rows = self.cacheability_report()
        for row in rows:
            if row.status == "cacheable":
                logger.info("cache: %s is cacheable", row.task_instance_id)
            else:
                logger.warning("cache: %s is %s (%s)", row.task_instance_id, row.status, row.reason)
        counts = Counter(row.status for row in rows)
        logger.info(
            "cache: %d of %d steps cacheable, %d unservable, %d uncacheable",
            counts["cacheable"],
            len(rows),
            counts["unservable"],
            counts["uncacheable"],
        )

    def _resolved_feature(
        self,
        feature_name: str,
        *,
        defaults: PixiTomlFragment,
        suppress_names: set[str],
    ) -> FeatureSection:
        """Resolve the merged :class:`FeatureSection` for *feature_name*.

        Layering: bundled defaults → spec.yaml-suppressions → user
        env-overrides. The variant suffix is applied to the merged result
        — so an env-overrides entry for ``wt-task`` displaces the bundled
        ``wt-task`` baseline by name BEFORE the suffix rewrite, allowing a
        local-path override of ``wt-task[gcp]`` to suppress the otherwise-
        injected ``wt-task-gcp`` conda entry under ``--variant=gcp``.

        See ``merge_features`` for the algorithm.

        Args:
            feature_name: Name of the pixi feature to resolve.
            defaults: Loaded default-env-injections fragment.
            suppress_names: Set of names that ``spec.yaml requirements:``
                already supplies (directly or transitively); these are
                dropped from *defaults*.

        Returns:
            A :class:`FeatureSection` with user overrides layered in and
            the variant suffix applied.
        """
        base = defaults.get_feature(feature_name)
        overrides = (
            self.env_overrides.get_feature(feature_name)
            if self.env_overrides is not None
            else FeatureSection()
        )
        merged = merge_features(base=base, overrides=overrides, suppress_names=suppress_names)
        return _apply_variant_suffix(merged, self.variant)

    @property
    def per_taskinstance_omit_args(
        self,
    ) -> dict[TaskInstanceId, list[KnownTaskArgName]]:
        """Get arguments to omit from parameter forms.

        For a given arg on a task instance, if it is dependent on another task's
        return value, we omit it from the user-facing parameters.

        Returns:
            Mapping of task ID to list of argument names to omit
        """
        return {
            t.id: (["return", *list(t.partial), *list(t.map.argnames), *list(t.mapvalues.argnames)])
            for t in self.spec.flat_workflow
        }

    @staticmethod
    def _props_and_defs_from_task_instance(
        t: TaskInstance,
        omit_args: list[str],
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        """Extract properties and definitions from a task instance.

        Args:
            t: TaskInstance to extract schema from
            omit_args: Arguments to omit from the schema

        Returns:
            Tuple of (properties dict, definitions dict)
        """
        props = {t.id: t.known_task.parameters_jsonschema(omit_args=omit_args)}
        defs: dict[str, Any] = {}

        for schema in props.values():
            schema["title"] = t.name
            if "$defs" in schema:
                # bc we've omitted some args, some defs may be unused, so exclude them
                assert isinstance(schema["$defs"], dict)  # noqa: S101  # type narrowing for mypy
                referenced_defs = find_referenced_defs(schema)
                defs.update({k: v for k, v in schema["$defs"].items() if k in referenced_defs})
                del schema["$defs"]
        return props, defs

    @staticmethod
    def _maybe_add_ui_order(
        ui_schema: dict[str, Any], group_or_instance: dict[str, Any], name: str
    ) -> None:
        """Explicitly set the display order for properties.

        Adds ui:order for tasks with multiple args and task groups with multiple tasks.

        Args:
            ui_schema: UI schema dict to update
            group_or_instance: Group or instance schema
            name: Name of the group/instance
        """
        # ui:order is redundant in the case of 0 or 1 prop
        if len(group_or_instance.get("properties", {})) > 1:
            ui_schema[name] = {"ui:order": list(group_or_instance["properties"])}

        if group_or_instance.get("ecoscope:task_group"):
            for task_name in group_or_instance.get("properties", {}):
                task = group_or_instance["properties"][task_name]
                if len(task.get("properties", {})) > 1:
                    # Need to check this because we can have a single task within a group
                    # and if so we would not have inited ui_schema[name] yet
                    if not ui_schema.get(name):
                        ui_schema[name] = {}
                    ui_schema[name][task_name] = {"ui:order": list(task["properties"])}

    def get_params_jsonschema(self, flat: bool = True) -> ReactJSONSchemaFormConfiguration:
        """Generate JSON schema for workflow parameters.

        Args:
            flat: If True, flatten task groups into flat structure.
                 If False, preserve task group hierarchy.

        Returns:
            RJSF configuration with schema and uiSchema

        Examples:
            >>> from wt_compiler.spec import Spec
            >>> # spec = Spec(...)  # doctest: +SKIP
            >>> # compiler = DagCompiler(spec=spec)  # doctest: +SKIP
            >>> # schema = compiler.get_params_jsonschema()  # doctest: +SKIP
        """
        properties: dict[str, Any] = {}
        definitions: dict[str, Any] = {}
        uiSchema: dict[str, Any] = {}  # noqa: N806  # JSON Schema field name is camelCase

        if flat:
            # Flat structure - all tasks at top level
            for t in self.spec.flat_workflow:
                omit_args = self.per_taskinstance_omit_args.get(t.id, [])
                props, defs = self._props_and_defs_from_task_instance(t, omit_args)
                if props[t.id].get("properties"):
                    properties |= props
                    definitions |= defs
                    self._maybe_add_ui_order(uiSchema, props[t.id], t.id)
        else:
            # Hierarchical structure - preserve task groups
            for group_or_instance in self.spec.workflow:
                match group_or_instance:
                    case TaskGroup(title=title, description=description, tasks=task_instances):
                        grouped_props: dict[str, Any] = {
                            "type": "object",
                            "description": description,
                            "ecoscope:task_group": True,
                            "properties": {},
                        }
                        for t in task_instances:
                            omit_args = self.per_taskinstance_omit_args.get(t.id, [])
                            props, defs = self._props_and_defs_from_task_instance(t, omit_args)
                            if props[t.id].get("properties"):
                                grouped_props["properties"] |= props
                                definitions |= defs
                        if grouped_props["properties"]:
                            properties[title] = grouped_props
                            self._maybe_add_ui_order(uiSchema, grouped_props, title)
                    case TaskInstance() as t:
                        omit_args = self.per_taskinstance_omit_args.get(t.id, [])
                        props, defs = self._props_and_defs_from_task_instance(t, omit_args)
                        if props[t.id].get("properties"):
                            properties |= props
                            definitions |= defs
                            self._maybe_add_ui_order(uiSchema, props[t.id], t.id)

        # Set top-level ui:order
        uiSchema["ui:order"] = list(properties)

        # Create base configuration
        return ReactJSONSchemaFormConfiguration(
            title=None,
            properties=properties,
            uiSchema=uiSchema,
            **{"$defs": definitions},  # type: ignore[arg-type]
        )

    def get_rjsf(self) -> ReactJSONSchemaFormConfiguration:
        """Build the final form schema, including overrides and task metadata."""
        schema = self.get_params_jsonschema(flat=False)
        # A dotted override can recreate a property omitted by a task binding.
        original_fields = schema.properties.get("time_range", {}).get("properties", {})
        if self.spec.rjsf_overrides:
            schema = self.spec.rjsf_overrides.apply_overrides(schema)
        section = schema.properties.get("time_range", {})
        if "ecoscope:time_range" in section:
            raise ValueError(
                "Remove conflicting ecoscope:time_range from rjsf-overrides. "
                "Declare partial.time_range_options on set_time_range instead."
            )
        for task in self.spec.flat_workflow:
            if (
                "time_range_options" not in task.partial
                or task.known_task.function_name != "set_time_range"
            ):
                continue
            fields = section.get("properties", {})
            editable = {"since", "until", "timezone"}
            if (
                task.id != "time_range"
                or not editable.issubset(original_fields)
                or not editable.issubset(fields)
            ):
                raise ValueError(
                    "time_range_options requires a top-level set_time_range task with id "
                    "time_range and editable since, until and timezone fields."
                )
            defaults = section.get("default")
            if (
                "time_range_options" in fields
                or any("default" in fields[key] for key in ("since", "until"))
                or (
                    isinstance(defaults, dict)
                    and not {"since", "until", "time_range_options"}.isdisjoint(defaults)
                )
            ):
                raise ValueError("Remove conflicting time range settings from rjsf-overrides.")
            options = literal_partial(task.partial["time_range_options"])
            if not isinstance(options, dict):
                raise ValueError("time_range_options must be an object.")
            section["ecoscope:time_range"] = validate_registry_argument(
                self.registry_executable, task.known_task, "time_range_options", options
            )
        return schema

    def get_params_fillable_yaml(self) -> str:
        """Generate a fillable YAML template for parameters.

        Returns:
            YAML string with placeholder values
        """
        # TODO: Implement based on params schema
        return "# TODO: Generate fillable params YAML\n"

    def get_pixi_toml(self, *, merged_default_feature: FeatureSection) -> PixiToml:
        """Generate pixi.toml for the workflow.

        Builds a complete pixi.toml with:
        - Dynamic channels based on which channels are used in requirements
        - A minimum Linux kernel pinned inline on the ``[workspace].platforms``
          linux entries for Docker compatibility (the ``[system-requirements]``
          table that used to carry this was deprecated in pixi v0.71.0)
        - Dependencies merged from three layers (see "Injected Dependencies"
          in ``docs/content/reference/wt-compiler.md``):
          1. bundled ``default-env-injections.toml``
          2. ``spec.yaml requirements:`` (suppresses same-name baseline)
          3. ``--env-overrides`` (final say, displaces by name across the
             conda and pypi sub-sections)

          The merged ``default`` feature is supplied via the required
          *merged_default_feature* parameter (the result of
          :func:`compute_merged_default_feature`), so the same dep set
          fed into the discovery env is reused here. The variant suffix
          is applied in this method.
        - feature.runner / feature.test built from the same merge per
          feature; test feature carries the test tasks
        - Environments: default, runner, test
        - Tasks: docker-build (if local artifacts) and workflow CLI

        Args:
            merged_default_feature: Merged default-feature section
                produced by :func:`compute_merged_default_feature`.
                Required so the same dep set the discovery env saw is
                emitted into the compiled ``pixi.toml``.

        Returns:
            PixiToml model with all dependencies and configuration
        """
        conda_reqs = self.spec.conda_requirements
        pypi_reqs = self.spec.pypi_requirements

        defaults = load_default_injections()

        # Names that the spec.yaml requirements: section already supplies.
        # When a spec dep (or its transitive solve) brings the same name as a
        # bundled default, the spec wins and the default is suppressed.
        spec_supplied_names: set[str] = (
            {r.name for r in conda_reqs}
            | {r.name for r in pypi_reqs}
            | set(self.installed_requirement_names)
        )

        # Reuse the merged default feature computed up-front (so the
        # discovery env saw the same dep set). Variant suffix still has
        # to be applied here.
        default_section = _apply_variant_suffix(merged_default_feature, self.variant)
        runner_section = self._resolved_feature(
            "runner", defaults=defaults, suppress_names=spec_supplied_names
        )
        test_section = self._resolved_feature(
            "test", defaults=defaults, suppress_names=spec_supplied_names
        )

        # Surface conflicts where an env-overrides entry takes precedence
        # over a spec.yaml requirement.
        if self.env_overrides is not None:
            _warn_on_override_collisions(
                feature_name="default",
                spec_conda_names={r.name for r in conda_reqs},
                spec_pypi_names={r.name for r in pypi_reqs},
                overrides_section=self.env_overrides.get_feature("default"),
            )

        # Top-level [dependencies]: spec conda reqs + merged default feature.
        dependencies: dict[str, NamelessMatchSpec] = {}
        for r in conda_reqs:
            version_str = str(r.version.version) if r.version.version else "*"
            dependencies[r.name] = NamelessMatchSpec.from_match_spec(
                MatchSpec(f"{r.channel.base_url}::{r.name} {version_str}")
            )
        for spec in default_section.conda:
            if spec.name is None:
                continue
            name = str(spec.name.normalized)
            dependencies[name] = NamelessMatchSpec.from_match_spec(spec)

        # Top-level [pypi-dependencies]: spec pypi reqs + merged default feature.
        pypi_dependencies: dict[str, str | dict[str, Any]] = {}
        for pypi_req in pypi_reqs:
            pypi_dependencies[pypi_req.name] = pypi_req.to_pixi_dict()
        for req in default_section.pypi:
            pypi_dependencies[req.name] = req.to_pixi_dict()
            # A pypi default-feature override displaces any same-name conda
            # entry that the spec.yaml or solver brought in.
            dependencies.pop(req.name, None)

        # 1. Channels: shared resolver, so the runtime solve matches discovery.
        injected_channels = _injected_channels([default_section, runner_section, test_section])
        channels = [
            c.base_url
            for c in resolve_channels(
                [r.channel for r in conda_reqs],
                spec_channels=self.spec.channels,
                injected_channels=injected_channels,
            )
        ]

        # 2. Build workspace with dynamic channels
        # (pydantic validators accept strings and parse them to Channel objects)
        workspace = PixiWorkspace(name=self.release_name, channels=channels)  # type: ignore[arg-type]

        # Runner feature
        runner_conda_deps: dict[str, NamelessMatchSpec] = {}
        for spec in runner_section.conda:
            if spec.name is None:
                continue
            runner_conda_deps[str(spec.name.normalized)] = NamelessMatchSpec.from_match_spec(spec)
        runner_pypi_deps: dict[str, str | dict[str, Any]] = {
            req.name: req.to_pixi_dict() for req in runner_section.pypi
        }
        # A pypi runner override displaces any same-name conda runner entry.
        for req in runner_section.pypi:
            runner_conda_deps.pop(req.name, None)
        runner_feature = Feature(dependencies=runner_conda_deps, pypi_dependencies=runner_pypi_deps)  # type: ignore[call-arg]

        # Test feature
        test_dependencies: dict[str, NamelessMatchSpec] = {}
        for spec in test_section.conda:
            if spec.name is None:
                continue
            test_dependencies[str(spec.name.normalized)] = NamelessMatchSpec.from_match_spec(spec)
        test_pypi_deps: dict[str, str | dict[str, Any]] = {
            req.name: req.to_pixi_dict() for req in test_section.pypi
        }
        for req in test_section.pypi:
            test_dependencies.pop(req.name, None)

        test_tasks: dict[str, str | dict[str, str | list[str]]] = {
            "test-all": "python -m pytest -v tests",
            "playwright-install": "playwright install --with-deps chromium",
            "test-app-metadata": {"cmd": "python -m pytest -v tests/test_metadata.py"},
            "test-app-async-mock-io": {
                "cmd": "python -m pytest -v tests/test_results.py -k 'app and async and mock-io'",
                "depends-on": ["playwright-install"],
            },
            "test-app-sequential-mock-io": {
                "cmd": (
                    "python -m pytest -v tests/test_results.py -k 'app and sequential and mock-io'"
                ),
                "depends-on": ["playwright-install"],
            },
            "test-cli-async-mock-io": {
                "cmd": "python -m pytest -v tests/test_results.py -k 'cli and async and mock-io'",
                "depends-on": ["playwright-install"],
            },
            "test-cli-sequential-mock-io": {
                "cmd": (
                    "python -m pytest -v tests/test_results.py -k 'cli and sequential and mock-io'"
                ),
                "depends-on": ["playwright-install"],
            },
        }

        test_feature = Feature(  # type: ignore[call-arg]
            dependencies=test_dependencies,
            pypi_dependencies=test_pypi_deps,
            tasks=test_tasks,
        )

        # 6. Build environments
        # Note: using field names instead of aliases; pydantic's populate_by_name allows this
        environments = {
            "default": PixiEnvironment(solve_group="default"),  # type: ignore[call-arg]
            "runner": PixiEnvironment(  # type: ignore[call-arg]
                features=["runner"], solve_group="runner", no_default_feature=True
            ),
            "test": PixiEnvironment(  # type: ignore[call-arg]
                features=["runner", "test"], solve_group="test", no_default_feature=True
            ),
        }

        # 6b. Inject python conda dep for environments with only PyPI dependencies
        # When an environment has pypi deps but zero conda deps, pixi needs a
        # conda `python` package to provide the interpreter for resolution.
        python_dep = NamelessMatchSpec.from_match_spec(
            MatchSpec("conda-forge::python >=3.10,<3.14")
        )
        feature_map = {"runner": runner_feature, "test": test_feature}

        for env in environments.values():
            if env.no_default_feature:
                env_conda: dict[str, NamelessMatchSpec] = {}
                env_pypi: dict[str, str | dict[str, Any]] = {}
                for feat_name in env.features:
                    if feat_name in feature_map:
                        env_conda.update(feature_map[feat_name].dependencies)
                        env_pypi.update(feature_map[feat_name].pypi_dependencies)
                if env_pypi and not env_conda:
                    # Inject into first feature's conda dependencies
                    feature_map[env.features[0]].dependencies["python"] = python_dep
            else:
                # Default environment uses top-level deps
                if pypi_dependencies and not dependencies:
                    dependencies["python"] = python_dep

        # 7. Build tasks
        tasks: dict[str, str | dict[str, Any]] = {}

        # Add docker-build task
        if self.spec.requires_local_release_artifacts:
            # When local artifacts are required, copy them before building
            # `&&` must trail each line, not lead the next: pixi >=0.68 parses a
            # multi-line task with deno_task_shell, which treats a newline as a
            # command separator, so a line *starting* with `&&` is a syntax error.
            copy_local_artifacts = (
                "mkdir -p .tmp/ecoscope-workflows/release/artifacts/ &&\n"
                "cp -r /tmp/ecoscope-workflows/release/artifacts/* "
                ".tmp/ecoscope-workflows/release/artifacts/ &&\n"
            )
            tasks["docker-build"] = (
                f"{copy_local_artifacts}docker buildx build -t {self.release_name} .\n"
            )
        else:
            tasks["docker-build"] = f"docker buildx build -t {self.release_name} ."

        # Add workflow CLI task
        tasks[self.release_name] = f"python -m {self.package_name}.cli"

        # Note: using field names instead of aliases; pydantic's populate_by_name allows this
        return PixiToml(  # type: ignore[call-arg]
            file_header=self.file_header,
            workspace=workspace,
            dependencies=dependencies,
            pypi_dependencies=pypi_dependencies,
            feature={"runner": runner_feature, "test": test_feature},
            environments=environments,
            tasks=tasks,
        )

    @property
    def release_name(self) -> str:
        """Get release directory name."""
        return f"{self.pkg_name_prefix}-{self.spec.id.replace('_', '-')}-workflow"

    @property
    def package_name(self) -> str:
        """Get Python package name."""
        return self.release_name.replace("-", "_")

    @computed_field  # type: ignore[prop-decorator]
    @property
    def file_header(self) -> str:
        """Get file header comment."""
        # TODO: make this configurable; for now, hardcoding to minimize diff with legacy compiler
        return "# AUTOGENERATED BY ECOSCOPE-WORKFLOWS; see fingerprint in README.md for details\n"

    @ruff_formatted
    def render_dag(self, dag_type: DagTypes, mock_io: bool = False) -> str:
        """Render a DAG Python file from template.

        Args:
            dag_type: Type of DAG (async, sequential)
            mock_io: Whether to use mock I/O

        Returns:
            Formatted Python code for the DAG
        """
        loader = FileSystemLoader(self.jinja_templates_dir / "pkg" / "dags")
        env = Environment(loader=loader)  # noqa: S701  # rendering Python code, not HTML
        template = env.get_template(f"run_{dag_type}.jinja2")
        return template.render(
            self.get_dag_config(dag_type, mock_io=mock_io)
            # Pinned at emit time, so an installed wt-contracts upgrade can't change
            # what an already-compiled workflow runs.
            | {"testing": mock_io, "canonical_params_rules": CANONICAL_PARAMS_RULES}
        )

    @ruff_formatted
    def ruffrender(self, template: str, **kws: Any) -> str:  # noqa: ANN401  # template kwargs are dynamic
        """Render a template and format with ruff.

        Args:
            template: Template file name
            **kws: Template variables

        Returns:
            Formatted rendered template
        """
        env = Environment(  # noqa: S701  # rendering Python code, not HTML
            loader=FileSystemLoader(self.jinja_templates_dir),
            keep_trailing_newline=True,
        )
        tmpl = env.get_template(template)
        return tmpl.render(file_header=self.file_header, **kws)

    def plainrender(self, template: str, **kws: Any) -> str:  # noqa: ANN401  # template kwargs are dynamic
        """Render a template without formatting.

        Args:
            template: Template file name
            **kws: Template variables

        Returns:
            Rendered template (unformatted)
        """
        env = Environment(  # noqa: S701  # rendering Python code, not HTML
            loader=FileSystemLoader(self.jinja_templates_dir),
            keep_trailing_newline=True,
        )
        tmpl = env.get_template(template)
        return tmpl.render(file_header=self.file_header, **kws)

    def build_pydot_graph(self) -> dot.Dot:
        """Build a pydot graph showing workflow task dependencies.

        Creates a directed graph with nodes for each task and edges
        showing data flow between tasks.

        Returns:
            pydot.Dot graph object

        Examples:
            >>> compiler = DagCompiler(spec=Spec(...))  # doctest: +SKIP
            >>> graph = compiler.build_pydot_graph()  # doctest: +SKIP
            >>> graph.get_name()  # doctest: +SKIP
            'my_workflow'
        """
        graph = dot.Dot(self.spec.id, graph_type="graph", rankdir="LR")

        # Add nodes for each task
        for t in self.spec.flat_workflow:
            # Create HTML-like label with table showing task ID, args, and return
            label = (
                "<<table border='1' cellspacing='0'>"
                f"<tr><td port='{t.id}' border='1' bgcolor='grey'>{t.id}</td></tr>"
            )
            # Add input arguments
            for arg in t.all_dependencies_dict:
                label += f"<tr><td port='{arg}' border='1'>{arg}</td></tr>"
            # Add return port
            label += "<tr><td port='return' border='1'><i>return</i></td></tr></table>>"
            node = dot.Node(t.id, shape="none", label=label)
            graph.add_node(node)

        # Add edges for dependencies
        for t in self.spec.flat_workflow:
            for arg, dep_list in t.all_dependencies_dict.items():
                for dep_id in dep_list:
                    edge = dot.Edge(
                        f"{dep_id}:return",
                        f"{t.id}:{arg}",
                        dir="forward",
                        arrowhead="normal",
                    )
                    graph.add_edge(edge)

        return graph

    def compile(
        self,
        spec_relpath: str,
        *,
        merged_default_feature: FeatureSection,
        installed_requirements: list[SpecRequirement] | None = None,
        compiled_against: list[SpecRequirement] | None = None,
        on_progress: Callable[[str], None] | None = None,
    ) -> WorkflowArtifacts:
        """Compile the workflow spec into complete artifacts.

        This is the main entry point for compilation.

        Args:
            spec_relpath: Relative path to the spec file
            merged_default_feature: Merged default-feature section
                produced by :func:`compute_merged_default_feature`,
                forwarded to :meth:`get_pixi_toml` so the emitted
                ``pixi.toml`` carries the same dep set fed into discovery.
            installed_requirements: Optional list of solved/pinned requirements
            compiled_against: Optional ``==`` pins the generated CLI checks at
                ``run`` startup, refusing to run in an environment whose
                installed versions differ. Omitted, the CLI is unchanged.
            on_progress: Optional callback invoked with a status message at each sub-step

        Returns:
            WorkflowArtifacts with all generated files

        Examples:
            >>> from wt_compiler.spec import Spec
            >>> # spec = Spec(...)  # doctest: +SKIP
            >>> # compiler = DagCompiler(spec=spec)  # doctest: +SKIP
            >>> # artifacts = compiler.compile("path/to/spec.yaml")  # doctest: +SKIP
        """
        if self.caching_enabled:
            self.log_cacheability_report()
        if self.caching == "strict":
            self._check_cache_declarations()

        if on_progress is not None:
            on_progress("Generating schemas...")
        # Generate parameter schemas (both flat and hierarchical)
        params_schema_flat = self.get_params_jsonschema(flat=True)
        params_schema_hierarchical = self.get_rjsf()

        def _mdump(j: ReactJSONSchemaFormConfiguration) -> dict[str, Any]:
            result: dict[str, Any] = j.model_dump(by_alias=True, exclude_none=True)
            return result

        params_flat_dict = _mdump(params_schema_flat)
        params_hier_dict = _mdump(params_schema_hierarchical)
        _check_artifact_is_valid_jsonschema(params_flat_dict, "params.json")
        _check_artifact_is_valid_jsonschema(params_hier_dict, "rjsf.json")

        if on_progress is not None:
            on_progress("Rendering DAGs...")
        # Generate DAGs
        dags = Dags(
            **{
                "__init__.py": self.ruffrender("pkg/dags/init.jinja2"),
                "run_sequential_mock_io.py": self.render_dag("sequential", mock_io=True),
                "run_sequential.py": self.render_dag("sequential", mock_io=False),
            }
        )

        if on_progress is not None:
            on_progress("Generating package files...")
        # Generate package files
        package = PackageDirectory(
            dags=dags,
            **{  # type: ignore[arg-type]
                "rjsf.json": params_hier_dict,
                "params.json": params_flat_dict,
                "cli.py": self.ruffrender(
                    "pkg/cli.jinja2",
                    release_name=self.release_name,
                    results_env_var=self.results_env_var,
                    cache=self.caching_enabled,
                    compiled_against={
                        r.name: str(r.version.version).removeprefix("==")
                        for r in compiled_against or []
                    },
                ),
                "dispatch.py": self.ruffrender("pkg/dispatch.jinja2"),
                "metadata.py": self.ruffrender("pkg/metadata.jinja2"),
                "response.py": self.ruffrender("pkg/response.jinja2"),
                "__init__.py": "",
            },
        )

        if on_progress is not None:
            on_progress("Generating tests...")
        # Generate tests
        tests = Tests(
            **{
                "conftest.py": self.ruffrender(
                    "tests/conftest.jinja2",
                    package_name=self.package_name,
                    release_name=self.release_name,
                    results_env_var=self.results_env_var,
                    io_tasks_importable_references=[
                        t.known_task.importable_reference
                        for t in self.spec.flat_workflow
                        if TaskTag.io in t.known_task.tags
                    ],
                ),
                "test_metadata.py": self.ruffrender(
                    "tests/test_metadata.jinja2",
                    package_name=self.package_name,
                ),
                "test_results.py": self.ruffrender("tests/test_results.jinja2"),
            }
        )

        # Generate pixi.toml
        pixi_toml = self.get_pixi_toml(merged_default_feature=merged_default_feature)

        # Generate Dockerfile
        dockerfile = self.plainrender(
            "Dockerfile.jinja2",
            pixi_version=os.environ.get("PIXI_VERSION", "latest"),
            requires_local_release_artifacts=self.spec.requires_local_release_artifacts,
            release_name=self.release_name,
            results_env_var=self.results_env_var,
        )

        # Generate .dockerignore
        dockerignore = self.plainrender("dockerignore.jinja2")

        # Generate pyproject.toml and hatch_build.py
        pyproject_toml = self.plainrender(
            "pyproject.jinja2",
            release_name=self.release_name,
            package_name=self.package_name,
        )
        hatch_build_py = self.ruffrender("hatch_build.jinja2")

        if on_progress is not None:
            on_progress("Building graph...")
        # Generate pydot graph
        pydot_graph = self.build_pydot_graph()

        # Create WorkflowArtifacts (without README yet - need fingerprint)
        artifacts = WorkflowArtifacts(
            spec_relpath=spec_relpath,
            release_name=self.release_name,
            package_name=self.package_name,
            package=package,
            tests=tests,
            **{  # type: ignore[arg-type]
                "pixi.toml": pixi_toml,
                "graph.png": pydot_graph,
                "Dockerfile": dockerfile,
                ".dockerignore": dockerignore,
                "pyproject.toml": pyproject_toml,
                "hatch_build.py": hatch_build_py,
            },
        )

        # Generate README with fingerprint
        fingerprint = Fingerprint(
            spec=self.spec,
            wa=artifacts,
            installed_requirements=installed_requirements or [],
        )
        readme_md = self.plainrender(
            "README.jinja2",
            fingerprint=fingerprint.to_yaml(),
            spec_id=self.spec.id,
            release_name=self.release_name,
            cache=self.caching_enabled,
        )
        artifacts.readme_md = readme_md

        return artifacts


def _warn_on_override_collisions(
    *,
    feature_name: str,
    spec_conda_names: set[str],
    spec_pypi_names: set[str],
    overrides_section: FeatureSection,
) -> None:
    """Log a warning for each name an env-overrides entry displaces from spec.yaml.

    Applies to both conda- and pypi-side spec.yaml entries. The override
    always wins; this surfaces the supersession in CI logs.

    Args:
        feature_name: Feature being merged (used only in the log message).
        spec_conda_names: Names declared by spec.yaml ``requirements:``
            on the conda side.
        spec_pypi_names: Names declared by spec.yaml ``requirements:``
            on the pypi side.
        overrides_section: The override file's section for the same
            feature.
    """
    spec_names = spec_conda_names | spec_pypi_names
    override_names = {req.name for req in overrides_section.pypi} | {
        str(spec.name.normalized) for spec in overrides_section.conda if spec.name is not None
    }
    for name in sorted(spec_names & override_names):
        logger.warning(
            "spec.yaml requirement %r is superseded by --env-overrides "
            "feature.%s for the compiled pixi.toml.",
            name,
            feature_name,
        )


def compile_workflow(
    spec: Spec,
    spec_relpath: str,
    merged_default_feature: FeatureSection,
    env_overrides: PixiTomlFragment | None = None,
    installed_requirements: list[SpecRequirement] | None = None,
    compiled_against: list[SpecRequirement] | None = None,
    on_progress: Callable[[str], None] | None = None,
    **compiler_kwargs: Any,  # noqa: ANN401  # forwarded to DagCompiler subclasses
) -> WorkflowArtifacts:
    """Compile a workflow from a validated Spec.

    Note: If calling with a Spec directly, ensure the global known_tasks dict
    is populated first via discovery. For automatic discovery, use
    compile_workflow_from_yaml() instead.

    Args:
        spec: Workflow specification (must have known_tasks already populated)
        spec_relpath: Relative path to spec file
        merged_default_feature: Merged default-feature section,
            already computed via :func:`compute_merged_default_feature`
            and shared between the discovery env and the emitted
            ``pixi.toml``. Required so the "discovery and runtime see
            the same dep set" guarantee is encoded at the call signature.
        env_overrides: Optional parsed env-overrides fragment. Layered on
            top of the bundled defaults; see "Injected Dependencies" in
            the wt-compiler reference docs.
        installed_requirements: Optional list of solved/pinned requirements.
            Names from this list (the transitive solve of
            ``spec.yaml requirements:``) are added to the suppression set
            so the bundled defaults don't fight a transitively-supplied
            version.
        compiled_against: Optional ``==`` pins, typically from
            :func:`~wt_compiler.installed.resolve_installed_requirements`, that
            bind the compiled package to the environment it was compiled in:
            its CLI refuses to ``run`` where the installed versions differ.
        on_progress: Optional callback invoked with a status message at each sub-step
        **compiler_kwargs: Additional arguments for DagCompiler

    Returns:
        Compiled workflow artifacts

    Examples:
        >>> from wt_compiler.spec import Spec
        >>> # For manual workflow (requires known_tasks to be populated):
        >>> # spec = Spec.model_validate(data)  # doctest: +SKIP
        >>> # artifacts = compile_workflow(spec, "spec.yaml")  # doctest: +SKIP
        >>>
        >>> # Prefer using compile_workflow_from_yaml() for automatic discovery:
        >>> # artifacts = compile_workflow_from_yaml("spec.yaml")  # doctest: +SKIP
    """
    installed_names: set[str] = (
        {r.name for r in installed_requirements} if installed_requirements else set()
    )
    compiler = DagCompiler(
        spec=spec,
        env_overrides=env_overrides,
        installed_requirement_names=installed_names,
        **compiler_kwargs,
    )
    return compiler.compile(
        spec_relpath,
        merged_default_feature=merged_default_feature,
        installed_requirements=installed_requirements,
        compiled_against=compiled_against,
        on_progress=on_progress,
    )


_SPEC_CHANNELS_ADAPTER: TypeAdapter[list[Channel] | None] = TypeAdapter(
    list[ChannelType] | None, config=ConfigDict(arbitrary_types_allowed=True)
)


class ParsedRequirements(NamedTuple):
    """Result of parsing requirements from a spec YAML.

    Separates conda (SpecRequirement) and pypi (PyPIRequirement) dependencies.
    ``channels`` is the spec's top-level ``channels:`` list, or ``None`` if absent.
    """

    conda: list[SpecRequirement]
    pypi: list[PyPIRequirement]
    channels: list[Channel] | None = None


def _parse_requirements_from_yaml(yaml_path: Path) -> ParsedRequirements:
    """Parse just the requirements from a spec YAML without full Spec validation.

    This enables task discovery before full Spec validation, since Spec validation
    requires the global known_tasks dict to be populated.

    Args:
        yaml_path: Path to the spec.yaml file

    Returns:
        ParsedRequirements with separate conda and pypi lists

    Raises:
        FileNotFoundError: If yaml_path doesn't exist
        ValueError: If requirements section is missing or invalid
    """
    with yaml_path.open() as f:
        data = yaml.load(f)

    if "requirements" not in data:
        raise ValueError(
            f"Spec file {yaml_path} is missing 'requirements' section. "
            "Requirements are needed to discover tasks."
        )

    # Parse only requirements - minimal validation
    conda_requirements: list[SpecRequirement] = []
    pypi_requirements: list[PyPIRequirement] = []
    for req_data in data["requirements"]:
        if _conda_or_pypi(req_data) == "pypi":
            pypi_requirements.append(PyPIRequirement.model_validate(req_data))
        else:
            conda_requirements.append(SpecRequirement.model_validate(req_data))

    channels = _SPEC_CHANNELS_ADAPTER.validate_python(data.get("channels"))
    return ParsedRequirements(conda=conda_requirements, pypi=pypi_requirements, channels=channels)


async def compile_workflow_from_yaml(
    yaml_path: str | Path,
    progress: bool = True,
    env_overrides_path: str | Path | None = None,
    **compiler_kwargs: Any,  # noqa: ANN401  # forwarded to DagCompiler subclasses
) -> WorkflowArtifacts:
    """Compile a workflow from a spec.yaml file with automatic task discovery.

    This async function is the recommended entry point for compilation. It handles
    the complete workflow:
    1. Parse requirements from YAML (without full Spec validation)
    2. Compute the merged default-feature dep set (bundled defaults +
       env-overrides) — this is the dep set the compiled package's
       runtime sees, and the same set is fed into the discovery env so
       JSON-schema generation matches runtime
    3. Discover tasks via wt-registry CLI in ephemeral rattler environment
    4. Validate full Spec (now works because known_tasks is populated)
    5. Compile to workflow artifacts (reusing the merged default feature)

    Args:
        yaml_path: Path to spec.yaml file
        progress: Whether to display a progress spinner on stderr (default: True).
            Automatically disabled when stderr is not a TTY.
        env_overrides_path: Optional path to a wt-compiler env-overrides
            toml file. Recognized features are ``default`` / ``runner`` /
            ``test``; the merged ``default`` feature is fed into the
            discovery env, and all three are layered into the compiled
            pixi.toml on top of the bundled defaults.
        **compiler_kwargs: Additional arguments for DagCompiler

    Returns:
        Compiled workflow artifacts

    Raises:
        FileNotFoundError: If yaml_path doesn't exist
        ValueError: If spec is invalid
        subprocess.CalledProcessError: If wt-registry CLI fails

    Examples:
        >>> # Compile a workflow with automatic discovery:
        >>> # artifacts = await compile_workflow_from_yaml("spec.yaml")  # doctest: +SKIP
        >>> # artifacts.dump("output/")  # doctest: +SKIP
    """
    yaml_path = Path(yaml_path)

    env_overrides: PixiTomlFragment | None = None
    if env_overrides_path is not None:
        env_overrides = load_env_overrides_file(env_overrides_path)

    with (
        spinner(progress) as sp,
        tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as scratch,
    ):
        # Phase 1: Parse requirements from YAML
        sp.update("Parsing requirements...")
        parsed_reqs = _parse_requirements_from_yaml(yaml_path)
        conda_requirements = parsed_reqs.conda
        pypi_requirements = parsed_reqs.pypi

        # Phase 2: Compute the merged default-feature dep set. Computed
        # ONCE here and shared between the discovery env and the emitted
        # pixi.toml so schema generation sees the same library versions
        # the compiled package will run against. Suppression here uses
        # only spec.yaml-declared names (the transitive-solve closure is
        # not yet known); the merged set excludes them so spec.yaml
        # requirements are not double-supplied.
        defaults = load_default_injections()
        spec_yaml_names = {r.name for r in conda_requirements} | {r.name for r in pypi_requirements}
        merged_default = compute_merged_default_feature(
            defaults,
            spec_supplied_names=spec_yaml_names,
            env_overrides=env_overrides,
        )
        if env_overrides is not None:
            _warn_on_override_collisions(
                feature_name="default",
                spec_conda_names={r.name for r in conda_requirements},
                spec_pypi_names={r.name for r in pypi_requirements},
                overrides_section=env_overrides.get_feature("default"),
            )

        # Phase 3: Convert SpecRequirements to MatchSpecs and discover tasks
        # Build MatchSpec strings: "{channel}::{name} {version}"
        # Use base_url (not name) to ensure custom channels are correctly identified
        # Also collect channels to pass to the discovery function
        match_specs: list[MatchSpec] = []
        channels = []
        for req in conda_requirements:
            # Use base_url for the matchspec to correctly identify custom channels
            # (using just the name would default to conda.anaconda.org)
            channel_str = req.channel.base_url
            channels.append(req.channel)
            version_str = str(req.version.version) if req.version.version else ""
            matchspec_str = f"{channel_str}::{req.name} {version_str}".strip()
            match_specs.append(MatchSpec(matchspec_str))

        # Same resolver and injected sections as get_pixi_toml, so discovery
        # sees the runtime channels.
        runner_test_sections = [
            merge_features(
                base=defaults.get_feature(name),
                overrides=(
                    env_overrides.get_feature(name)
                    if env_overrides is not None
                    else FeatureSection()
                ),
                suppress_names=spec_yaml_names,
            )
            for name in ("runner", "test")
        ]
        unique_channels = resolve_channels(
            channels,
            spec_channels=parsed_reqs.channels,
            injected_channels=_injected_channels([merged_default, *runner_test_sections]),
        )
        # A missing file:// channel can't be solved against here, but pixi.toml
        # keeps it for the build env, so the two solves may differ.
        missing_local = [
            c.base_url
            for c in unique_channels
            if c.base_url.startswith("file://")
            and not Path(c.base_url.removeprefix("file://")).exists()  # noqa: ASYNC240
        ]
        for url in missing_local:
            logger.warning("Local channel %s does not exist; discovery solves without it.", url)
        unique_channels = [c for c in unique_channels if c.base_url not in missing_local]

        # Fold merged_default into the discovery inputs. merged_default's
        # entries displace any same-name spec.yaml requirement on either
        # side (mirroring the runtime behavior of pixi.toml's top-level
        # [dependencies] / [pypi-dependencies]).
        merged_default_names = {r.name for r in merged_default.pypi} | {
            str(spec.name.normalized) for spec in merged_default.conda if spec.name is not None
        }
        match_specs = [
            ms
            for ms in match_specs
            if ms.name is None or str(ms.name.normalized) not in merged_default_names
        ]
        discovery_pypi: list[PyPIRequirement] = [
            req for req in pypi_requirements if req.name not in merged_default_names
        ]
        match_specs.extend(merged_default.conda)
        discovery_pypi.extend(merged_default.pypi)

        # Discover tasks and populate global known_tasks
        discovery_result = await populate_known_tasks(
            match_specs,
            channels=unique_channels,
            pypi_requirements=discovery_pypi or None,
            _scratch_dir=scratch,
            on_progress=sp.update,
        )
        records = discovery_result.records

        # Build installed requirements from solved records
        installed_requirements = _build_installed_requirements(conda_requirements, records)

        # Phase 4: Now we can safely validate the full Spec
        sp.update("Validating spec...")
        with yaml_path.open() as f:  # noqa: ASYNC230  # spec is a small local file
            data = yaml.load(f)
        spec = Spec.model_validate(data)

        # Phase 5: Compile (reusing merged_default so the runtime pixi.toml
        # carries the same dep set we just ran through discovery).
        sp.update("Compiling artifacts...")
        spec_relpath = str(yaml_path)
        return compile_workflow(
            spec,
            spec_relpath,
            registry_executable=registry_executable(Path(scratch) / "env"),
            env_overrides=env_overrides,
            merged_default_feature=merged_default,
            installed_requirements=installed_requirements,
            on_progress=sp.update,
            **compiler_kwargs,
        )


def compile_workflow_from_env(
    yaml_path: str | Path,
    progress: bool = True,
    env_overrides_path: str | Path | None = None,
    discover_packages: list[str] | None = None,
    **compiler_kwargs: Any,  # noqa: ANN401  # forwarded to DagCompiler subclasses
) -> WorkflowArtifacts:
    """Compile a workflow, discovering tasks from the *current* environment.

    Solve-free sibling of :func:`compile_workflow_from_yaml`. Instead of
    creating an ephemeral rattler environment (solve + install) to discover
    tasks, it reads the registry already resident in this interpreter via
    :func:`~wt_compiler.discovery.populate_known_tasks_in_process` -- for an
    image that bakes in ``ecoscope.platform`` and the ``wt`` stack, so the
    minutes-long discovery solve can be skipped entirely.

    The current environment must satisfy ``spec.yaml requirements:``; its
    installed versions become the README fingerprint's pins and are baked into
    the generated CLI, which refuses to ``run`` in an environment whose
    versions differ. The emitted ``pixi.toml`` is still generated (bundled
    defaults plus ``spec.yaml requirements:`` and any env-overrides).

    Args:
        yaml_path: Path to spec.yaml file.
        progress: Whether to display a progress spinner on stderr
            (default: True). Automatically disabled when stderr is not a TTY.
        env_overrides_path: Optional path to a wt-compiler env-overrides
            toml file, layered into the compiled pixi.toml exactly as in
            :func:`compile_workflow_from_yaml`.
        discover_packages: Optional dotted module paths to import for task
            registration, in addition to entry-point auto-discovery.
        **compiler_kwargs: Additional arguments for DagCompiler.

    Returns:
        Compiled workflow artifacts.

    Raises:
        FileNotFoundError: If yaml_path doesn't exist.
        ValueError: If spec is invalid.
        InstalledRequirementsError: If the current environment does not
            satisfy the spec's requirements.
        ImportError: If wt-registry is not installed in the current
            environment.

    Examples:
        Inside an image that bakes in the task stack::

            artifacts = compile_workflow_from_env("spec.yaml")
            artifacts.dump(clobber=True)
    """
    yaml_path = Path(yaml_path)

    env_overrides: PixiTomlFragment | None = None
    if env_overrides_path is not None:
        env_overrides = load_env_overrides_file(env_overrides_path)

    with spinner(progress) as sp:
        # Phase 1: Parse requirements from YAML (needed for pixi.toml layering
        # and to suppress spec-supplied names from the bundled defaults).
        sp.update("Parsing requirements...")
        parsed_reqs = _parse_requirements_from_yaml(yaml_path)
        conda_requirements = parsed_reqs.conda
        pypi_requirements = parsed_reqs.pypi
        # Before discovery, so a wrong environment fails without importing it.
        installed_requirements = resolve_installed_requirements(
            [*conda_requirements, *pypi_requirements]
        )

        # Phase 2: Compute the merged default-feature dep set for the emitted
        # pixi.toml. There is no transitive solve here, so suppression uses
        # only spec.yaml-declared names.
        defaults = load_default_injections()
        spec_yaml_names = {r.name for r in conda_requirements} | {r.name for r in pypi_requirements}
        merged_default = compute_merged_default_feature(
            defaults,
            spec_supplied_names=spec_yaml_names,
            env_overrides=env_overrides,
        )
        if env_overrides is not None:
            _warn_on_override_collisions(
                feature_name="default",
                spec_conda_names={r.name for r in conda_requirements},
                spec_pypi_names={r.name for r in pypi_requirements},
                overrides_section=env_overrides.get_feature("default"),
            )

        # Phase 3: Discover tasks from the resident registry (no solve).
        sp.update("Discovering tasks in current environment...")
        populate_known_tasks_in_process(packages=discover_packages)

        # Phase 4: Validate the full Spec now that known_tasks is populated.
        sp.update("Validating spec...")
        with yaml_path.open() as f:
            data = yaml.load(f)
        spec = Spec.model_validate(data)

        # Phase 5: Compile, binding the package to this environment's versions.
        sp.update("Compiling artifacts...")
        spec_relpath = str(yaml_path)
        return compile_workflow(
            spec,
            spec_relpath,
            env_overrides=env_overrides,
            merged_default_feature=merged_default,
            installed_requirements=installed_requirements,
            compiled_against=installed_requirements,
            on_progress=sp.update,
            **compiler_kwargs,
        )
