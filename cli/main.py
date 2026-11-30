# cli/main.py
from __future__ import annotations

import argparse
import contextlib
import io
import json
import logging
import os
import re
import subprocess  # nosec B404
import sys
from contextlib import contextmanager
from importlib.metadata import PackageNotFoundError
from importlib.metadata import version as _package_version
from pathlib import Path
from typing import Any

try:
    import argcomplete  # type: ignore
except ImportError:
    argcomplete = None

import yaml

from . import audit_log, update_check
from .composer import compose_profile
from .diagnostics import Diagnostic
from .getter import (
    GetError,
    _prepare_source_repository,
    fetch_profile,
    format_get_plan,
    parse_allowed_sources,
    update_tracked_assets,
)
from .image_digest_check import is_enabled as image_digest_check_enabled
from .image_updates import check_image_update, collect_module_images
from .image_verification import (
    ImagePolicy,
    default_fixture_path,
    load_policy_from_env,
    verify_images,
)
from .k8s_provision import (
    build_local_images,
    collect_local_builds,
    ensure_k8s_cluster,
    import_local_images,
)
from .k8s_renderer import render_helm
from .k8s_runner import (
    HELM_COLD_START_SECONDS_PER_IMAGE,
    check_operator_crds,
    get_k8s_state,
    helm_down,
    helm_settle_timeout,
    helm_up,
)
from .k8s_security import scan_k8s_security
from .loader import load_yaml_file, save_generated_profile
from .maturity import build_maturity_report, format_maturity_report
from .overlay import _merge_profile_docs, resolve_extends, resolve_profile
from .planner import build_plan
from .preflight import format_check_line, preflight_passed, run_preflight
from .renderer import render_compose
from .report import build_compliance_report
from .secret_leak import (
    CLI_OUTPUT_REDACTED_CODE,
    RedactingStream,
    resolved_secret_values,
)
from .security import PrecomputedRender, run_security_validation
from .security_common import (
    COMPLIANCE_CATEGORIES,
    NIS2_ARTICLE_21_MEASURES,
    SEVERITY_ORDER,
    SymlinkedWriteError,
    ensure_no_symlink,
    ensure_no_symlinked_parent,
    infer_profile_class,
    resolve_project_root,
)
from .state import format_state_output, group_services_by_health, parse_compose_ps_json
from .up_runner import (
    DEFAULT_TIMEOUT_SECONDS,
    default_log_path,
    no_color_requested,
    poll_state_until_settled,
    run_streamed,
    start_log_tail,
    start_up_in_background,
    stop_log_tail,
)
from .utils import _atomic_write
from .validator import (
    has_errors,
    load_module_instances,
    validate_pinned_image_digests,
    validate_profile,
)

_ENV_FILE_DENYLIST = frozenset({"CDS_GET_ALLOWED_SOURCES"})


def load_env_file(env_file: str = ".env") -> None:
    """Load environment variables from a .env file."""
    env_path = Path(env_file)
    if not env_path.exists():
        return

    try:
        with open(env_path, encoding="utf-8-sig") as f:
            lines = f.readlines()
    except (OSError, UnicodeDecodeError) as exc:
        print(f"WARNING Could not read {env_path}: {exc}", file=sys.stderr)
        return

    for line in lines:
        line = line.strip()
        # Skip empty lines and comments
        if not line or line.startswith("#"):
            continue

        # Parse KEY=VALUE format
        if "=" in line:
            key, value = line.split("=", 1)
            key = key.strip()
            value = value.strip()
            if len(value) >= 2 and value[0] == value[-1] and value[0] in {'"', "'"}:
                value = value[1:-1]
            # Only accept CDS_* keys - arbitrary .env keys are ignored
            if not key.startswith("CDS_"):
                continue
            # Trust settings must come from the real environment or saved
            # config, never from a .env that may belong to an untrusted checkout
            if key in _ENV_FILE_DENYLIST:
                continue
            # Only set if not already in environment
            if key and not os.environ.get(key):
                os.environ[key] = value


def print_diagnostics(diagnostics, file=None) -> None:
    for d in diagnostics:
        prefix = "ERROR" if d.level == "error" else "WARN"
        print(f"{prefix} {d.format()}\n", file=file)


def _record_audit(
    command: str,
    profile: str,
    outcome: str,
    *,
    environment: str | None = None,
    plan: dict[str, Any] | None = None,
    details: dict[str, Any] | None = None,
    profile_path: str | None = None,
) -> None:
    """Append a local audit-trail entry for a render/apply attempt (#737).

    The entry is anchored to the profile's own project root
    (`resolve_project_root(profile_path)`, the same convention as rendered
    Compose output) rather than the cwd, so entries for a profile resolved
    via e.g. `CDS_PROFILE_PATH` from an unrelated directory still land in
    one consistent `.cds/audit-log.jsonl` (#822). With no `profile_path`,
    the entry falls back to the cwd-anchored path.

    Never raises or changes control flow: audit logging is best-effort
    local evidence and must not affect the outcome of the command it
    observes.
    """
    try:
        audit_log.record_entry(
            command=command,
            profile=profile,
            outcome=outcome,
            environment=environment,
            plan=plan,
            details=details,
            project_root=resolve_project_root(profile_path) if profile_path else None,
            config_disabled=load_saved_audit_disabled(),
        )
    except Exception as exc:  # pragma: no cover - defensive, see docstring
        print(f"WARNING Audit log entry could not be recorded: {exc}", file=sys.stderr)


def _format_compliance_report_text(report: dict[str, Any]) -> str:
    """Render build_compliance_report()'s dict as a human-readable summary."""
    lines: list[str] = []
    profile = report.get("profile", {})
    lines.append(f"== Compliance/Evidence Report: {profile.get('sourceProfile')} ==")
    lines.append(f"Generated: {report.get('generatedAt')}")
    if profile.get("environment"):
        lines.append(f"Environment: {profile['environment']}")
    lines.append("")

    lines.append("-- Modules --")
    for module in report.get("modules", []):
        depends_on = (
            f" (dependsOn: {', '.join(module['dependsOn'])})"
            if module.get("dependsOn")
            else ""
        )
        lines.append(
            f"  {module['id']}: source={module.get('source')} version={module.get('version')}{depends_on}"
        )
    lines.append("")

    lines.append("-- Images --")
    for image in report.get("images", []):
        pinned = "digest-pinned" if image.get("digestPinned") else "NOT digest-pinned"
        evidence = image.get("evidence", {})
        if evidence.get("status") == "available":
            evidence_summary = (
                f"signed={evidence.get('signed')} provenanceAttested={evidence.get('provenanceAttested')} "
                f"sbomAttested={evidence.get('sbomAttested')}"
            )
        else:
            evidence_summary = f"NOT AVAILABLE ({evidence.get('reason')})"
        lines.append(
            f"  {image['service']}: {image['image']} [{pinned}] evidence: {evidence_summary}"
        )
    lines.append("")

    lines.append("-- Topology --")
    for module in report.get("topology", []):
        lines.append(f"  {module['id']}:")
        if module.get("dependsOn"):
            lines.append(f"    dependsOn: {', '.join(module['dependsOn'])}")
        for provided in module.get("provides", []):
            lines.append(f"    provides: {provided['name']} ({provided.get('kind')})")
        for consumed in module.get("consumes", []):
            lines.append(
                f"    consumes: {consumed['name']} ({consumed.get('kind')}) from {consumed.get('provider')}"
            )
    lines.append("")

    data_sharing = report.get("dataSharing")
    if data_sharing:
        lines.append("-- Data Sharing Declaration --")
        registration = data_sharing.get("registration")
        if registration:
            lines.append(
                f"  registration: system={registration.get('system')} reference={registration.get('reference')}"
            )
        for dataset in data_sharing.get("datasets", []):
            module_note = ""
            if dataset.get("module"):
                provides_odp = dataset.get("moduleProvidesOpenDataProvider")
                module_note = (
                    f" module={dataset['module']} "
                    f"(open-data-provider contract: {'yes' if provides_odp else 'no'})"
                )
            lines.append(f"  dataset: {dataset.get('datasetId')}{module_note}")
        note = data_sharing.get("note")
        if note:
            lines.append(f"  note: {note}")
        lines.append("")

    secret_check = report.get("secretLeakCheck", {})
    lines.append("-- Secret Leak Check --")
    lines.append(
        f"  status={secret_check.get('status')} checkedSecretCount={secret_check.get('checkedSecretCount')}"
    )
    if secret_check.get("leakedSecretNames"):
        lines.append(f"  leaked: {', '.join(secret_check['leakedSecretNames'])}")
    lines.append("")

    lines.append(f"NOTE: {report.get('disclaimer')}")
    return "\n".join(lines)


def _helm_identity(
    metadata: dict[str, Any] | None,
    runtime: dict[str, Any] | None,
    profile_path: str,
) -> tuple[str, str]:
    """
    Shared release/namespace fallback rule: release from metadata.name (or
    the profile's directory name), namespace from runtime.namespace (or
    "cds-local"). `metadata`/`runtime` can come either from a fully built
    plan (`up`) or from a best-effort document resolution (`down`/`state`)
    as long as both use this same rule, so a stack brought up with a given
    --environment is torn down/inspected against the same release and
    namespace.
    """
    fallback_release = Path(profile_path).parent.name or "cds"
    release = str((metadata or {}).get("name") or fallback_release)
    namespace = str((runtime or {}).get("namespace") or "cds-local")
    return release, namespace


def _resolve_log_path(
    log_file_arg: str | None, profile_name: str, *, prefix: str = "up"
) -> Path:
    """
    Compute the lifecycle log path for `cds up`/`cds down` and resolve it.

    For the default `.cds/logs/...` location, refuse to continue when `.cds`
    or `.cds/logs` is a symlink, or when a symlink is planted at the log file
    itself: mkdir() and open() both follow the link, so the log file would
    land outside the project tree (issue #1215, same write-through-symlink
    class as the tracking manifest guarded in cli/getter.py; the file-level
    guard closes the pre-planted-log-file case from #1225). An explicit
    --log-file is the operator's own choice and is not guarded. Only the
    relative default path is checked, so an injected absolute `logs_dir`
    (tests) under a symlinked TMPDIR is not a false positive.
    """
    if log_file_arg:
        return Path(log_file_arg).resolve()
    raw = default_log_path(profile_name, prefix=prefix)
    if not raw.is_absolute():
        ensure_no_symlinked_parent(raw, what="log directory")
        ensure_no_symlinked_parent(raw.parent, what="log directory")
        ensure_no_symlink(raw, what="log file")
    return raw.resolve()


def _resolve_profile_document_best_effort(
    profile_path: str, environment: str | None = None
) -> dict[str, Any]:
    """
    Resolves a profile's `extends` chain and, if given, an `--environment`
    overlay, WITHOUT running the full validate_loaded_profile() gate that
    resolve_profile() applies. This is deliberate: down/state must be able
    to resolve the release/namespace a stack was brought up under even if
    the profile has since been edited into an invalid state (e.g. an
    unrelated module config error) -- falling back to generic defaults in
    that case would target the wrong release/namespace instead of tearing
    down (or reporting on) the one that's actually running. Persisted local
    module overrides (issue #1220) are deliberately not applied here either:
    teardown must keep working off the profile as committed.
    """
    document, provenance, diagnostics = resolve_extends(
        profile_path, apply_persisted=False
    )
    if document is None or any(d.level == "error" for d in diagnostics):
        return {}

    if not environment:
        return document

    profile_file = Path(profile_path)
    overlay_file = profile_file.parent / "environments" / f"{environment}.yaml"
    if not overlay_file.is_file():
        return document

    try:
        overlay = yaml.safe_load(overlay_file.read_text(encoding="utf-8")) or {}
    except OSError, UnicodeDecodeError, yaml.YAMLError:
        return document

    merged, merge_diagnostics = _merge_profile_docs(
        document, overlay, str(profile_file), str(overlay_file), provenance
    )
    if merge_diagnostics:
        return document
    return merged


def _k8s_runtime_defaults(
    profile_path: str, environment: str | None = None
) -> tuple[str, str]:
    """
    Read non-secret Helm defaults without planning, using the same
    release/namespace rule the built plan uses (`_helm_identity`), so
    `down`/`state` target the same release an `up --environment ...` run
    created.
    """
    document = _resolve_profile_document_best_effort(profile_path, environment)
    return _helm_identity(
        document.get("metadata"),
        (document.get("spec") or {}).get("runtime"),
        profile_path,
    )


def profile_completer(prefix, parsed_args, **kwargs):
    return [name for name in list_profiles() if name.startswith(prefix)]


def get_profiles_root() -> Path:
    override = os.getenv("CDS_PROFILE_PATH")
    if override:
        return Path(override).expanduser()
    return find_project_root() / "profiles"


def generate_profile(
    profile: dict[str, Any], name: str | None = None, force: bool = False
) -> tuple[str | None, list[Diagnostic]]:
    """
    Persists a runtime-generated/in-memory profile dict at its normal
    profiles/<name>/profile.yaml location, then returns the resulting path
    so it can be handed straight to validate_profile()/build_plan()
    unchanged (issue #349).

    CDS_PROFILE_PATH is honored as a profiles *root directory*, via
    get_profiles_root() -- the same helper other commands use. Unlike
    resolve_profile_path()/_resolve_profile_root(), which also accept
    CDS_PROFILE_PATH pointing at a single profile file or a bare profile
    name, generate_profile() always needs a directory to create
    <name>/profile.yaml under: a brand-new generated profile has no
    existing file/name to resolve against yet. If CDS_PROFILE_PATH is set
    to a file or otherwise isn't a directory, save_generated_profile()
    reports a clear E118 diagnostic instead of silently building a nonsense
    nested path.

    See cli.loader.save_generated_profile() for the path-safety/overwrite
    semantics.
    """
    profile_file, diagnostics = save_generated_profile(
        profile, get_profiles_root(), name=name, force=force
    )
    return (str(profile_file) if profile_file is not None else None), diagnostics


def get_modules_root() -> Path:
    override = os.getenv("CDS_MODULE_PATH")
    if override:
        return Path(override).expanduser()
    return find_project_root() / "modules"


def find_project_root(start: Path | None = None) -> Path:
    """
    Walk up from `start` (default: current working directory) looking for a
    project root marker: `.cds` (CDS's own state directory, created by
    `cds get`/`cds use`), `pyproject.toml`, or `.git`. `.cds` is checked first
    at each level so a CDS working directory takes priority over an unrelated
    ancestor repository (e.g. a dotfiles repo at $HOME) that happens to sit
    further up the tree. Falls back to `start` itself if no marker is found.
    """
    current = (start or Path.cwd()).resolve()
    for directory in [current, *current.parents]:
        if (
            (directory / ".cds").exists()
            or (directory / "pyproject.toml").exists()
            or (directory / ".git").exists()
        ):
            return directory
    return current


def get_config_path() -> Path:
    """Location of the per-project CDS config file (gitignored, per-machine)."""
    override = os.getenv("CDS_CONFIG_PATH")
    if override:
        return Path(override).expanduser()
    return find_project_root() / ".cds" / "config.json"


def get_shared_config_path() -> Path:
    """Location of the committable, team-shared CDS config file (issue #1220).

    Unlike the gitignored `.cds/config.json`, this file lives at the project
    root (default `cds.shared.json`) so a team can commit shared
    `module.<id>.config.<path>` defaults such as a common hostPath layout.
    Only module overrides may be stored here; secret values are rejected the
    same way as for the per-machine file. `CDS_SHARED_CONFIG_PATH` overrides
    the location.
    """
    override = os.getenv("CDS_SHARED_CONFIG_PATH")
    if override:
        return Path(override).expanduser()
    return find_project_root() / "cds.shared.json"


class ConfigIOError(RuntimeError):
    """Raised when the CDS config file cannot be read or written."""


def _read_config(config_path: Path | None = None) -> dict:
    config_path = config_path or get_config_path()
    if not config_path.exists():
        return {}
    try:
        data = json.loads(config_path.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        print(
            f"WARNING {config_path} is not valid JSON; treating it as empty. "
            "It will be overwritten by the next config update.",
            file=sys.stderr,
        )
        return {}
    except OSError as exc:
        print(f"WARNING Could not read {config_path}: {exc}", file=sys.stderr)
        return {}
    if not isinstance(data, dict):
        print(
            f"WARNING {config_path} contains valid JSON but not a mapping; treating it as empty. "
            "It will be overwritten by the next config update.",
            file=sys.stderr,
        )
        return {}
    return data


def _write_config(data: dict, config_path: Path | None = None) -> Path:
    config_path = config_path or get_config_path()
    try:
        if data:
            _atomic_write(config_path, json.dumps(data, indent=2) + "\n")
        else:
            config_path.unlink()
    except OSError as exc:
        raise ConfigIOError(
            f"Could not update config file {config_path}: {exc}"
        ) from exc
    return config_path


def _config_value(key: str, config_path: Path | None = None) -> Any:
    value: Any = _read_config(config_path)
    for part in key.split("."):
        if not isinstance(value, dict) or part not in value:
            return None
        value = value[part]
    return value


def load_saved_environment() -> str | None:
    """Return the environment overlay saved for this project, if any."""
    environment = _config_value("environment")
    return environment if isinstance(environment, str) and environment else None


def load_saved_security_strict() -> bool:
    """Return whether this project always uses production security rules."""
    return _config_value("security.strict") is True


def load_saved_image_source() -> str | None:
    """Return the project-wide default image.source override, if any."""
    value = _config_value("image.source")
    return value if value in {"build", "registry"} else None


def load_saved_target() -> str | None:
    """Return the project-wide default --target override, if any."""
    value = _config_value("target")
    return value if value in {"compose", "helm"} else None


def load_saved_audit_disabled() -> bool:
    """Return whether this project has disabled the local audit log (#737)."""
    return _config_value("audit.enabled") is False


_CONFIG_KEYS = [
    "profile",
    "environment",
    "security.strict",
    "image.source",
    "target",
    "audit.enabled",
    "get.allowedSources",
]

# `cds config set module.<id>.config.<path> <value>` (issue #1220): a dotted
# override of one scalar leaf of a module instance's config in the resolved
# profile, persisted under the "module" key of .cds/config.json and
# deep-merged into the matching spec.modules[] entry at load time.
_MODULE_CONFIG_KEY_RE = re.compile(
    r"^module\.[A-Za-z0-9_-]+\.config(\.[A-Za-z0-9_-]+)+$"
)


def _config_key_arg(key: str) -> str:
    """argparse type for `cds config get|set|unset <key>`: a fixed _CONFIG_KEYS
    entry or a `module.<id>.config.<path>` override key (issue #1220)."""
    if key in _CONFIG_KEYS or _MODULE_CONFIG_KEY_RE.match(key):
        return key
    raise argparse.ArgumentTypeError(
        f"invalid key {key!r} (choose from {', '.join(_CONFIG_KEYS)}, "
        "or 'module.<id>.config.<path>')"
    )


def _coerce_module_override_value(raw: str, existing: Any, key: str) -> Any:
    """
    Coerce the CLI string for a module config override to the type of the
    value it replaces (bool/int/float keep their type; strings and new leaves
    fall back to best-effort scalar typing). Raises ValueError with an [E161]
    message when the raw string cannot match the existing type.
    """
    if isinstance(existing, bool):
        if raw not in {"true", "false"}:
            raise ValueError(
                f"[E161] Value for '{key}' must be true or false "
                "(the current value is a boolean)."
            )
        return raw == "true"
    if isinstance(existing, int):
        try:
            return int(raw)
        except ValueError:
            raise ValueError(
                f"[E161] Value for '{key}' must be an integer "
                "(the current value is a number)."
            ) from None
    if isinstance(existing, float):
        try:
            return float(raw)
        except ValueError:
            raise ValueError(
                f"[E161] Value for '{key}' must be a number "
                "(the current value is a float)."
            ) from None
    if existing is None:
        lowered = raw.lower()
        if lowered in {"true", "false"}:
            return lowered == "true"
        digits = raw.lstrip("-")
        if re.fullmatch(r"\d+", digits) and not (
            len(digits) > 1 and digits.startswith("0")
        ):
            return int(raw)
        if re.fullmatch(r"-?\d+\.\d+([eE][+-]?\d+)?|-?\d+[eE][+-]?\d+", raw):
            return float(raw)
    return raw


def _validate_module_override_setting(key: str, raw_value: str) -> Any:
    """
    Validate a `module.<id>.config.<path>` override (issue #1220) against the
    saved default profile, resolved as committed (without other persisted
    overrides), and return the coerced value to persist. Raises ValueError
    with an [E161] message for unknown module ids, non-scalar target paths,
    or a value that matches a resolved secret (alias-only rule: store
    'secrets.<alias>' references, never values).
    """
    parts = key.split(".")
    module_id, config_path = parts[1], parts[3:]
    dotted_path = ".".join(config_path)
    saved_profile = load_saved_profile()
    if not saved_profile:
        raise ValueError(
            "[E161] Cannot set a module override without a saved default profile. "
            "Run `cds use <profile>` or `cds config set profile <profile>` first."
        )
    try:
        profile_path = resolve_profile_path(saved_profile)
    except ValueError as exc:
        raise ValueError(
            "[E161] Cannot set a module override: the saved default profile could "
            "not be resolved."
        ) from exc
    profile, _, diagnostics = resolve_profile(
        profile_path, load_saved_environment(), apply_persisted=False
    )
    if profile is None or has_errors(diagnostics):
        details = "; ".join(d.message for d in diagnostics if d.level == "error")
        raise ValueError(
            details or "[E161] The saved default profile could not be resolved."
        )
    spec = profile.get("spec") if isinstance(profile, dict) else None
    modules = spec.get("modules") if isinstance(spec, dict) else None
    modules = modules if isinstance(modules, list) else []
    module_entry = next(
        (m for m in modules if isinstance(m, dict) and m.get("id") == module_id), None
    )
    if module_entry is None:
        known = sorted(
            str(m["id"]) for m in modules if isinstance(m, dict) and m.get("id")
        )
        raise ValueError(
            f"[E161] Unknown module id '{module_id}' in the saved profile "
            f"(known module ids: {', '.join(known) or 'none'})."
        )
    current: Any = module_entry.get("config")
    if current is None:
        current = {}
    for segment in config_path[:-1]:
        if not isinstance(current, dict):
            raise ValueError(
                f"[E161] Config path '{dotted_path}' of module '{module_id}' "
                f"traverses a non-scalar value at '{segment}'; only scalar leaf "
                "paths can be overridden."
            )
        if segment not in current:
            current = {}
            break
        current = current[segment]
    if not isinstance(current, dict):
        raise ValueError(
            f"[E161] Config path '{dotted_path}' of module '{module_id}' traverses "
            "a non-scalar value; only scalar leaf paths can be overridden."
        )
    existing = current.get(config_path[-1])
    if isinstance(existing, (dict, list)):
        raise ValueError(
            f"[E161] Config path '{dotted_path}' of module '{module_id}' addresses "
            f"a non-scalar value ({type(existing).__name__}); only scalar leaf "
            "paths can be overridden."
        )
    secret_values = resolved_secret_values(
        env_file=str(resolve_env_file_path(profile_path))
    )
    if raw_value in secret_values.values():
        raise ValueError(
            f"[E161] Value for '{key}' matches a resolved secret value; store a "
            "'secrets.<alias>' reference instead, never the value itself."
        )
    return _coerce_module_override_value(raw_value, existing, key)


def load_allowed_get_sources() -> list[str]:
    """Return the trusted `cds get`/`cds list --remote` sources (#849).

    `CDS_GET_ALLOWED_SOURCES` wins over the project's `get.allowedSources`
    setting; both are comma-separated `owner` or `owner/repo` entries. An empty
    result means no allowlist is enforced. A blank environment value is
    ignored, but `CDS_GET_ALLOWED_SOURCES=*` explicitly allows any source for
    a single run, overriding a saved allowlist.
    """
    env_sources = parse_allowed_sources(os.environ.get("CDS_GET_ALLOWED_SOURCES"))
    if env_sources:
        return env_sources
    saved = _config_value("get.allowedSources")
    return parse_allowed_sources(saved if isinstance(saved, str) else None)


def load_saved_profile() -> str | None:
    """Return the profile name saved via `cds use`, if any."""
    profile = _read_config().get("profile")
    return profile if isinstance(profile, str) and profile else None


def save_profile(profile: str) -> Path:
    """Persist `profile` as the default for this project. Returns the config path.

    Raises ConfigIOError if the config file cannot be written.
    """
    data = _read_config()
    data["profile"] = profile
    return _write_config(data)


def clear_saved_profile() -> bool:
    """Remove a previously saved default profile. Returns True if one was cleared.

    Raises ConfigIOError if the config file cannot be updated/removed.
    """
    data = _read_config()
    if "profile" not in data:
        return False
    del data["profile"]
    _write_config(data)
    return True


def set_config_value(key: str, value: Any, config_path: Path | None = None) -> Path:
    """Set a supported project setting and return the config file path.

    For `module.<id>.config.<path>` keys (issue #1220) `value` is the already
    coerced scalar produced by _validate_module_override_setting(); the key is
    stored as a nested mapping under the "module" key. `config_path` targets a
    different file than the default `.cds/config.json` (used for the shared
    `cds.shared.json` via `--shared`).
    """
    data = _read_config(config_path)
    if key == "profile":
        data["profile"] = value
    elif key == "environment":
        data["environment"] = value
    elif key == "security.strict":
        security = data.setdefault("security", {})
        if not isinstance(security, dict):
            raise ConfigIOError("Config key 'security' must be a mapping.")
        security["strict"] = value == "true"
    elif key == "image.source":
        image = data.setdefault("image", {})
        if not isinstance(image, dict):
            raise ConfigIOError("Config key 'image' must be a mapping.")
        image["source"] = value
    elif key == "target":
        data["target"] = value
    elif key == "audit.enabled":
        audit = data.setdefault("audit", {})
        if not isinstance(audit, dict):
            raise ConfigIOError("Config key 'audit' must be a mapping.")
        audit["enabled"] = value == "true"
    elif key == "get.allowedSources":
        get_settings = data.setdefault("get", {})
        if not isinstance(get_settings, dict):
            raise ConfigIOError("Config key 'get' must be a mapping.")
        get_settings["allowedSources"] = value
    elif key.startswith("module."):
        # generic dotted set from the config root: module.<id>.config.<path>
        parts = key.split(".")
        node: Any = data
        for part in parts[:-1]:
            if not isinstance(node, dict):
                raise ConfigIOError(
                    f"Config key '{key}' conflicts with a non-mapping value."
                )
            child = node.setdefault(part, {})
            if not isinstance(child, dict):
                raise ConfigIOError(
                    f"Config key '{key}' conflicts with a non-mapping value."
                )
            node = child
        node[parts[-1]] = value
    else:
        raise ValueError(f"Unknown config key '{key}'.")
    return _write_config(data, config_path)


def unset_config_value(key: str, config_path: Path | None = None) -> bool:
    """Remove a supported project setting."""
    data = _read_config(config_path)
    if key == "profile" or key == "environment":
        if key not in data:
            return False
        del data[key]
    elif key == "security.strict":
        security = data.get("security")
        if not isinstance(security, dict) or "strict" not in security:
            return False
        del security["strict"]
        if not security:
            del data["security"]
    elif key == "image.source":
        image = data.get("image")
        if not isinstance(image, dict) or "source" not in image:
            return False
        del image["source"]
        if not image:
            del data["image"]
    elif key == "target":
        if "target" not in data:
            return False
        del data["target"]
    elif key == "audit.enabled":
        audit = data.get("audit")
        if not isinstance(audit, dict) or "enabled" not in audit:
            return False
        del audit["enabled"]
        if not audit:
            del data["audit"]
    elif key == "get.allowedSources":
        get_settings = data.get("get")
        if not isinstance(get_settings, dict) or "allowedSources" not in get_settings:
            return False
        del get_settings["allowedSources"]
        if not get_settings:
            del data["get"]
    elif key.startswith("module."):
        parts = key.split(".")
        node: Any = data
        for part in parts[:-1]:
            if not isinstance(node, dict) or part not in node:
                return False
            node = node[part]
        if not isinstance(node, dict) or parts[-1] not in node:
            return False
        del node[parts[-1]]
        # prune parent mappings left empty by the removal (down to the root)
        for index in range(len(parts) - 2, -1, -1):
            parent: Any = data
            for part in parts[:index]:
                parent = parent[part]
            child = parent[parts[index]]
            if isinstance(child, dict) and not child:
                del parent[parts[index]]
            else:
                break
    else:
        raise ValueError(f"Unknown config key '{key}'.")
    _write_config(data, config_path)
    return True


def _resolve_profile_for_config(profile: str) -> str:
    resolved = resolve_profile_path(profile)
    if not Path(resolved).is_file():
        raise ValueError(
            f"Profile '{profile}' could not be found (looked for {resolved})."
        )

    profile_root = get_profiles_root()
    if profile_root.is_file() and Path(resolved).resolve() == profile_root.resolve():
        expected_names = {profile_root.stem, profile_root.parent.name}
        given_matches_file = Path(profile).resolve() == profile_root.resolve()
        if profile not in expected_names and not given_matches_file:
            raise ValueError(
                f"CDS_PROFILE_PATH points to a single profile file ({profile_root}); "
                f"'{profile}' does not identify it. Pass the file path directly, "
                f"or use '{profile_root.stem}' or '{profile_root.parent.name}'."
            )
    return resolved


def _validate_environment_setting(environment: str) -> None:
    saved_profile = load_saved_profile()
    if not saved_profile:
        raise ValueError(
            "Cannot set environment without a saved default profile. "
            "Run `cds use <profile>` or `cds config set profile <profile>` first."
        )
    try:
        profile_path = resolve_profile_path(saved_profile)
    except ValueError as exc:
        raise ValueError(
            "Cannot set environment: the saved default profile could not be resolved."
        ) from exc
    profile, _, diagnostics = resolve_profile(profile_path, environment)
    if profile is None or has_errors(diagnostics):
        details = "; ".join(d.message for d in diagnostics if d.level == "error")
        raise ValueError(
            details or "The environment could not be resolved for the saved profile."
        )


def _resolve_profile_root(profile_root: Path) -> str | None:
    """
    Resolve an ambient profiles root (CDS_PROFILE_PATH, or the default
    "profiles/" directory) with no explicit profile argument. Returns None if
    `profile_root` doesn't unambiguously resolve to a single profile.
    """
    if profile_root.is_file():
        return str(profile_root.resolve())

    direct_profile = profile_root / "profile.yaml"
    if direct_profile.exists():
        return str(direct_profile.resolve())

    if profile_root.is_dir():
        subdirs = [
            directory
            for directory in sorted(profile_root.iterdir())
            if directory.is_dir() and (directory / "profile.yaml").exists()
        ]
        if len(subdirs) == 1:
            return str((subdirs[0] / "profile.yaml").resolve())

    # profile_root may be set to a bare profile name rather than a path.
    # Try resolving it as a name under the default profiles/ directory.
    default_root = find_project_root() / "profiles"
    if default_root.resolve() != profile_root.resolve():
        name_candidate = default_root / profile_root.name / "profile.yaml"
        if name_candidate.exists():
            return str(name_candidate.resolve())

    return None


def resolve_profile_path(profile: str | None) -> str:
    profile_root = get_profiles_root()

    if profile:
        candidate = Path(profile)
        if candidate.is_file():
            return str(candidate.resolve())

        if candidate.suffix == ".yaml":
            return str(candidate.resolve())

        if candidate.is_dir():
            direct_profile = candidate / "profile.yaml"
            if direct_profile.exists():
                return str(direct_profile.resolve())

            subdirs = [
                directory
                for directory in sorted(candidate.iterdir())
                if directory.is_dir() and (directory / "profile.yaml").exists()
            ]
            if len(subdirs) == 1:
                return str((subdirs[0] / "profile.yaml").resolve())

        if profile_root.is_file():
            return str(profile_root.resolve())

        candidate_by_name = profile_root / profile / "profile.yaml"
        candidate_file = profile_root / f"{profile}.yaml"

        if candidate_by_name.exists():
            return str(candidate_by_name.resolve())
        if candidate_file.exists():
            return str(candidate_file.resolve())

        # CDS_PROFILE_PATH may have been set to a profile name rather than a
        # profiles root directory. Fall back to the default "profiles/" root so
        # that an explicit profile name still resolves correctly.
        default_root = find_project_root() / "profiles"
        if default_root.resolve() != profile_root.resolve():
            default_by_name = default_root / profile / "profile.yaml"
            default_by_file = default_root / f"{profile}.yaml"
            if default_by_name.exists():
                return str(default_by_name.resolve())
            if default_by_file.exists():
                return str(default_by_file.resolve())

        return str(candidate_by_name.resolve())

    # No profile argument provided. Resolution order:
    #   1. CDS_PROFILE_PATH, if explicitly set for this invocation. Env vars
    #      are per-invocation and reflect the current session more reliably
    #      than a persisted, gitignored default that's easy to forget about.
    #      This matches common CLI precedence (env var overrides persisted
    #      config, e.g. AWS CLI, Azure CLI) -- and was previously inverted
    #      here, with the saved default silently winning over the env var.
    #   2. The saved default from `cds use <profile>`.
    #   3. The single profile under the default profiles/ directory, if
    #      there is exactly one (also the fallback when CDS_PROFILE_PATH is
    #      unset, since profile_root defaults to "profiles").
    env_profile_path = os.getenv("CDS_PROFILE_PATH")
    if env_profile_path:
        resolved_from_env = _resolve_profile_root(Path(env_profile_path).expanduser())
        if resolved_from_env:
            return resolved_from_env
        print(
            f"WARNING CDS_PROFILE_PATH={env_profile_path!r} did not resolve to a single profile; "
            "falling back to saved default.",
            file=sys.stderr,
        )

    saved_profile = load_saved_profile()
    if saved_profile:
        resolved_saved_profile = resolve_profile_path(saved_profile)
        if not Path(resolved_saved_profile).is_file():
            raise ValueError(
                f"Saved default profile '{saved_profile}' no longer resolves to a file "
                f"(looked for {resolved_saved_profile}). Run `cds use --clear` to remove it, "
                "or `cds use <profile>` to save a new default."
            )
        return resolved_saved_profile

    resolved_default = _resolve_profile_root(profile_root)
    if resolved_default:
        return resolved_default

    raise ValueError(
        "No profile specified. Either provide a profile argument, run `cds use <profile>` "
        "to save a default, or set CDS_PROFILE_PATH to a profile file or directory "
        "containing a single profile."
    )


def resolve_env_file_path(profile_path: str) -> Path:
    """
    Resolve the default .env location for a profile.

    Preferred location is alongside profile.yaml. For backward compatibility,
    falls back to project-root .env when profile-local .env is absent.
    """
    profile_env = Path(profile_path).resolve().parent / ".env"
    if profile_env.exists():
        return profile_env

    project_env = resolve_project_root(profile_path) / ".env"
    return project_env


def list_profiles(profile_root: Path | None = None) -> list[str]:
    profile_root = profile_root if profile_root is not None else get_profiles_root()
    profiles: list[str] = []

    if profile_root.is_file():
        profiles.append(str(profile_root))
        return profiles

    if not profile_root.exists():
        return profiles

    if (profile_root / "profile.yaml").exists():
        profiles.append(profile_root.name or ".")

    for directory in sorted(profile_root.iterdir()):
        if directory.is_dir() and (directory / "profile.yaml").exists():
            profiles.append(directory.name)

    return profiles


def list_modules(module_root: Path | None = None) -> list[str]:
    module_root = module_root if module_root is not None else get_modules_root()
    modules: list[str] = []

    if module_root.is_file():
        return [str(module_root)]

    if not module_root.exists():
        return modules

    for module_file in sorted(module_root.rglob("module.yaml")):
        try:
            modules.append(module_file.parent.relative_to(module_root).as_posix())
        except ValueError:
            modules.append(str(module_file.parent))

    return modules


@contextmanager
def _resolve_list_source_roots(
    remote: str | None,
    ref: str | None,
    local: str | None,
    cli_version: str | None = None,
):
    """Yield the (profiles_root, modules_root) pair `cds list` should scan.

    With no --remote/--local, this is just the local project's roots. With
    either given, reuse `cds get`'s own source-repository resolution
    (download-and-extract for --remote, validate-in-place for --local) so
    `cds list ... --remote/--local` inspects the same repository `cds get`
    would fetch from, without requiring a prior fetch (#500).
    """
    if remote is None and local is None:
        yield get_profiles_root(), get_modules_root()
        return
    with _prepare_source_repository(
        remote,
        ref,
        local,
        allowed_sources=load_allowed_get_sources(),
        cli_version=cli_version,
    ) as source_repo:
        yield source_repo / "profiles", source_repo / "modules"


def _add_profile_arg(subparser: argparse.ArgumentParser) -> None:
    action = subparser.add_argument(
        "profile",
        nargs="?",
        help=(
            "Profile to use. Accepts a profile name (e.g. local-dagster-postgres-superset), "
            "a path to a profile.yaml file, or a path to a profiles root directory. "
            "When omitted, resolution falls back in order to: CDS_PROFILE_PATH if set, "
            "then the default profile saved via `cds use <profile>`, then the single "
            "profile under profiles/ if there is exactly one. "
            "CDS_PROFILE_PATH accepts the same forms: a profile name, a profile file path, "
            "or a profiles root directory."
        ),
    )
    if argcomplete is not None:
        action.completer = profile_completer  # type: ignore[attr-defined]


def _add_remote_source_args(subparser: argparse.ArgumentParser) -> None:
    """Add the same --remote/--ref/--local source-repository selection args
    `cds get` already exposes, so `cds list` can inspect a repository other
    than the local one before running `cds get` against it (#500)."""
    subparser.add_argument(
        "--remote",
        help=(
            "GitHub repository to inspect, as 'owner/repo' or a github.com URL "
            "(default: the local repository; ignored unless --remote or --local is given)"
        ),
    )
    subparser.add_argument(
        "--ref",
        default=None,
        help=(
            "Branch, tag, or commit to inspect --remote at (default: the release "
            "tag matching the installed cds version, e.g. v0.15.0, falling back "
            "to main when that tag does not exist)"
        ),
    )
    subparser.add_argument(
        "--local",
        help=(
            "Use an existing local directory as the source repository instead of "
            "the current project (mutually exclusive with --remote/--ref)"
        ),
    )


def _add_environment_arg(subparser: argparse.ArgumentParser) -> None:
    subparser.add_argument(
        "--environment",
        "-e",
        default=argparse.SUPPRESS,
        help=(
            "Environment overlay to apply, e.g. dev or prod. Merges "
            "profiles/<name>/environments/<environment>.yaml over the base "
            "profile before resolving. Omit to use the base profile unchanged."
        ),
    )


def _add_hardened_arg(subparser: argparse.ArgumentParser) -> None:
    subparser.add_argument(
        "--hardened",
        action="store_true",
        help=(
            "Override config.image.variant to the Alpine-hardened build for any "
            "module whose configSchema exposes an image.variant option (currently "
            "only modules/orchestration/dagster), without editing the profile YAML. "
            "Modules without that config option are left unchanged."
        ),
    )


def _add_image_source_arg(subparser: argparse.ArgumentParser) -> None:
    subparser.add_argument(
        "--image-source",
        choices=["build", "registry"],
        default=None,
        help=(
            "Override config.image.source for any module whose configSchema "
            "exposes an image.source option (currently "
            "modules/orchestration/dagster and modules/bi/superset), without "
            'editing the profile YAML. "registry" pulls the published, '
            "scanned, and signed image instead of building locally, using "
            "each module's schema-pinned default tag unless the profile sets "
            "config.image.tag explicitly. Modules without that config option "
            "are left unchanged. Falls back to `cds config get image.source` "
            "(see `cds config set image.source registry`) when omitted."
        ),
    )


def _add_target_arg(subparser: argparse.ArgumentParser, help_text: str) -> None:
    subparser.add_argument(
        "--target",
        choices=["compose", "helm"],
        default=None,
        help=(
            f"{help_text} Falls back to `cds config get target` (see "
            "`cds config set target helm`) when omitted, and to 'compose' "
            "if that isn't set either."
        ),
    )


def _collect_profile_env_vars(
    profile_path: str, environment: str | None = None
) -> tuple[list[str], set[str]]:
    """Return (sorted env var names, subset that are true secrets).

    Env vars declared under `spec.secrets.values` hold sensitive values (passwords,
    keys) and always default to a placeholder. Env vars only referenced elsewhere in
    the profile (e.g. `${CDS_ANALYTICS_DB_NAME}`) are typically non-sensitive
    identifiers like database/user names, so callers can fill in friendlier defaults
    for them instead of a placeholder.
    """
    # Always resolve via cli.overlay so a profile's `extends` chain (and, if
    # selected, --environment overlay) is applied; environment=None still
    # resolves extends via resolve_extends() (lighter than resolve_profile(),
    # which also runs full validate_loaded_profile()).
    if environment is not None:
        profile, _, diags = resolve_profile(profile_path, environment)
    else:
        profile, _, diags = resolve_extends(profile_path)
    if profile is None:
        error_messages = [d.format() for d in diags if d.level == "error"]
        raise ValueError(
            "Could not load profile: " + "; ".join(error_messages or ["unknown error"])
        )

    secret_env_vars: set[str] = set()
    spec = profile.get("spec", {})
    values = spec.get("secrets", {}).get("values", {})
    if isinstance(values, dict):
        for secret_name, secret_def in values.items():
            if not isinstance(secret_def, dict):
                continue
            env_name = secret_def.get("env")
            if isinstance(env_name, str) and env_name:
                secret_env_vars.add(env_name)
            else:
                raise ValueError(f'Secret "{secret_name}" is missing a valid env name.')

    env_vars = set(secret_env_vars) | _find_profile_env_references(spec)

    if not env_vars:
        raise ValueError("No environment variables were found in the profile.")

    return sorted(env_vars), secret_env_vars


def _find_profile_env_references(value) -> set[str]:
    if isinstance(value, dict):
        references: set[str] = set()
        for nested in value.values():
            references.update(_find_profile_env_references(nested))
        return references
    if isinstance(value, list):
        references = set()
        for nested in value:
            references.update(_find_profile_env_references(nested))
        return references
    if isinstance(value, str):
        return set(re.findall(r"\$\{(CDS_[A-Z0-9_]+)\}", value))
    return set()


def _default_env_value(env_name: str, is_secret: bool) -> str:
    """Best-effort friendly default for a non-secret env var, else the change-me placeholder."""
    if not is_secret:
        # e.g. CDS_ANALYTICS_DB_NAME / CDS_ANALYTICS_DB_USER -> "analytics"
        match = re.match(r"^CDS_([A-Z0-9]+)_DB_(?:NAME|USER)$", env_name)
        if match:
            return match.group(1).lower()
        # host-publish ports of the local stack profile keep their defaults
        port_defaults = {
            "CDS_POSTGRES_PORT": "5432",
            "CDS_KEYDB_PORT": "6379",
            "CDS_DAGSTER_WEB_PORT": "3000",
            "CDS_SUPERSET_WEB_PORT": "8088",
        }
        if env_name in port_defaults:
            return port_defaults[env_name]
    return "change-me"


def _write_env_file(
    output_path: Path,
    env_vars: list[str],
    secret_env_vars: set[str],
    profile_path: str,
    force: bool,
) -> None:
    if output_path.exists() and not force:
        raise FileExistsError(
            f"Refusing to overwrite existing file: {output_path}. Use --force to overwrite."
        )

    lines = [
        "# Generated by cds init",
        f"# Source profile: {profile_path}",
        "",
    ]
    lines.extend(
        f"{env_name}={_default_env_value(env_name, env_name in secret_env_vars)}"
        for env_name in env_vars
    )
    lines.append("")
    _atomic_write(output_path, "\n".join(lines))
    # Holds secrets: keep it owner-only even if _atomic_write's temp-file
    # creation ever changes (CDS-SEC-032). No-op semantics on Windows.
    if os.name != "nt":
        output_path.chmod(0o600)


def _cds_version() -> str:
    """Resolve the installed CDS CLI version."""
    try:
        return _package_version("composable-data-stack")
    except PackageNotFoundError:
        return "unknown"


def _completion_instructions(shell: str) -> str:
    """Return copy-pasteable shell setup instructions for cds tab-completion."""
    preamble = (
        "# cds does not modify your shell config automatically (same as kubectl, docker,\n"
        "# gh, and az completion). Copy the steps below into your shell yourself:"
    )
    if shell == "powershell":
        install_step = (
            "# 1. Install argcomplete (skip if already installed):\n"
            "python -m pip install argcomplete"
        )
        setup_step = (
            "# 2. Add to your PowerShell profile ($PROFILE), then restart your shell "
            "(or `. $PROFILE`):\n"
            "register-python-argcomplete --shell powershell cds | Out-String | Invoke-Expression"
        )
        return f"{preamble}\n\n{install_step}\n\n{setup_step}"

    install_step = (
        "# 1. Install argcomplete (skip if already installed):\n"
        "python3 -m pip install argcomplete"
    )
    if shell == "zsh":
        setup_step = (
            "# 2. Add to ~/.zshrc, then restart your shell (or `source ~/.zshrc`):\n"
            "autoload -U bashcompinit\n"
            "bashcompinit\n"
            'eval "$(register-python-argcomplete cds)"'
        )
    else:
        setup_step = (
            "# 2. Add to ~/.bashrc, then restart your shell (or `source ~/.bashrc`):\n"
            'eval "$(register-python-argcomplete cds)"'
        )
    return f"{preamble}\n\n{install_step}\n\n{setup_step}"


def _is_id_keyed_list(value: Any) -> bool:
    """True if every element is a mapping with a stable "id" key (e.g. spec.modules)."""
    return bool(value) and all(
        isinstance(item, dict) and "id" in item for item in value
    )


def _diff_values(
    path: str, a: Any, b: Any, changes: list[tuple[str, str, Any, Any]]
) -> None:
    """
    Recursively compare two resolved profile values and append (path, kind, old,
    new) tuples to changes, kind is one of "added", "removed", "changed".

    Dicts are compared key-by-key. Lists are compared by id instead of position
    (matching cli.overlay's merge semantics, so reordering module entries alone
    is not reported as a change) only when *every* element on *both* sides is a
    mapping with a stable "id" key (e.g. spec.modules). Any list where at least
    one element on either side lacks an "id" falls back to whole-list equality
    comparison, so a heterogeneous list (some entries with "id", some without)
    is still reported in full instead of silently dropping the id-less entries.
    """
    if isinstance(a, dict) and isinstance(b, dict):
        for key in sorted(set(a) | set(b)):
            child_path = f"{path}.{key}" if path else key
            if key not in a:
                changes.append((child_path, "added", None, b[key]))
            elif key not in b:
                changes.append((child_path, "removed", a[key], None))
            else:
                _diff_values(child_path, a[key], b[key], changes)
        return

    if (
        isinstance(a, list)
        and isinstance(b, list)
        and _is_id_keyed_list(a)
        and _is_id_keyed_list(b)
    ):
        a_by_id = {
            item["id"]: item for item in a if isinstance(item, dict) and "id" in item
        }
        b_by_id = {
            item["id"]: item for item in b if isinstance(item, dict) and "id" in item
        }
        for module_id in sorted(set(a_by_id) | set(b_by_id)):
            child_path = f"{path}[{module_id}]"
            if module_id not in a_by_id:
                changes.append((child_path, "added", None, b_by_id[module_id]))
            elif module_id not in b_by_id:
                changes.append((child_path, "removed", a_by_id[module_id], None))
            else:
                _diff_values(
                    child_path, a_by_id[module_id], b_by_id[module_id], changes
                )
        return

    if a != b:
        changes.append((path, "changed", a, b))


def _unverifiable_image_finding(message: str) -> dict[str, Any]:
    return {
        "rule_id": "CDS-VER-004",
        "severity": "high",
        "module": "<profile>",
        "message": message,
        "path": "spec.modules",
        "value": None,
        "recommendation": [
            "Fix the plan/render errors so image verification can run.",
            "Re-run cds security --verify-images after fixing the profile.",
        ],
    }


_UNCATEGORIZED_LABEL = "uncategorized"


def _filter_findings_by_category(
    findings: list[dict[str, Any]], categories: list[str] | None
) -> list[dict[str, Any]]:
    """
    Restrict findings to the given compliance control categories.

    Every finding source (the declarative rule-set engine, scan_k8s_security,
    image verification) tags its findings with a "category" at generation
    time (see cli.security.run_security_validation(), cli.k8s_security,
    cli.image_verification), so this is a uniform key lookup; there is no
    remaining source of genuinely uncategorized findings today, but a
    missing "category" is still treated as excluded rather than raising, in
    case a future finding source doesn't set one.
    """
    if not categories:
        return findings
    wanted = set(categories)
    return [f for f in findings if f.get("category") in wanted]


def _group_findings_by_category(
    findings: list[dict[str, Any]],
) -> dict[str, list[dict[str, Any]]]:
    """
    Group findings by their compliance control category, preserving each
    group's existing (severity/rule_id/...) ordering. A finding without a
    "category" is grouped under "uncategorized" rather than dropped, as a
    defensive fallback (see _filter_findings_by_category()); in practice
    every current finding source sets one.
    """
    grouped: dict[str, list[dict[str, Any]]] = {}
    for finding in findings:
        grouped.setdefault(finding.get("category") or _UNCATEGORIZED_LABEL, []).append(
            finding
        )
    return dict(sorted(grouped.items()))


def _category_heading(category: str) -> str:
    """
    Render a "== <label> (<category>) ==" heading for --group-by-category,
    falling back to just "== <category> ==" for the uncategorized bucket,
    which has no COMPLIANCE_CATEGORIES entry.
    """
    entry = COMPLIANCE_CATEGORIES.get(category)
    if entry is None:
        return f"== {category} =="
    label, _rationale = entry
    return f"== {label} ({category}) =="


NIS2_REPORT_DISCLAIMER = (
    "This report groups CDS's own `cds security` findings by NIS2/Cyberbeveiligingswet "
    "Article 21(2) measure. It is a readiness aid, not a legal compliance or conformity "
    "certification -- confirm applicability against your own regulatory obligations. See "
    "docs/nis2-cyberbeveiligingswet-scope.md for the full gap analysis, including measures "
    "(b), (e), (f), (g) that are out of CDS's product scope entirely."
)


def _group_findings_by_nis2_measure(
    findings: list[dict[str, Any]],
) -> list[tuple[str, str, str | None, list[dict[str, Any]]]]:
    """
    Group findings into NIS2 Article 21(2) measure (a)-(j) buckets, in that
    fixed article order (not alphabetized, unlike --group-by-category),
    using the NIS2_ARTICLE_21_MEASURES mapping. A finding whose category
    maps to more than one measure (e.g. `access-control` maps to both (i)
    and (j) today) appears under each; a finding whose category maps to
    none of them is omitted here (every complianceCategory value maps to
    at least one measure today).
    """
    by_category: dict[str, list[dict[str, Any]]] = {}
    for finding in findings:
        by_category.setdefault(finding.get("category"), []).append(finding)

    groups: list[tuple[str, str, str | None, list[dict[str, Any]]]] = []
    for letter, title, categories, note in NIS2_ARTICLE_21_MEASURES:
        measure_findings: list[dict[str, Any]] = []
        for category in categories:
            measure_findings.extend(by_category.get(category, []))
        measure_findings.sort(
            key=lambda f: (
                SEVERITY_ORDER.get(f["severity"], 99),
                f["rule_id"],
                f["module"],
                f["path"],
            )
        )
        groups.append((letter, title, note, measure_findings))
    return groups


def _nis2_measure_heading(letter: str, title: str) -> str:
    return f"== ({letter}) {title} =="


def _maybe_check_pinned_image_digests(
    diagnostics: list[Diagnostic],
    profile_path: str,
    environment: str | None,
    check_flag: bool,
) -> list[Diagnostic]:
    """
    Appends pinned-image digest staleness warnings (W100, issue #736) when
    the check is enabled via --check-image-digests or
    CDS_CHECK_IMAGE_DIGESTS=1. Skipped whenever not enabled, or when the
    profile already failed validation, so this stays a pure addition on top
    of an otherwise-passing profile and never turns a validation failure
    into a network call.
    """
    if not image_digest_check_enabled(check_flag) or has_errors(diagnostics):
        return diagnostics
    profile, _, resolve_diags = resolve_profile(profile_path, environment)
    if profile is None or has_errors(resolve_diags):
        return diagnostics
    module_instances, load_diags = load_module_instances(Path(profile_path), profile)
    if has_errors(load_diags):
        return diagnostics
    return diagnostics + validate_pinned_image_digests(module_instances)


def _run_image_verification(
    profile_path: str,
    environment: str | None,
    compose_yaml: str | None = None,
    profile_class: str | None = None,
    policy: ImagePolicy | None = None,
    render_failed: bool = False,
) -> list[dict[str, Any]]:
    """
    Verify service images against the CDS image policy.

    When the caller has already planned and rendered the profile (e.g. the
    `cds security` stage), pass the rendered `compose_yaml` (and the
    matching `profile_class`/`policy`) so this skips the redundant
    plan/render (#336). When the caller already tried and failed to render,
    pass `render_failed=True` to fail closed without re-rendering. Without
    either, this does its own best-effort plan+render.

    Verification runs in "full" mode: static supply-chain checks plus
    cosign-based signature/provenance verification (or the signed-images
    fixture when available for offline verification). Fails closed with a
    high-severity finding when verification was requested but cannot run.
    """
    if render_failed:
        return [
            _unverifiable_image_finding(
                "Image verification could not run because rendering failed"
            )
        ]

    if compose_yaml is not None:
        if policy is None:
            policy = load_policy_from_env(
                profile_class or "local", mode_override="full"
            )
        try:
            return verify_images(compose_yaml, policy, fixture=default_fixture_path())
        except Exception as e:
            print(
                Diagnostic(
                    level="error",
                    code="E095",
                    message=f"Image verification failed unexpectedly: {e}",
                    path="spec.modules",
                ).format(),
                file=sys.stderr,
            )
            return [
                _unverifiable_image_finding(
                    f"Image verification failed unexpectedly: {e}"
                )
            ]

    try:
        profile, _, _ = resolve_profile(profile_path, environment)
        env_file = str(resolve_env_file_path(profile_path))
        plan, plan_diags = build_plan(
            profile_path, env_file=env_file, environment=environment
        )
        if has_errors(plan_diags) or plan is None:
            print_diagnostics(plan_diags)
            print("Cannot verify images because plan generation failed.")
            return [
                _unverifiable_image_finding(
                    "Image verification could not run because plan generation failed"
                )
            ]
        compose_yaml, render_diags = render_compose(plan, env_file=env_file)
        if has_errors(render_diags):
            print_diagnostics(render_diags)
            print("Cannot verify images because render failed.")
            return [
                _unverifiable_image_finding(
                    "Image verification could not run because rendering failed"
                )
            ]
        profile_class = infer_profile_class(profile) if profile is not None else "local"
        policy = load_policy_from_env(profile_class, mode_override="full")
        return verify_images(compose_yaml, policy, fixture=default_fixture_path())
    except Exception as e:
        print(
            Diagnostic(
                level="error",
                code="E095",
                message=f"Image verification failed unexpectedly: {e}",
                path="spec.modules",
            ).format(),
            file=sys.stderr,
        )
        return [
            _unverifiable_image_finding(f"Image verification failed unexpectedly: {e}")
        ]


def _render_helm_chart(plan, output_dir, force, env_file=None):
    """
    Render the Helm chart for a plan and report where it landed.

    Returns (exit_code, diagnostics). The chart is a directory, so unlike the
    compose target this refuses to write over existing unrelated content unless
    the caller passes --force.
    """
    target_dir = Path(output_dir).resolve()
    if target_dir.exists() and not target_dir.is_dir():
        if not force:
            print(
                f"ERROR Helm output path {target_dir} exists and is not a directory. Pass --force to replace it."
            )
            return 1, []
    elif target_dir.exists() and any(target_dir.iterdir()) and not force:
        # A chart CDS itself produced is safe to refresh; anything else is not.
        if not (target_dir / "Chart.yaml").is_file():
            print(
                f"ERROR Output directory {target_dir} is not empty and does not look "
                "like a CDS-generated chart. Pass --force to overwrite it."
            )
            return 1, []
    files, diags = render_helm(plan, output_dir=str(target_dir), env_file=env_file)
    return 0, diags


_UPDATE_NOTICE_SUPPRESSING_ARGS = frozenset(
    {
        "-h",
        "--help",
        "-v",
        "--version",
    }
)


_LOGGER = logging.getLogger(__name__)


def _maybe_notify_update() -> None:
    try:
        argv_tail = sys.argv[1:]
        if argv_tail[:1] == [
            "check-update"
        ] or not _UPDATE_NOTICE_SUPPRESSING_ARGS.isdisjoint(argv_tail):
            return
        update_check.maybe_notify(_cds_version())
    except Exception:
        _LOGGER.debug("Automatic update notice failed", exc_info=True)


_REDACTED_OUTPUT_COMMANDS = frozenset({"validate", "plan", "test", "security"})
_output_redaction: tuple[Any, Any, set[str]] | None = None


def _install_output_redaction(args: argparse.Namespace) -> None:
    """CDS-SEC-071: redact resolved secret values from this command's stdout/stderr.

    Runs for commands that print plans, diagnostics or findings, unless the
    user explicitly asked for unredacted output with --reveal-secrets.
    Failing to work out the secret set must not leave output unprotected, so
    it falls back to the secret-named CDS_* variables alone.
    """
    global _output_redaction
    if args.command not in _REDACTED_OUTPUT_COMMANDS or getattr(
        args, "reveal_secrets", False
    ):
        return
    declared: set[str] = set()
    env_file = None
    try:
        # The command resolves the profile itself and prints any warning;
        # don't print it a second time from this pre-pass.
        with contextlib.redirect_stdout(io.StringIO()):
            profile_path = resolve_profile_path(args.profile)
            env_file = str(resolve_env_file_path(profile_path))
            declared = _collect_profile_env_vars(
                profile_path, getattr(args, "environment", None)
            )[1]
    except Exception:  # noqa: BLE001 - redaction must never break the command itself
        _LOGGER.debug(
            "Could not collect declared secrets for output redaction", exc_info=True
        )
    secret_values = resolved_secret_values(declared, env_file)
    if not secret_values:
        return
    hits: set[str] = set()
    _output_redaction = (sys.stdout, sys.stderr, hits)
    sys.stdout = RedactingStream(sys.stdout, secret_values, hits)
    sys.stderr = RedactingStream(sys.stderr, secret_values, hits)


def _finish_output_redaction() -> None:
    global _output_redaction
    if _output_redaction is None:
        return
    original_stdout, original_stderr, hits = _output_redaction
    _output_redaction = None
    for stream in (sys.stdout, sys.stderr):
        if isinstance(stream, RedactingStream):
            stream.finish()
        else:
            stream.flush()
    sys.stdout, sys.stderr = original_stdout, original_stderr
    if hits:
        print(
            Diagnostic(
                level="warning",
                code=CLI_OUTPUT_REDACTED_CODE,
                message=(
                    "[CDS-SEC-071] Output contained the resolved value of "
                    f"{', '.join(sorted(hits))}; it was redacted. Find where the literal "
                    "value is being copied into config and use a secrets.<alias> reference instead."
                ),
                path="cli-output",
            ).format(),
            file=sys.stderr,
        )


def main() -> int:
    try:
        return _run()
    finally:
        _finish_output_redaction()
        _maybe_notify_update()


def _run() -> int:
    # Load .env file if it exists
    load_env_file()

    parser = argparse.ArgumentParser(
        prog="cds",
        description=(
            "Composable Data Stack (CDS): a compiler and CLI for declarative data "
            "platforms. Define reusable modules (orchestrators, warehouses, BI tools, "
            "caches, secrets providers) and wire them together in a profile; cds "
            "validates, plans, and renders the stack to Docker Compose or Helm."
        ),
    )
    parser.add_argument(
        "-v",
        "--version",
        action="version",
        version=f"%(prog)s {_cds_version()}",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    validate_parser = subparsers.add_parser("validate", help="Validate a profile")
    _add_profile_arg(validate_parser)
    _add_environment_arg(validate_parser)
    _add_target_arg(validate_parser, "Validate target-specific requirements.")
    validate_parser.add_argument(
        "--check-image-digests",
        action="store_true",
        help=(
            "Warn when a pinned image digest is behind the digest currently "
            "published for that tag (W100). Requires network access; off by "
            "default (also enabled via CDS_CHECK_IMAGE_DIGESTS=1)."
        ),
    )

    generate_profile_parser = subparsers.add_parser(
        "generate-profile",
        help="Persist a runtime-generated profile document to profiles/<name>/profile.yaml",
    )
    generate_profile_parser.add_argument(
        "input",
        help="Path to a JSON or YAML file containing the profile document, or '-' to read from stdin",
    )
    generate_profile_parser.add_argument(
        "--name",
        help="Profile directory name (default: profile['metadata']['name'])",
    )
    generate_profile_parser.add_argument(
        "--force",
        action="store_true",
        help="Overwrite an existing profiles/<name>/profile.yaml",
    )

    compose_profile_parser = subparsers.add_parser(
        "compose-profile",
        help="Merge a module instance into an existing profile, resolving contract bindings and secrets",
    )
    _add_profile_arg(compose_profile_parser)
    compose_profile_parser.add_argument(
        "--add-module",
        required=True,
        help=(
            "Module source to add, written the same way as existing spec.modules[].source "
            "entries in the target profile.yaml: relative to the profile's own directory "
            "(e.g. ../../modules/identity/keycloak), not the repository root, unless "
            "CDS_MODULE_PATH is set"
        ),
    )
    compose_profile_parser.add_argument(
        "--id",
        help="Module instance id (default: the module's metadata.name)",
    )
    compose_profile_parser.add_argument(
        "--version",
        help="Module instance version (default: the module's metadata.version)",
    )
    compose_profile_parser.add_argument(
        "--bind",
        action="append",
        default=[],
        metavar="NAME=MODULE_ID.CONTRACT",
        help=(
            "Explicitly bind a consume entry to an existing module's provided contract, e.g. "
            "metadataDatabase=postgres.sql-database. Repeatable. Required when a consume entry's "
            "contract kind has zero or more than one matching provider already in the profile."
        ),
    )
    compose_profile_parser.add_argument(
        "--set",
        dest="config_set",
        action="append",
        default=[],
        metavar="CONFIG.PATH=VALUE",
        help="Set an additional config field on the new module instance, e.g. httpPort=8081. Repeatable.",
    )
    compose_profile_parser.add_argument(
        "--secret",
        action="append",
        default=[],
        metavar="ALIAS=ENV_VAR",
        help=(
            "Map a secret alias referenced by the new module's config (secrets.<alias>) to an "
            "environment variable name, added to spec.secrets.values. Repeatable."
        ),
    )
    compose_profile_parser.add_argument(
        "--depends-on",
        action="append",
        default=[],
        metavar="MODULE_ID",
        help="Add an explicit dependsOn entry on top of any producer modules resolved from --bind/consumes. Repeatable.",
    )
    compose_profile_parser.add_argument(
        "--disabled",
        action="store_true",
        help="Add the module instance with enabled: false",
    )
    compose_profile_parser.add_argument(
        "--write",
        action="store_true",
        help="Write the merged profile back to the resolved profile.yaml (default: print to stdout)",
    )
    compose_profile_parser.add_argument(
        "--output",
        "-o",
        help="Write the merged profile to this path instead of stdout or the original profile.yaml",
    )

    plan_parser = subparsers.add_parser(
        "plan", help="Build a resolved plan from a profile"
    )
    _add_profile_arg(plan_parser)
    _add_environment_arg(plan_parser)
    plan_parser.add_argument(
        "--output",
        "-o",
        help="Save plan to file (default: print to stdout)",
    )
    plan_parser.add_argument(
        "--json",
        action="store_true",
        help="Output plan as JSON (default when printing to stdout)",
    )

    maturity_parser = subparsers.add_parser(
        "maturity",
        help="Report profile maturity from its platform contracts",
    )
    _add_profile_arg(maturity_parser)
    _add_environment_arg(maturity_parser)
    maturity_parser.add_argument(
        "--format",
        choices=("text", "json"),
        default="text",
        help="Output format (default: text).",
    )

    render_parser = subparsers.add_parser(
        "render",
        help="Render docker compose from a profile or plan file",
    )
    render_parser.add_argument(
        "profile_or_plan",
        nargs="?",
        help="Profile path/identifier or path to saved plan file. Uses CDS_PROFILE_PATH if set.",
    )
    _add_environment_arg(render_parser)
    _add_target_arg(
        render_parser,
        "Render target. 'compose' writes a docker-compose.yml file; "
        "'helm' writes a Helm chart DIRECTORY.",
    )
    render_parser.add_argument(
        "--output",
        "-o",
        help=(
            "Output path. For --target=compose a file (default: "
            "<project-root>/docker-compose.yml); for --target=helm a directory "
            "(default: <project-root>/chart)."
        ),
    )
    render_parser.add_argument(
        "--force",
        action="store_true",
        help="Overwrite a non-empty --target=helm output directory.",
    )
    _add_hardened_arg(render_parser)
    _add_image_source_arg(render_parser)

    up_parser = subparsers.add_parser(
        "up",
        help="Validate, plan, render, and run a profile",
    )
    _add_profile_arg(up_parser)
    _add_environment_arg(up_parser)
    _add_target_arg(up_parser, "Runtime target.")
    up_parser.add_argument(
        "--namespace", help="Kubernetes namespace (defaults to plan runtime namespace)."
    )
    up_parser.add_argument(
        "--release", help="Helm release name (defaults to profile name)."
    )
    up_parser.add_argument(
        "--kube-context", help="Explicit kube context without changing shared config."
    )
    up_parser.add_argument(
        "--chart-dir",
        help="Rendered Helm chart directory (default: <project-root>/chart).",
    )
    up_parser.add_argument(
        "--detach",
        "-d",
        action="store_true",
        help="Return as soon as the stack starts, skipping the live state view "
        "(docker compose always runs detached internally)",
    )
    up_parser.add_argument(
        "--no-build",
        action="store_true",
        help="Skip building local images before starting services "
        "(with --target helm: also skips importing them into the cluster; "
        "the images must already be present there)",
    )
    up_parser.add_argument(
        "--create-cluster",
        action="store_true",
        help="With --target helm: when the cluster named by --kube-context "
        "(k3d-<name>) is not reachable, create it with k3d instead of failing",
    )
    up_parser.add_argument(
        "--log-file",
        help="Path to write docker compose build/up/logs output to "
        "(default: .cds/logs/up-<profile>-<timestamp>.log)",
    )
    up_parser.add_argument(
        "--timeout",
        type=float,
        # None marks "not passed": the up handler then derives the default —
        # flat for compose, scaled per local image build for the helm target
        # (issue #1116) — so a cold k3d first run doesn't false-fail at 180s.
        default=None,
        help="Seconds to wait for services to settle before giving up "
        f"(default: {int(DEFAULT_TIMEOUT_SECONDS)}; with --target helm and local "
        f"image builds, {int(DEFAULT_TIMEOUT_SECONDS)} + "
        f"{int(HELM_COLD_START_SECONDS_PER_IMAGE)}s per local image; "
        "ignored with --detach)",
    )
    up_parser.add_argument(
        "--no-color",
        action="store_true",
        help="Disable colored labels and ANSI redraw in the live state view "
        "(also disabled by a non-empty NO_COLOR environment variable, https://no-color.org/)",
    )
    _add_hardened_arg(up_parser)
    _add_image_source_arg(up_parser)
    up_parser.add_argument(
        "--check-image-digests",
        action="store_true",
        help=(
            "Warn when a pinned image digest is behind the digest currently "
            "published for that tag (W100). Requires network access; off by "
            "default (also enabled via CDS_CHECK_IMAGE_DIGESTS=1)."
        ),
    )

    down_parser = subparsers.add_parser(
        "down", help="Stop or uninstall a running profile"
    )
    _add_profile_arg(down_parser)
    _add_environment_arg(down_parser)
    _add_target_arg(down_parser, "Runtime target.")
    down_parser.add_argument(
        "--namespace", help="Kubernetes namespace (defaults to profile runtime)."
    )
    down_parser.add_argument(
        "--release", help="Helm release name (defaults to profile name)."
    )
    down_parser.add_argument("--kube-context", help="Explicit kube context.")
    down_parser.add_argument(
        "--delete-pvcs",
        action="store_true",
        help="Delete release PVCs after Helm uninstall (retained by default).",
    )
    down_parser.add_argument(
        "--timeout",
        type=float,
        default=DEFAULT_TIMEOUT_SECONDS,
        help="Bounded shutdown timeout.",
    )
    down_parser.add_argument("--log-file", help="Lifecycle log path.")

    test_parser = subparsers.add_parser(
        "test",
        help="One-shot smoke validation: validate, security, plan, and render",
    )
    _add_profile_arg(test_parser)
    _add_environment_arg(test_parser)
    _add_target_arg(test_parser, "Runtime target included in the smoke validation.")
    test_parser.add_argument(
        "--reveal-secrets",
        action="store_true",
        help=(
            "Print full, unredacted values in security findings (e.g. secrets embedded in a DSN/URL). "
            "By default, values are redacted to avoid echoing real secrets to stdout/CI logs."
        ),
    )
    test_parser.add_argument(
        "--category",
        action="append",
        choices=COMPLIANCE_CATEGORIES,
        help=(
            "Only print security findings tagged with this compliance control "
            "category (repeatable); does not affect the security stage's "
            "pass/fail outcome. See `cds security --help` for details."
        ),
    )
    test_parser.add_argument(
        "--group-by-category",
        action="store_true",
        help="Print security findings grouped by compliance control category instead of one flat list.",
    )
    _add_hardened_arg(test_parser)
    _add_image_source_arg(test_parser)

    report_parser = subparsers.add_parser(
        "report",
        help="Export a compliance/evidence report for a rendered stack",
    )
    _add_profile_arg(report_parser)
    _add_environment_arg(report_parser)
    _add_hardened_arg(report_parser)
    _add_image_source_arg(report_parser)
    report_parser.add_argument(
        "--json",
        action="store_true",
        help="Output the report as JSON instead of the human-readable text summary.",
    )
    report_parser.add_argument(
        "--output",
        "-o",
        help="Save the report to file instead of printing it to stdout.",
    )

    preflight_parser = subparsers.add_parser(
        "preflight",
        help="Check runtime prerequisites without starting the profile",
    )
    _add_profile_arg(preflight_parser)
    _add_environment_arg(preflight_parser)
    _add_target_arg(preflight_parser, "Runtime target.")

    state_parser = subparsers.add_parser(
        "state",
        help="Show running service status grouped by health",
    )
    _add_profile_arg(state_parser)
    _add_environment_arg(state_parser)
    _add_target_arg(state_parser, "Runtime target.")
    state_parser.add_argument(
        "--namespace", help="Kubernetes namespace (defaults to profile runtime)."
    )
    state_parser.add_argument(
        "--release", help="Helm release name (defaults to profile name)."
    )
    state_parser.add_argument("--kube-context", help="Explicit kube context.")
    state_parser.add_argument(
        "--no-color",
        action="store_true",
        help="Disable colored health labels even on a color-capable terminal "
        "(also disabled by a non-empty NO_COLOR environment variable, https://no-color.org/)",
    )

    init_parser = subparsers.add_parser(
        "init",
        help="Initialize a .env file from profile secret definitions",
    )
    _add_profile_arg(init_parser)
    _add_environment_arg(init_parser)
    init_parser.add_argument(
        "--output",
        "-o",
        help="Output path for generated env file (default: <project-root>/.env)",
    )
    init_parser.add_argument(
        "--force",
        action="store_true",
        help="Overwrite output file if it already exists",
    )

    get_parser = subparsers.add_parser(
        "get",
        help="Fetch a profile and its dependent assets from a source repository",
    )
    get_parser.add_argument(
        "profile",
        help="Profile name or path under the source repository's profiles/ tree",
    )
    get_parser.add_argument(
        "--remote",
        help=(
            "GitHub repository to fetch from, as 'owner/repo' or a github.com URL "
            "(default: the upstream composable-data-stack repository)"
        ),
    )
    get_parser.add_argument(
        "--ref",
        default=None,
        help=(
            "Branch, tag, or commit to fetch from --remote (default: the release "
            "tag matching the installed cds version, e.g. v0.15.0, so fetched "
            "assets match the running CLI's schema; falls back to main when that "
            "tag does not exist)"
        ),
    )
    get_parser.add_argument(
        "--commit",
        help=(
            "Pin the fetch to this commit SHA (12-40 hex characters); fails if "
            "--ref resolves to a different commit"
        ),
    )
    get_parser.add_argument(
        "--local",
        help=(
            "Use an existing local directory as the source repository instead of "
            "downloading from GitHub (mutually exclusive with --remote/--ref)"
        ),
    )
    get_parser.add_argument(
        "--into",
        help="Destination directory for the fetched CDS layout (default: current directory)",
    )
    get_parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Show which files would be fetched without writing them",
    )
    get_parser.add_argument(
        "--force",
        action="store_true",
        help="Overwrite existing fetched files when their contents differ",
    )

    update_parser = subparsers.add_parser(
        "update",
        help="Refresh assets previously fetched with cds get",
    )
    update_parser.add_argument(
        "profile",
        nargs="?",
        help="Update only this tracked profile (default: all tracked profiles)",
    )
    update_parser.add_argument(
        "--profiles",
        action="store_true",
        help="Update fetched profile files",
    )
    update_parser.add_argument(
        "--modules",
        action="store_true",
        help="Update fetched modules and their runtime build assets",
    )
    update_parser.add_argument(
        "--contracts",
        action="store_true",
        help="Update fetched shared contract files",
    )
    update_parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Report changes without writing files or tracking metadata",
    )
    update_parser.add_argument(
        "--into",
        help="Project directory containing the tracking manifest (default: current directory)",
    )

    list_parser = subparsers.add_parser(
        "list", help="List available profiles or modules"
    )
    list_subparsers = list_parser.add_subparsers(dest="list_command", required=True)
    list_profiles_parser = list_subparsers.add_parser(
        "profiles", help="List available profiles"
    )
    _add_remote_source_args(list_profiles_parser)
    list_modules_parser = list_subparsers.add_parser(
        "modules", help="List available module sources"
    )
    _add_remote_source_args(list_modules_parser)
    list_images_parser = list_subparsers.add_parser(
        "images", help="List images from module templates and check for newer versions"
    )
    _add_remote_source_args(list_images_parser)

    security_parser = subparsers.add_parser(
        "security", help="Run security validation on a profile"
    )
    _add_profile_arg(security_parser)
    _add_environment_arg(security_parser)
    _add_target_arg(security_parser, "Include target-specific security checks.")
    security_parser.add_argument(
        "--reveal-secrets",
        action="store_true",
        help=(
            "Print full, unredacted values in findings (e.g. secrets embedded in a DSN/URL). "
            "By default, values are redacted to avoid echoing real secrets to stdout/CI logs."
        ),
    )
    security_parser.add_argument(
        "--verify-images",
        action="store_true",
        help=(
            "Also verify OCI image signatures and build provenance against the CDS "
            "image policy. Uses cosign (keyless OIDC by default, CDS_COSIGN_KEY for "
            "key-managed) or the signed-images fixture (CDS_SIGNED_IMAGES_FIXTURE / "
            "tests/fixtures/signed-images.json) for offline verification."
        ),
    )
    security_parser.add_argument(
        "--category",
        action="append",
        choices=COMPLIANCE_CATEGORIES,
        help=(
            "Only print findings tagged with this compliance control category "
            "(repeatable); does not change which rules run or the command's "
            "exit code -- a high-severity finding outside the requested "
            "category still fails the scan. Categories are an informational "
            "readiness aid for organizing findings against a user's own risk "
            "assessment (e.g. NIS2/Cyberbeveiligingswet), not a compliance "
            "certification -- see docs/security-compliance-categories.md."
        ),
    )
    security_parser.add_argument(
        "--group-by-category",
        action="store_true",
        help="Print findings grouped by compliance control category instead of one flat list.",
    )
    security_parser.add_argument(
        "--report",
        choices=["nis2"],
        help=(
            "Print findings grouped by NIS2/Cyberbeveiligingswet Article 21(2) "
            "measure instead of one flat list (mutually exclusive with "
            "--group-by-category). This is a readiness aid organizing CDS's own "
            "findings against that article's measure list, not a legal "
            "compliance or conformity certification -- see "
            "docs/nis2-cyberbeveiligingswet-scope.md."
        ),
    )

    diff_parser = subparsers.add_parser(
        "diff",
        help=(
            "Show effective configuration differences between two environment "
            "overlays, plus any persisted local module overrides (.cds/config.json)"
        ),
    )
    _add_profile_arg(diff_parser)
    diff_parser.add_argument(
        "--from",
        dest="from_environment",
        required=True,
        help="Environment overlay to use as the baseline (e.g. dev).",
    )
    diff_parser.add_argument(
        "--to",
        dest="to_environment",
        required=True,
        help="Environment overlay to compare against the baseline (e.g. prod).",
    )

    use_parser = subparsers.add_parser(
        "use",
        help="Save (or show/clear) a default profile so it doesn't have to be passed on every command",
    )
    use_action = use_parser.add_argument(
        "profile",
        nargs="?",
        help="Profile name to save as the default. Omit to show the currently saved default.",
    )
    use_parser.add_argument(
        "--clear",
        action="store_true",
        help="Clear the saved default profile instead of setting one",
    )
    if argcomplete is not None:
        use_action.completer = profile_completer  # type: ignore[attr-defined]

    config_parser = subparsers.add_parser(
        "config",
        help="Get, set, unset, or list persisted project defaults",
    )
    config_subparsers = config_parser.add_subparsers(
        dest="config_command", required=True
    )
    config_key_help = (
        f"one of {', '.join(_CONFIG_KEYS)}, or 'module.<id>.config.<path>' to "
        "override one scalar value of a module's config in the resolved profile "
        "(persisted locally, applied on top of environment overlays)"
    )
    config_shared_help = (
        "use the committable team-shared file (cds.shared.json, or "
        "CDS_SHARED_CONFIG_PATH) instead of the gitignored .cds/config.json; "
        "only 'module.<id>.config.<path>' keys are allowed there"
    )
    config_get_parser = config_subparsers.add_parser(
        "get", help="Print a persisted setting"
    )
    config_get_parser.add_argument("key", type=_config_key_arg, help=config_key_help)
    config_get_parser.add_argument(
        "--shared", action="store_true", help=config_shared_help
    )
    config_set_parser = config_subparsers.add_parser("set", help="Persist a setting")
    config_set_parser.add_argument("key", type=_config_key_arg, help=config_key_help)
    config_set_parser.add_argument("value")
    config_set_parser.add_argument(
        "--shared", action="store_true", help=config_shared_help
    )
    config_unset_parser = config_subparsers.add_parser(
        "unset", help="Remove a persisted setting"
    )
    config_unset_parser.add_argument("key", type=_config_key_arg, help=config_key_help)
    config_unset_parser.add_argument(
        "--shared", action="store_true", help=config_shared_help
    )
    config_list_parser = config_subparsers.add_parser(
        "list", help="Print all persisted settings as JSON"
    )
    config_list_parser.add_argument(
        "--shared", action="store_true", help=config_shared_help
    )

    subparsers.add_parser(
        "check-update",
        help=(
            "Check PyPI for a newer CDS release (the only network call is an "
            "unauthenticated query of the public PyPI index)"
        ),
    )

    completion_parser = subparsers.add_parser(
        "completion",
        help="Print shell setup instructions for cds tab-completion",
    )
    completion_parser.add_argument(
        "shell",
        choices=["bash", "zsh", "powershell"],
        help="Shell to print setup instructions for",
    )

    if argcomplete is not None:
        argcomplete.autocomplete(parser)

    args = parser.parse_args()
    environment_explicit = hasattr(args, "environment")
    if args.command in {
        "validate",
        "plan",
        "maturity",
        "render",
        "up",
        "test",
        "preflight",
        "init",
        "security",
        "down",
        "state",
        "report",
    }:
        args.environment = (
            getattr(args, "environment", None) or load_saved_environment()
        )
    if args.command in {"render", "up", "test", "report"}:
        args.image_source = (
            getattr(args, "image_source", None) or load_saved_image_source()
        )
    if args.command in {
        "validate",
        "render",
        "up",
        "down",
        "test",
        "state",
        "security",
        "preflight",
    }:
        args.target = getattr(args, "target", None) or load_saved_target() or "compose"

    _install_output_redaction(args)

    if args.command == "validate":
        try:
            profile_path = resolve_profile_path(args.profile)
        except ValueError as exc:
            print(f"ERROR {exc}")
            return 1

        diagnostics = validate_profile(profile_path, environment=args.environment)
        if args.target == "helm" and not has_errors(diagnostics):
            plan, plan_diags = build_plan(
                profile_path,
                env_file=str(resolve_env_file_path(profile_path)),
                environment=args.environment,
            )
            diagnostics.extend(plan_diags)
            if plan is not None and not has_errors(diagnostics):
                _, render_diags = render_helm(plan)
                diagnostics.extend(render_diags)

        diagnostics = _maybe_check_pinned_image_digests(
            diagnostics, profile_path, args.environment, args.check_image_digests
        )

        if diagnostics:
            error_count = sum(1 for d in diagnostics if d.level == "error")
            warning_count = sum(1 for d in diagnostics if d.level == "warning")

            for d in diagnostics:
                prefix = "ERROR" if d.level == "error" else "WARN"
                print(f"{prefix} {d.format()}\n")

            print(
                f"Validation completed with {error_count} error(s), {warning_count} warning(s)."
            )
        else:
            print("Profile is valid.")

        validation_failed = has_errors(diagnostics)
        _record_audit(
            "validate",
            args.profile,
            "failure" if validation_failed else "success",
            environment=args.environment,
            profile_path=profile_path,
        )
        return 1 if validation_failed else 0

    if args.command == "generate-profile":
        if args.input == "-":
            raw = sys.stdin.read()
        else:
            # Explicitly resolve and validate the CLI-supplied path before
            # touching the file system: reject dangling symlinks/missing
            # paths and anything that isn't a regular file (e.g. a
            # directory) rather than handing an unvalidated path straight
            # to read_text().
            try:
                input_path = Path(args.input).expanduser().resolve(strict=True)
            except OSError as exc:
                print(f"ERROR Could not read {args.input}: {exc}")
                return 1
            if not input_path.is_file():
                print(f"ERROR {args.input} is not a file")
                return 1
            try:
                raw = input_path.read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError) as exc:
                print(f"ERROR Could not read {args.input}: {exc}")
                return 1

        try:
            profile = yaml.safe_load(raw)
        except yaml.YAMLError as exc:
            print(f"ERROR Could not parse {args.input} as JSON/YAML: {exc}")
            return 1

        profile_path, diagnostics = generate_profile(
            profile, name=args.name, force=args.force
        )

        if diagnostics:
            print_diagnostics(diagnostics)

        if profile_path is None:
            print("Profile generation failed.")
            return 1

        print(f"Profile written to {profile_path}")
        return 0

    if args.command == "compose-profile":
        try:
            profile_path = resolve_profile_path(args.profile)
        except ValueError as exc:
            print(f"ERROR {exc}")
            return 1

        profile_file = Path(profile_path)
        raw_document, _raw_diagnostics = load_yaml_file(profile_file)
        declares_extends = isinstance(raw_document, dict) and bool(
            raw_document.get("extends")
        )

        # apply_persisted=False: compose-profile merges into the profile as
        # committed -- local `module.*` overrides from .cds/config.json (issue
        # #1220) must not be baked into a profile written back with --write.
        document, _provenance, diagnostics = resolve_extends(
            profile_path, apply_persisted=False
        )
        if document is None or has_errors(diagnostics):
            print_diagnostics(diagnostics)
            print(
                "Cannot compose module because the existing profile failed to resolve."
            )
            return 1

        def _split_kv(raw: str, flag: str) -> tuple[str, str] | None:
            if "=" not in raw:
                print(f'ERROR {flag} value "{raw}" must be in NAME=VALUE form.')
                return None
            name, _, value = raw.partition("=")
            return name.strip(), value

        bindings: dict[str, str] = {}
        for raw in args.bind:
            parsed = _split_kv(raw, "--bind")
            if parsed is None:
                return 1
            bindings[parsed[0]] = parsed[1]

        secret_env_names: dict[str, str] = {}
        for raw in args.secret:
            parsed = _split_kv(raw, "--secret")
            if parsed is None:
                return 1
            secret_env_names[parsed[0]] = parsed[1]

        config_settings: list[tuple[str, Any]] = []
        for raw in args.config_set:
            parsed = _split_kv(raw, "--set")
            if parsed is None:
                return 1
            setting_path, raw_value = parsed
            try:
                value = yaml.safe_load(raw_value)
            except yaml.YAMLError:
                value = raw_value
            config_settings.append((setting_path, value))

        merged, diagnostics = compose_profile(
            document,
            profile_file.parent,
            args.add_module,
            instance_id=args.id,
            version=args.version,
            enabled=not args.disabled,
            depends_on=args.depends_on,
            config_settings=config_settings,
            bindings=bindings,
            secret_env_names=secret_env_names,
            modules_root=Path(os.getenv("CDS_MODULE_PATH"))
            if os.getenv("CDS_MODULE_PATH")
            else None,
        )

        if diagnostics:
            print_diagnostics(diagnostics)

        if merged is None:
            print("Compose failed.")
            return 1

        serialized = yaml.safe_dump(merged, sort_keys=False)

        if args.output:
            output_path = Path(args.output).resolve()
            _atomic_write(output_path, serialized)
            print(f"Composed profile written to {output_path}")
        elif args.write:
            if declares_extends:
                print(
                    f'ERROR "{profile_file}" declares "extends"; --write would overwrite it '
                    "with the fully resolved (flattened) profile, discarding that reference and "
                    "duplicating the parent profile's modules into it. Use --output <path> to "
                    "write the merged profile elsewhere instead."
                )
                return 1
            profile_file = profile_file.resolve()
            _atomic_write(profile_file, serialized)
            print(f"Composed profile written to {profile_file}")
        else:
            print(serialized, end="")

        return 0

    if args.command == "plan":
        try:
            profile_path = resolve_profile_path(args.profile)
        except ValueError as exc:
            print(f"ERROR {exc}")
            return 1

        diagnostics = validate_profile(profile_path, environment=args.environment)
        if has_errors(diagnostics):
            print_diagnostics(diagnostics)
            print("Cannot build plan because validation failed.")
            return 1

        env_file = str(resolve_env_file_path(profile_path))
        plan, plan_diags = build_plan(
            profile_path, env_file=env_file, environment=args.environment
        )
        all_diags = diagnostics + plan_diags

        if has_errors(all_diags):
            for d in all_diags:
                prefix = "ERROR" if d.level == "error" else "WARN"
                print(f"{prefix} {d.format()}\n")
            print("Plan generation failed.")
            return 1

        plan_json = json.dumps(plan, indent=2)

        if args.output:
            # Save plan to file
            output_file = Path(args.output)
            _atomic_write(output_file, plan_json)
            print(f"Plan saved to {args.output}")
        else:
            # Output to stdout
            print(plan_json)

        return 0

    if args.command == "maturity":
        try:
            profile_path = resolve_profile_path(args.profile)
        except ValueError as exc:
            print(f"ERROR {exc}")
            return 1

        validation_diags = validate_profile(profile_path, environment=args.environment)
        if has_errors(validation_diags):
            print_diagnostics(validation_diags, file=sys.stderr)
            print(
                "Cannot build maturity report because validation failed.",
                file=sys.stderr,
            )
            return 1

        env_file = str(resolve_env_file_path(profile_path))
        plan, plan_diags = build_plan(
            profile_path,
            env_file=env_file,
            environment=args.environment,
            allow_missing_secrets=True,
        )
        if plan is None or has_errors(plan_diags):
            print_diagnostics(plan_diags, file=sys.stderr)
            print(
                "Cannot build maturity report because plan generation failed.",
                file=sys.stderr,
            )
            return 1

        report = build_maturity_report(plan)
        if args.format == "json":
            print(json.dumps(report, indent=2))
        else:
            print(format_maturity_report(report))
        return 0

    if args.command == "render":
        # Determine if input is a plan file or profile
        profile_or_plan = args.profile_or_plan
        plan = None
        plan_path = None
        profile_path = None
        all_diags = []

        # Try to detect if it's a plan file
        is_plan_file = False
        if profile_or_plan:
            candidate_path = Path(profile_or_plan)
            if candidate_path.exists() and candidate_path.is_file():
                # Try to load as plan
                try:
                    plan_content = json.loads(
                        # S8707 false positive: profile_or_plan is the operator's own
                        # CLI argument on a local operator tool (docs/threat-model.md).
                        candidate_path.read_text(encoding="utf-8")  # NOSONAR
                    )
                    if (
                        isinstance(plan_content, dict)
                        and plan_content.get("apiVersion") == "cds/v1alpha1"
                    ):
                        is_plan_file = True
                        plan = plan_content
                        plan_path = candidate_path
                except json.JSONDecodeError, OSError, UnicodeDecodeError:
                    pass

        if is_plan_file:
            if environment_explicit:
                print(
                    "ERROR --environment is not supported when rendering a saved Plan file; "
                    "the environment overlay was already applied when the Plan was built."
                )
                return 1

            # Render from saved plan file
            if plan is None:
                print(f"ERROR Failed to load plan from {plan_path}")
                return 1

            source_profile = Path(plan.get("sourceProfile", "."))
            output_path = args.output
            if output_path is None:
                # Use project root from plan's sourceProfile, or cwd
                _root = resolve_project_root(str(source_profile))
                output_path = str(
                    _root / ("chart" if args.target == "helm" else "docker-compose.yml")
                )

            env_file = str(resolve_env_file_path(str(source_profile)))
            if args.target == "helm":
                code, render_diags = _render_helm_chart(
                    plan, output_path, args.force, env_file=env_file
                )
                all_diags = render_diags
                if code != 0:
                    _record_audit(
                        "render",
                        str(source_profile),
                        "failure",
                        plan=plan,
                        profile_path=str(source_profile),
                    )
                    return code
                if has_errors(all_diags):
                    print_diagnostics(all_diags)
                    print("Render failed.")
                    _record_audit(
                        "render",
                        str(source_profile),
                        "failure",
                        plan=plan,
                        profile_path=str(source_profile),
                    )
                    return 1
                render_warnings = [d for d in all_diags if d.level != "error"]
                if render_warnings:
                    print_diagnostics(render_warnings)
                print(f"Rendered Helm chart written to {output_path}")
                _record_audit(
                    "render",
                    str(source_profile),
                    "success",
                    plan=plan,
                    details={"target": "helm", "output": output_path},
                    profile_path=str(source_profile),
                )
                return 0

            compose_yaml, render_diags = render_compose(
                plan, output_path=output_path, env_file=env_file
            )
            all_diags = render_diags

            if has_errors(all_diags):
                print_diagnostics(all_diags)
                print("Render failed.")
                _record_audit(
                    "render",
                    str(source_profile),
                    "failure",
                    plan=plan,
                    profile_path=str(source_profile),
                )
                return 1

            print(f"Rendered compose file written to {output_path}")
            _record_audit(
                "render",
                str(source_profile),
                "success",
                plan=plan,
                details={"target": "compose", "output": output_path},
                profile_path=str(source_profile),
            )
            return 0
        else:
            # Render from profile (original behavior)
            try:
                profile_path = resolve_profile_path(profile_or_plan)
            except ValueError as exc:
                print(f"ERROR {exc}")
                return 1

            diagnostics = validate_profile(profile_path, environment=args.environment)
            if has_errors(diagnostics):
                print_diagnostics(diagnostics)
                print("Cannot render because validation failed.")
                _record_audit(
                    "render",
                    profile_or_plan,
                    "failure",
                    environment=args.environment,
                    profile_path=profile_path,
                )
                return 1

            env_file = str(resolve_env_file_path(profile_path))
            plan, plan_diags = build_plan(
                profile_path,
                env_file=env_file,
                environment=args.environment,
                hardened=args.hardened,
                image_source=args.image_source,
            )
            all_diags = diagnostics + plan_diags
            if has_errors(all_diags):
                print_diagnostics(all_diags)
                print("Cannot render because plan generation failed.")
                _record_audit(
                    "render",
                    profile_or_plan,
                    "failure",
                    environment=args.environment,
                    plan=plan,
                    profile_path=profile_path,
                )
                return 1

            output_path = args.output
            if output_path is None:
                output_path = str(
                    resolve_project_root(profile_path)
                    / ("chart" if args.target == "helm" else "docker-compose.yml")
                )

            if args.target == "helm":
                code, render_diags = _render_helm_chart(
                    plan, output_path, args.force, env_file=env_file
                )
                all_diags = all_diags + render_diags
                if code != 0:
                    _record_audit(
                        "render",
                        profile_or_plan,
                        "failure",
                        environment=args.environment,
                        plan=plan,
                        profile_path=profile_path,
                    )
                    return code
                if has_errors(all_diags):
                    print_diagnostics(all_diags)
                    print("Render failed.")
                    _record_audit(
                        "render",
                        profile_or_plan,
                        "failure",
                        environment=args.environment,
                        plan=plan,
                        profile_path=profile_path,
                    )
                    return 1
                render_warnings = [d for d in all_diags if d.level != "error"]
                if render_warnings:
                    print_diagnostics(render_warnings)
                print(f"Rendered Helm chart written to {output_path}")
                _record_audit(
                    "render",
                    profile_or_plan,
                    "success",
                    environment=args.environment,
                    plan=plan,
                    details={"target": "helm", "output": output_path},
                    profile_path=profile_path,
                )
                return 0

            compose_yaml, render_diags = render_compose(
                plan, output_path=output_path, env_file=env_file
            )
            all_diags = all_diags + render_diags

            if has_errors(all_diags):
                print_diagnostics(all_diags)
                print("Render failed.")
                _record_audit(
                    "render",
                    profile_or_plan,
                    "failure",
                    environment=args.environment,
                    plan=plan,
                    profile_path=profile_path,
                )
                return 1

            print(f"Rendered compose file written to {output_path}")
            _record_audit(
                "render",
                profile_or_plan,
                "success",
                environment=args.environment,
                plan=plan,
                details={"target": "compose", "output": output_path},
                profile_path=profile_path,
            )

            return 0

    if args.command == "up":
        # --no-color flag or a non-empty NO_COLOR env var (https://no-color.org/)
        no_color = no_color_requested(args.no_color)
        try:
            profile_path = resolve_profile_path(args.profile)
        except ValueError as exc:
            print(f"ERROR {exc}")
            return 1

        diagnostics = validate_profile(profile_path, environment=args.environment)
        if has_errors(diagnostics):
            print_diagnostics(diagnostics)
            print("Cannot start stack because validation failed.")
            return 1

        diagnostics = _maybe_check_pinned_image_digests(
            diagnostics, profile_path, args.environment, args.check_image_digests
        )
        digest_warnings = [d for d in diagnostics if d.code == "W100"]
        if digest_warnings:
            print_diagnostics(digest_warnings)
        # Print now (there's no later point on the success path that prints
        # warnings), then drop them so a later failure's print_diagnostics()
        # over all_diags doesn't show the same warning a second time.
        diagnostics = [d for d in diagnostics if d.code != "W100"]

        env_file = str(resolve_env_file_path(profile_path))
        plan, plan_diags = build_plan(
            profile_path,
            env_file=env_file,
            environment=args.environment,
            hardened=args.hardened,
            image_source=args.image_source,
        )
        all_diags = diagnostics + plan_diags
        if has_errors(all_diags):
            print_diagnostics(all_diags)
            print("Cannot start stack because plan generation failed.")
            _record_audit(
                "up",
                args.profile,
                "failure",
                environment=args.environment,
                plan=plan,
                profile_path=profile_path,
            )
            return 1

        if args.target == "helm":
            project_root = resolve_project_root(profile_path)
            chart_dir = (
                Path(args.chart_dir) if args.chart_dir else project_root / "chart"
            ).resolve()
            code, render_diags = _render_helm_chart(
                plan, chart_dir, force=True, env_file=env_file
            )
            all_diags.extend(render_diags)
            if code != 0 or has_errors(all_diags):
                print_diagnostics(all_diags)
                print("Cannot start stack because Helm rendering failed.")
                _record_audit(
                    "up",
                    args.profile,
                    "failure",
                    environment=args.environment,
                    plan=plan,
                    profile_path=profile_path,
                )
                return code or 1
            render_warnings = [d for d in render_diags if d.level != "error"]
            if render_warnings:
                print_diagnostics(render_warnings)

            plan_release, plan_namespace = _helm_identity(
                plan.get("metadata"), plan.get("runtime"), profile_path
            )
            namespace = args.namespace or plan_namespace
            release = args.release or plan_release
            try:
                log_path = _resolve_log_path(
                    args.log_file, Path(profile_path).parent.name
                )
            except SymlinkedWriteError as exc:
                print(f"ERROR {exc}")
                return 1
            log_path.parent.mkdir(parents=True, exist_ok=True)
            use_color = (not no_color) and sys.stdout.isatty()
            try:
                with open(log_path, "a", encoding="utf-8") as log_file:
                    # Issue #690: the Helm target owns the whole lifecycle, like
                    # compose does — ensure the cluster is reachable (optionally
                    # creating the k3d cluster), build the plan's local images,
                    # and import them into the cluster before helm installs.
                    builds = collect_local_builds(plan)
                    # Issue #1116: without an explicit --timeout, scale the
                    # settle budget for the cold-start work of local image
                    # builds (docker build + k3d image import + kubelet image
                    # load), so a first run on a cold k3d cluster waits long
                    # enough instead of false-failing at the flat 180s.
                    if args.timeout is not None:
                        settle_timeout = args.timeout
                    elif builds and not args.no_build:
                        settle_timeout = helm_settle_timeout(
                            DEFAULT_TIMEOUT_SECONDS, len(builds)
                        )
                        print(
                            f"Settle timeout: {settle_timeout:.0f}s "
                            f"({int(DEFAULT_TIMEOUT_SECONDS)}s base + "
                            f"{int(HELM_COLD_START_SECONDS_PER_IMAGE)}s x "
                            f"{len(builds)} local image build(s))"
                        )
                    else:
                        settle_timeout = DEFAULT_TIMEOUT_SECONDS
                    cluster_code = ensure_k8s_cluster(
                        args.kube_context,
                        create=args.create_cluster,
                        log_file=log_file,
                        timeout=(
                            args.timeout
                            if args.timeout is not None
                            else DEFAULT_TIMEOUT_SECONDS
                        ),
                        use_color=use_color,
                    )
                    if cluster_code != 0:
                        print(
                            f"Cluster preparation failed (exit {cluster_code}). See {log_path} for details."
                        )
                        _record_audit(
                            "up",
                            args.profile,
                            "failure",
                            environment=args.environment,
                            plan=plan,
                            details={
                                "target": "helm",
                                "namespace": namespace,
                                "release": release,
                            },
                            profile_path=profile_path,
                        )
                        return cluster_code
                    # Modules can declare out-of-band operators their manifests
                    # need (implementation.kubernetes.operators, issue #768). If
                    # such an operator's CRD is confirmed absent from the
                    # cluster, helm would fail with "no matches for kind" — fail
                    # early instead, naming the install command (E155).
                    missing_operators, crd_check_ok = check_operator_crds(
                        plan, args.kube_context
                    )
                    if missing_operators:
                        for module_id, operator in missing_operators:
                            docs = (
                                f" (docs: {operator['docs']})"
                                if operator.get("docs")
                                else ""
                            )
                            print(
                                Diagnostic(
                                    level="error",
                                    code="E155",
                                    message=(
                                        f'Module "{module_id}" needs operator "{operator["name"]}", '
                                        f'but its CRD "{operator["crd"]}" is not present on the '
                                        "cluster, so the rendered chart cannot be applied. "
                                        f"Install the operator first: {operator['install']}{docs}"
                                    ),
                                    path=f"module:{module_id}.implementation.kubernetes.operators",
                                ).format()
                            )
                        print(
                            "Cannot start stack because a required out-of-band operator is missing."
                        )
                        _record_audit(
                            "up",
                            args.profile,
                            "failure",
                            environment=args.environment,
                            plan=plan,
                            details={
                                "target": "helm",
                                "namespace": namespace,
                                "release": release,
                                "missingOperators": [
                                    op["name"] for _, op in missing_operators
                                ],
                            },
                            profile_path=profile_path,
                        )
                        return 1
                    if not crd_check_ok:
                        print(
                            "WARNING could not verify the CRDs of declared out-of-band "
                            "operators on the cluster (kubectl error); if an operator is "
                            'missing, helm install will fail with "no matches for kind". '
                            "See the W130 warnings from rendering for install commands."
                        )
                    built_images: list[str] = []
                    if builds and not args.no_build:
                        print(
                            f"Building local images: {', '.join(build.image for build in builds)}"
                        )
                        build_code = build_local_images(
                            builds, log_file, use_color=use_color
                        )
                        if build_code != 0:
                            print(
                                f"Image build failed (exit {build_code}). See {log_path} for details."
                            )
                            _record_audit(
                                "up",
                                args.profile,
                                "failure",
                                environment=args.environment,
                                plan=plan,
                                details={
                                    "target": "helm",
                                    "namespace": namespace,
                                    "release": release,
                                },
                                profile_path=profile_path,
                            )
                            return build_code
                        built_images = [build.image for build in builds]
                        import_code = import_local_images(
                            built_images,
                            args.kube_context,
                            log_file,
                            use_color=use_color,
                        )
                        if import_code != 0:
                            print(
                                f"Image import failed (exit {import_code}). See {log_path} for details."
                            )
                            _record_audit(
                                "up",
                                args.profile,
                                "failure",
                                environment=args.environment,
                                plan=plan,
                                details={
                                    "target": "helm",
                                    "namespace": namespace,
                                    "release": release,
                                },
                                profile_path=profile_path,
                            )
                            return import_code
                    elif builds and args.no_build:
                        print(
                            "NOTE --no-build: skipping local image build and cluster import "
                            f"for --target helm ({', '.join(build.image for build in builds)}); "
                            "the images must already be present in the cluster."
                        )
                    result = helm_up(
                        plan,
                        chart_dir,
                        namespace=namespace,
                        release=release,
                        kube_context=args.kube_context,
                        timeout=settle_timeout,
                        detach=args.detach,
                        log_file=log_file,
                        use_color=use_color,
                    )
            except (FileNotFoundError, OSError, RuntimeError, ValueError) as exc:
                print(f"ERROR {exc}")
                _record_audit(
                    "up",
                    args.profile,
                    "failure",
                    environment=args.environment,
                    plan=plan,
                    profile_path=profile_path,
                )
                return 1
            if result != 0:
                print(
                    f"Helm deployment failed (exit {result}). See {log_path} for details."
                )
                _record_audit(
                    "up",
                    args.profile,
                    "failure",
                    environment=args.environment,
                    plan=plan,
                    details={
                        "target": "helm",
                        "namespace": namespace,
                        "release": release,
                    },
                    profile_path=profile_path,
                )
                return result
            if args.detach:
                print(
                    f"Helm release {release} submitted in {namespace}. See {log_path} for details."
                )
            else:
                print(
                    f"Helm release {release} is ready in {namespace}. See {log_path} for details."
                )
            _record_audit(
                "up",
                args.profile,
                "success",
                environment=args.environment,
                plan=plan,
                details={
                    "target": "helm",
                    "namespace": namespace,
                    "release": release,
                    "images": built_images,
                },
                profile_path=profile_path,
            )
            return 0

        output_path = str(resolve_project_root(profile_path) / "docker-compose.yml")
        # Compose has no helm-style local-image cold-start step, so its
        # default settle timeout stays the flat base unless --timeout was
        # passed explicitly (issue #1116 scales only the helm target).
        settle_timeout = (
            args.timeout if args.timeout is not None else DEFAULT_TIMEOUT_SECONDS
        )
        compose_yaml, render_diags = render_compose(
            plan, output_path=output_path, env_file=env_file
        )
        all_diags = all_diags + render_diags
        if has_errors(all_diags):
            print_diagnostics(all_diags)
            print("Cannot start stack because render failed.")
            _record_audit(
                "up",
                args.profile,
                "failure",
                environment=args.environment,
                plan=plan,
                profile_path=profile_path,
            )
            return 1

        print(f"Rendered compose file written to {output_path}")

        up_cmd = ["docker", "compose", "-f", output_path, "up", "--detach"]

        expected_service_count = None
        service_to_image: dict[str, str] = {}
        try:
            compose_doc = yaml.safe_load(compose_yaml) or {}
            services = compose_doc.get("services", {})
            expected_service_count = len(services)
            service_to_image = {
                name: definition["image"]
                for name, definition in services.items()
                if isinstance(definition, dict) and definition.get("image")
            }
        except yaml.YAMLError:
            pass

        try:
            log_path = _resolve_log_path(args.log_file, Path(profile_path).parent.name)
        except SymlinkedWriteError as exc:
            print(f"ERROR {exc}")
            return 1
        log_path.parent.mkdir(parents=True, exist_ok=True)

        log_tail_process = None
        settled = True
        try:
            with open(log_path, "a", encoding="utf-8") as log_file:
                if not args.no_build:
                    build_cmd = ["docker", "compose", "-f", output_path, "build"]
                    print(f"Running: {' '.join(build_cmd)}")
                    build_returncode = run_streamed(
                        build_cmd,
                        log_file,
                        group_by_image=True,
                        service_to_image=service_to_image,
                        use_color=not no_color,
                    )
                    if build_returncode != 0:
                        print(
                            f"Build failed (exit {build_returncode}). See {log_path} for details."
                        )
                        _record_audit(
                            "up",
                            args.profile,
                            "failure",
                            environment=args.environment,
                            plan=plan,
                            profile_path=profile_path,
                        )
                        return build_returncode

                print(f"Running: {' '.join(up_cmd)}")
                if args.detach:
                    up_returncode = run_streamed(up_cmd, log_file, echo=args.detach)
                    if up_returncode != 0:
                        print(
                            f"'docker compose up' failed (exit {up_returncode}). See {log_path} for details."
                        )
                        _record_audit(
                            "up",
                            args.profile,
                            "failure",
                            environment=args.environment,
                            plan=plan,
                            profile_path=profile_path,
                        )
                        return up_returncode
                    print(
                        f"Stack starting in the background. Run 'cds state' to check status; "
                        f"full output in {log_path}."
                    )
                    _record_audit(
                        "up",
                        args.profile,
                        "success",
                        environment=args.environment,
                        plan=plan,
                        details={"target": "compose", "detach": True},
                        profile_path=profile_path,
                    )
                    return 0

                print(
                    "Switching to the live state view; full docker compose output "
                    f"is being written to {log_path}."
                )
                # `docker compose up --detach` can itself block for a long time
                # waiting on healthcheck-gated `depends_on` dependencies before
                # it returns control, even with --detach. Run it in the
                # background so the live state view (driven by `docker compose
                # ps`, which is fast regardless) starts rendering immediately
                # instead of appearing only after `up` finishes.
                up_process = start_up_in_background(up_cmd, log_file)

                # Deferred until `up` finishes (see on_up_finished below):
                # starting this immediately would have it write container
                # logs to log_file at the same time `up`'s own subprocess is
                # still writing its transcript there, interleaving output
                # mid-line.
                def _begin_log_tail(_up_exit_code: int) -> None:
                    nonlocal log_tail_process
                    log_tail_process = start_log_tail(output_path, log_file)

                try:
                    use_rich = sys.stdout.isatty() and not no_color
                    if use_rich:
                        from rich.live import Live
                        from rich.text import Text

                        with Live(
                            auto_refresh=True,
                            refresh_per_second=4,
                            vertical_overflow="visible",
                        ) as live:
                            settled, _grouped = poll_state_until_settled(
                                output_path,
                                expected_service_count=expected_service_count,
                                timeout=settle_timeout,
                                use_color=True,
                                redraw_fn=lambda text: live.update(
                                    Text.from_ansi(text),
                                ),
                                up_done_fn=up_process.poll,
                                on_up_finished=_begin_log_tail,
                            )
                    else:
                        settled, _grouped = poll_state_until_settled(
                            output_path,
                            expected_service_count=expected_service_count,
                            timeout=settle_timeout,
                            use_color=(not no_color) and sys.stdout.isatty(),
                            up_done_fn=up_process.poll,
                            on_up_finished=_begin_log_tail,
                        )
                except KeyboardInterrupt:
                    # Don't wait on `up` here: it may still be blocked on a
                    # healthcheck for a long time, and we're no longer
                    # watching it once we've stopped polling, so blocking
                    # process exit on it would be surprising. The stack (and
                    # `up`) keep running in the background regardless.
                    print(
                        f"\nStopped watching; the stack keeps running. "
                        f"Docker output logged to {log_path}."
                    )
                    _record_audit(
                        "up",
                        args.profile,
                        "interrupted",
                        environment=args.environment,
                        plan=plan,
                        profile_path=profile_path,
                    )
                    return 130

                while True:
                    try:
                        up_returncode = up_process.wait(timeout=0.5)
                        break
                    except subprocess.TimeoutExpired:
                        continue
                if up_returncode != 0:
                    print(
                        f"'docker compose up' failed (exit {up_returncode}). See {log_path} for details."
                    )
                    _record_audit(
                        "up",
                        args.profile,
                        "failure",
                        environment=args.environment,
                        plan=plan,
                        profile_path=profile_path,
                    )
                    return up_returncode
        except KeyboardInterrupt:
            print(
                f"\nInterrupted. The stack keeps running; "
                f"Docker output logged to {log_path}."
            )
            _record_audit(
                "up",
                args.profile,
                "interrupted",
                environment=args.environment,
                plan=plan,
                profile_path=profile_path,
            )
            return 130
        except FileNotFoundError:
            print(
                "ERROR docker was not found. Install Docker and ensure it is on your PATH."
            )
            _record_audit(
                "up",
                args.profile,
                "failure",
                environment=args.environment,
                plan=plan,
                profile_path=profile_path,
            )
            return 1
        finally:
            if log_tail_process is not None:
                stop_log_tail(log_tail_process)

        if not settled:
            print(
                f"\nStack did not settle within {settle_timeout:.0f}s, or a service is unhealthy. "
                f"Run 'cds state' for the latest status; full output in {log_path}."
            )
            _record_audit(
                "up",
                args.profile,
                "failure",
                environment=args.environment,
                plan=plan,
                profile_path=profile_path,
            )
            return 1

        print(f"\nStack is up. Full output in {log_path}.")
        _record_audit(
            "up",
            args.profile,
            "success",
            environment=args.environment,
            plan=plan,
            details={"target": "compose"},
            profile_path=profile_path,
        )
        return 0

    if args.command == "get":
        try:
            actions, manifest_path, conflicts = fetch_profile(
                args.profile,
                remote=args.remote,
                ref=args.ref,
                local=args.local,
                destination_root=Path(args.into) if args.into else None,
                force=args.force,
                dry_run=args.dry_run,
                allowed_sources=load_allowed_get_sources(),
                commit=args.commit,
                cli_version=_cds_version(),
            )
        except GetError as exc:
            print(f"ERROR {exc}", file=sys.stderr)
            return 1

        destination_root = (
            (Path(args.into) if args.into else Path.cwd()).expanduser().resolve()
        )
        if args.dry_run:
            print(
                format_get_plan(
                    actions, destination_root=destination_root, conflicts=conflicts
                )
            )
            print(f"Tracking metadata would be written to {manifest_path}")
            if conflicts and not args.force:
                print(f"{len(conflicts)} file(s) would need --force to overwrite.")
            return 0

        print(f"Fetched {len(actions)} file(s) into {destination_root}")
        print(f"Tracking metadata written to {manifest_path}")
        return 0

    if args.command == "update":
        categories = [
            name for name in ("profiles", "modules", "contracts") if getattr(args, name)
        ]
        try:
            result = update_tracked_assets(
                profile=args.profile,
                destination_root=Path(args.into) if args.into else None,
                categories=categories,
                dry_run=args.dry_run,
                allowed_sources=load_allowed_get_sources(),
                cli_version=_cds_version(),
            )
        except GetError as exc:
            print(f"ERROR {exc}", file=sys.stderr)
            return 1

        verb = "Would update" if args.dry_run else "Updated"
        print(f"{verb} {len(result.updated)} file(s).")
        if result.skipped:
            print(f"Skipped {len(result.skipped)} file(s):")
            for item in result.skipped:
                print(f"  - {item}")
        if result.conflicts:
            print(
                f"Conflicted {len(result.conflicts)} file(s); local files were left unchanged:"
            )
            for item in result.conflicts:
                print(f"  - {item}")
        if result.errors:
            print(
                f"Errors for {len(result.errors)} tracked profile(s):", file=sys.stderr
            )
            for item in result.errors:
                print(f"  - {item}", file=sys.stderr)
        if (
            not result.updated
            and not result.skipped
            and not result.conflicts
            and not result.errors
        ):
            print("No tracked assets matched the requested update.")
        if not args.dry_run:
            print(f"Tracking metadata: {result.manifest_path}")
        return 1 if result.conflicts or result.errors else 0

    if args.command == "down":
        try:
            profile_path = resolve_profile_path(args.profile)
        except ValueError as exc:
            print(f"ERROR {exc}")
            return 1
        project_root = resolve_project_root(profile_path)
        profile_release, profile_namespace = _k8s_runtime_defaults(
            profile_path, args.environment
        )
        try:
            log_path = _resolve_log_path(
                args.log_file, Path(profile_path).parent.name, prefix="down"
            )
        except SymlinkedWriteError as exc:
            print(f"ERROR {exc}")
            return 1
        log_path.parent.mkdir(parents=True, exist_ok=True)
        try:
            with open(log_path, "a", encoding="utf-8") as log_file:
                if args.target == "helm":
                    result = helm_down(
                        namespace=args.namespace or profile_namespace,
                        release=args.release or profile_release,
                        kube_context=args.kube_context,
                        timeout=args.timeout,
                        delete_pvcs=args.delete_pvcs,
                        log_file=log_file,
                    )
                else:
                    compose_path = project_root / "docker-compose.yml"
                    result = run_streamed(
                        ["docker", "compose", "-f", str(compose_path), "down"],
                        log_file,
                        timeout=args.timeout,
                    )
        except (FileNotFoundError, OSError) as exc:
            print(f"ERROR {exc}")
            return 1
        if result != 0:
            print(f"Shutdown failed (exit {result}). See {log_path} for details.")
            return result
        if args.target == "helm" and not args.delete_pvcs:
            print("Helm release removed. PersistentVolumeClaims were retained.")
        else:
            print("Stack removed.")
        return 0

    if args.command == "test":
        try:
            profile_path = resolve_profile_path(args.profile)
        except ValueError as exc:
            print(f"ERROR {exc}")
            return 1

        print(f"== cds test: {args.profile} ==\n")
        stages: list[tuple[str, str]] = []

        diagnostics = validate_profile(profile_path, environment=args.environment)
        validate_ok = not has_errors(diagnostics)
        stages.append(("validate", "PASS" if validate_ok else "FAIL"))
        if not validate_ok:
            print_diagnostics(diagnostics)

        # Plan and render are computed once here (rather than once more per
        # stage) so the "security" stage's "rendered-compose"-scoped rules
        # (e.g. CDS-SEC-070) can reuse the same plan/rendered Compose the
        # later "plan"/"render" stages report on, instead of planning and
        # rendering the same profile a second time internally.
        env_file = str(resolve_env_file_path(profile_path))
        plan = None
        plan_diags: list[Diagnostic] = []
        plan_ok = False
        compose_yaml = None
        render_diags: list[Diagnostic] = []
        render_ok = False
        if validate_ok:
            plan, plan_diags = build_plan(
                profile_path,
                env_file=env_file,
                environment=args.environment,
                hardened=args.hardened,
                image_source=args.image_source,
            )
            plan_ok = not has_errors(diagnostics + plan_diags)
            if plan_ok:
                if args.target == "helm":
                    _, render_diags = render_helm(plan)
                else:
                    compose_yaml, render_diags = render_compose(plan, env_file=env_file)
                render_ok = not has_errors(render_diags)

        security_ok = False
        if validate_ok:
            try:
                findings, sec_diags = run_security_validation(
                    profile_path=Path(profile_path),
                    env_file=env_file,
                    environment=args.environment,
                    strict=load_saved_security_strict(),
                    redact_values=not args.reveal_secrets,
                    precomputed_render=(
                        PrecomputedRender(
                            plan=plan,
                            rendered_compose_yaml=compose_yaml,
                        )
                        if plan_ok
                        else PrecomputedRender(failed=True)
                    ),
                )
                if args.target == "helm" and plan_ok:
                    findings.extend(scan_k8s_security(plan))
                    findings.sort(
                        key=lambda finding: (
                            SEVERITY_ORDER.get(finding["severity"], 99),
                            finding["rule_id"],
                            finding["path"],
                        )
                    )
                for diag in sec_diags:
                    print(diag.format(), file=sys.stderr)
                displayed_findings = _filter_findings_by_category(
                    findings, args.category
                )
                if args.group_by_category:
                    for category, group in _group_findings_by_category(
                        displayed_findings
                    ).items():
                        print(_category_heading(category))
                        for f in group:
                            print(
                                f"[{f['severity'].upper()}] {f['rule_id']} {f['message']}"
                            )
                else:
                    for f in displayed_findings:
                        print(
                            f"[{f['severity'].upper()}] {f['rule_id']} {f['message']}"
                        )
                # A W096 warning means rendered-compose-scoped rules (e.g.
                # CDS-SEC-070) were silently skipped due to an unexpected
                # error during rendering. Treat that the same as a failed
                # security stage rather than letting any non-high finding
                # (or no finding at all) mask the fact that some checks
                # never ran (GHSA-mx5p-cv63-6829).
                #
                # security_ok is intentionally computed from the full,
                # unfiltered `findings`, not `displayed_findings`: --category
                # is a display-only filter (see docs/security-compliance-
                # categories.md), so narrowing what's printed must never
                # narrow what counts as a failing scan -- that would let a
                # real high-severity finding outside the requested category
                # silently report success.
                render_scan_skipped = any(d.code == "W096" for d in sec_diags)
                security_ok = not render_scan_skipped and not any(
                    f["severity"] == "high" for f in findings
                )
            except Exception as e:
                print(
                    Diagnostic(
                        level="error",
                        code="E095",
                        message=f"Security validation failed unexpectedly: {e}",
                        path="spec.modules",
                    ).format(),
                    file=sys.stderr,
                )
                security_ok = False
            stages.append(("security", "PASS" if security_ok else "FAIL"))
        else:
            stages.append(("security", "SKIP"))

        if validate_ok:
            if not plan_ok:
                print_diagnostics(plan_diags)
            stages.append(("plan", "PASS" if plan_ok else "FAIL"))
        else:
            stages.append(("plan", "SKIP"))

        if validate_ok and plan_ok:
            if not render_ok:
                print_diagnostics(render_diags)
            elif render_diags:
                print_diagnostics([d for d in render_diags if d.level != "error"])
            stages.append(("render", "PASS" if render_ok else "FAIL"))
        else:
            stages.append(("render", "SKIP"))

        print("\n-- Summary --")
        for name, status in stages:
            print(f"[{status}] {name}")

        all_passed = all(status == "PASS" for _, status in stages)
        print("\nAll stages passed." if all_passed else "\nOne or more stages failed.")
        _record_audit(
            "test",
            args.profile,
            "success" if all_passed else "failure",
            environment=args.environment,
            plan=plan if plan_ok else None,
            details={"stages": dict(stages)},
            profile_path=profile_path,
        )
        return 0 if all_passed else 1

    if args.command == "report":
        try:
            profile_path = resolve_profile_path(args.profile)
        except ValueError as exc:
            print(f"ERROR {exc}")
            return 1

        env_file = str(resolve_env_file_path(profile_path))
        report, diagnostics = build_compliance_report(
            profile_path,
            env_file=env_file,
            environment=args.environment,
            hardened=args.hardened,
            image_source=args.image_source,
        )

        if report is None:
            print(
                f"Cannot build compliance report for {args.profile}: validate/plan/render failed.\n",
                file=sys.stderr,
            )
            print_diagnostics(diagnostics, file=sys.stderr)
            return 1

        if diagnostics:
            # Diagnostics always go to stderr (not stdout) so --json output
            # (and any --output file, which is built from the same
            # output_text) stays parseable even when warnings/errors exist.
            print_diagnostics(diagnostics, file=sys.stderr)

        if args.json:
            output_text = json.dumps(report, indent=2)
        else:
            output_text = _format_compliance_report_text(report)

        if args.output:
            _atomic_write(Path(args.output), output_text)
            print(f"Compliance report saved to {args.output}")
        else:
            print(output_text)

        return 1 if report["secretLeakCheck"]["status"] == "fail" else 0

    if args.command == "preflight":
        try:
            profile_path = resolve_profile_path(args.profile)
        except ValueError as exc:
            print(f"ERROR {exc}")
            return 1

        diagnostics = validate_profile(profile_path, environment=args.environment)
        if has_errors(diagnostics):
            print_diagnostics(diagnostics)
            print("Cannot run preflight because validation failed.")
            return 1

        env_file = resolve_env_file_path(profile_path)
        plan, plan_diags = build_plan(
            profile_path, env_file=str(env_file), environment=args.environment
        )
        all_diags = diagnostics + plan_diags
        if has_errors(all_diags) or plan is None:
            print_diagnostics(all_diags)
            print("Cannot run preflight because plan generation failed.")
            return 1

        compose_yaml: str | None = None
        if args.target != "helm":
            rendered_compose, render_diags = render_compose(
                plan,
                env_file=str(env_file),
            )
            all_diags += render_diags
            render_errors = [d for d in render_diags if d.level == "error"]
            if render_errors and not all(d.code == "E070" for d in render_errors):
                print_diagnostics(all_diags)
                print("Cannot run preflight because render failed.")
                return 1
            if render_errors:
                # Only E070 errors: every failing module has no Compose
                # implementation (e.g. a kubernetes-only module such as the
                # service mesh on a Helm-target profile). Compose-scoped
                # preflight checks do not apply; the host baseline still runs
                # (issue #1265). This mirrors the security scan's E070
                # handling in cli/security.py.
                print_diagnostics(render_diags)
            else:
                compose_yaml = rendered_compose

        checks = run_preflight(
            plan, compose_yaml, env_file, strict=load_saved_security_strict()
        )
        for check in checks:
            print(format_check_line(check))

        if preflight_passed(checks):
            print("\nPreflight passed.")
            return 0

        print("\nPreflight failed.")
        return 1

    if args.command == "state":
        # --no-color flag or a non-empty NO_COLOR env var (https://no-color.org/)
        no_color = no_color_requested(args.no_color)
        try:
            profile_path = resolve_profile_path(args.profile)
        except ValueError as exc:
            print(f"ERROR {exc}")
            return 1

        if args.target == "helm":
            profile_release, profile_namespace = _k8s_runtime_defaults(
                profile_path, args.environment
            )
            try:
                services = get_k8s_state(
                    args.namespace or profile_namespace,
                    args.release or profile_release,
                    args.kube_context,
                )
            except (FileNotFoundError, RuntimeError, subprocess.TimeoutExpired) as exc:
                print(f"ERROR {exc}")
                return 1
            grouped = group_services_by_health(services)
            use_color = (not no_color) and sys.stdout.isatty()
            print(format_state_output(grouped, use_color=use_color))
            return 0

        compose_path = resolve_project_root(profile_path) / "docker-compose.yml"
        if not compose_path.exists():
            print(f"ERROR {compose_path} not found. Run 'cds up' first.")
            return 1

        ps_cmd = [
            "docker",
            "compose",
            "-f",
            str(compose_path),
            "ps",
            "-a",
            "--format",
            "json",
        ]
        try:
            ps_result = subprocess.run(ps_cmd, capture_output=True, text=True)  # nosec B603  # noqa: S603
        except FileNotFoundError:
            print(
                "ERROR docker was not found. Install Docker and ensure it is on your PATH."
            )
            return 1

        if ps_result.returncode != 0:
            print(ps_result.stderr or "ERROR docker compose ps failed.")
            return ps_result.returncode

        services = parse_compose_ps_json(ps_result.stdout)
        grouped = group_services_by_health(services)
        use_color = (not no_color) and sys.stdout.isatty()
        print(format_state_output(grouped, use_color=use_color))
        return 0

    if args.command == "init":
        try:
            profile_path = resolve_profile_path(args.profile)
        except ValueError as exc:
            print(f"ERROR {exc}")
            return 1

        try:
            env_vars, secret_env_vars = _collect_profile_env_vars(
                profile_path, environment=args.environment
            )
        except ValueError as exc:
            print(f"ERROR {exc}")
            return 1

        output_path = (
            Path(args.output)
            if args.output
            else (resolve_project_root(profile_path) / ".env")
        )
        try:
            _write_env_file(
                output_path, env_vars, secret_env_vars, profile_path, args.force
            )
        except FileExistsError as exc:
            print(f"ERROR {exc}")
            return 1

        resolved_profile_name = args.profile or Path(profile_path).parent.name
        print(
            f"Initialized environment for {resolved_profile_name}.\n"
            "Please edit the values in the .env file, then run "
            f"`cds preflight {resolved_profile_name}`."
        )
        return 0

    if args.command == "list":
        try:
            with _resolve_list_source_roots(
                args.remote, args.ref, args.local, cli_version=_cds_version()
            ) as (profile_root, module_root):
                if args.list_command == "profiles":
                    for profile_name in list_profiles(profile_root):
                        print(profile_name)
                    return 0

                if args.list_command == "modules":
                    for module_source in list_modules(module_root):
                        print(module_source)
                    return 0

                if args.list_command == "images":
                    images = collect_module_images(module_root)
                    if not images:
                        print("No images found in modules.")
                        return 0

                    update_cache: dict[tuple[str, str | None], dict[str, object]] = {}

                    for image_entry in images:
                        dockerfile = image_entry.get("dockerfile")
                        cache_key = (
                            image_entry["image"],
                            str(dockerfile) if dockerfile is not None else None,
                        )
                        if cache_key not in update_cache:
                            update_cache[cache_key] = check_image_update(
                                image_entry["image"],
                                dockerfile=dockerfile,
                            )
                        info = update_cache[cache_key]
                        status = info["status"]
                        if status == "update-available":
                            print(
                                f"{image_entry['module']}::{image_entry['service']}: {info['image']} -> update available: {info['latest']}"
                            )
                        elif status == "up-to-date":
                            print(
                                f"{image_entry['module']}::{image_entry['service']}: {info['image']} -> up to date"
                            )
                        elif status == "local":
                            print(
                                f"{image_entry['module']}::{image_entry['service']}: {info['image']} -> local image, no remote check"
                            )
                        elif status == "unsupported-registry":
                            print(
                                f"{image_entry['module']}::{image_entry['service']}: {info['image']} -> unsupported registry"
                            )
                        elif status == "lookup-failed":
                            print(
                                f"{image_entry['module']}::{image_entry['service']}: {info['image']} -> registry lookup failed"
                            )
                        else:
                            print(
                                f"{image_entry['module']}::{image_entry['service']}: {info['image']} -> unknown status"
                            )
                    return 0
        except GetError as exc:
            print(f"ERROR {exc}", file=sys.stderr)
            return 1

    if args.command == "security":
        if args.report and args.group_by_category:
            print("ERROR --report and --group-by-category are mutually exclusive.")
            return 2

        try:
            profile_path = resolve_profile_path(args.profile)
        except ValueError as exc:
            print(f"ERROR {exc}")
            return 1

        diagnostics = validate_profile(profile_path, environment=args.environment)
        if has_errors(diagnostics):
            print_diagnostics(diagnostics)
            print("Cannot run security validation because profile validation failed.")
            return 1

        helm_plan: dict[str, Any] | None = None
        if args.target == "helm":
            helm_plan, plan_diags = build_plan(
                profile_path,
                env_file=str(resolve_env_file_path(profile_path)),
                environment=args.environment,
            )
            if helm_plan is None or has_errors(plan_diags):
                print_diagnostics(plan_diags)
                print(
                    "Cannot run Kubernetes security validation because planning failed."
                )
                return 1
            _, helm_diags = render_helm(helm_plan)
            if has_errors(helm_diags):
                print_diagnostics(helm_diags)
                print(
                    "Cannot run Kubernetes security validation because rendering failed."
                )
                return 1

        precomputed_render: PrecomputedRender | None = None
        image_verification_kwargs: dict[str, Any] = {}
        if args.verify_images:
            try:
                profile, _, _ = resolve_profile(profile_path, args.environment)
            except Exception as e:
                print(
                    Diagnostic(
                        level="error",
                        code="E095",
                        message=f"Image verification failed unexpectedly: {e}",
                        path="spec.modules",
                    ).format(),
                    file=sys.stderr,
                )
                precomputed_render = PrecomputedRender(failed=True)
                image_verification_kwargs = {"render_failed": True}
            else:
                env_file = str(resolve_env_file_path(profile_path))
                plan, plan_diags = build_plan(
                    profile_path, env_file=env_file, environment=args.environment
                )
                if has_errors(plan_diags) or plan is None:
                    print_diagnostics(plan_diags)
                    print("Cannot verify images because plan generation failed.")
                    precomputed_render = PrecomputedRender(failed=True)
                    image_verification_kwargs = {"render_failed": True}
                else:
                    compose_yaml, render_diags = render_compose(plan, env_file=env_file)
                    if has_errors(render_diags):
                        print_diagnostics(render_diags)
                        print("Cannot verify images because render failed.")
                        precomputed_render = PrecomputedRender(failed=True)
                        image_verification_kwargs = {"render_failed": True}
                    else:
                        precomputed_render = PrecomputedRender(
                            plan=plan, rendered_compose_yaml=compose_yaml
                        )
                        strict = load_saved_security_strict()
                        if profile is not None:
                            profile_class = (
                                "prod" if strict else infer_profile_class(profile)
                            )
                        else:
                            profile_class = "prod" if strict else "local"
                        image_verification_kwargs = {
                            "compose_yaml": compose_yaml,
                            "profile_class": profile_class,
                            "policy": load_policy_from_env(
                                profile_class, mode_override="full"
                            ),
                        }

        try:
            findings, diagnostics = run_security_validation(
                profile_path=Path(profile_path),
                env_file=str(resolve_env_file_path(profile_path)),
                environment=args.environment,
                strict=load_saved_security_strict(),
                redact_values=not args.reveal_secrets,
                precomputed_render=precomputed_render,
            )
        except Exception as e:
            print(
                Diagnostic(
                    level="error",
                    code="E095",
                    message=f"Security validation failed unexpectedly: {e}",
                    path="spec.modules",
                ).format(),
                file=sys.stderr,
            )
            return 2

        if helm_plan is not None:
            findings.extend(scan_k8s_security(helm_plan))
            findings.sort(
                key=lambda finding: (
                    SEVERITY_ORDER.get(finding["severity"], 99),
                    finding["rule_id"],
                    finding["path"],
                )
            )

        for diag in diagnostics:
            print(diag.format(), file=sys.stderr)

        # A W096 warning means some rendered-compose-scoped rules (e.g.
        # CDS-SEC-070) were silently skipped because the profile couldn't be
        # planned/rendered. Unlike `cds test`, this command has no separate
        # plan/render stage to surface that failure, so treat it as a
        # non-zero exit rather than reporting "No security findings." as if
        # the scan were complete.
        render_scan_skipped = any(d.code == "W096" for d in diagnostics)

        if args.verify_images:
            image_findings = _run_image_verification(
                profile_path, args.environment, **image_verification_kwargs
            )
            findings.extend(image_findings)
            findings.sort(
                key=lambda f: (
                    SEVERITY_ORDER.get(f["severity"], 99),
                    f["rule_id"],
                    f["path"],
                )
            )

        if not findings:
            if render_scan_skipped:
                print(
                    "No security findings (some checks were skipped; see warnings above)."
                )
                return 1
            print("No security findings.")
            return 0

        # --category is a display-only filter (see docs/security-compliance-
        # categories.md): it must never narrow what counts as a failing scan,
        # only what gets printed. The exit code below is deliberately
        # computed from the full, unfiltered `findings`, not
        # `displayed_findings` -- otherwise a real high-severity finding
        # outside the requested category would silently report success.
        displayed_findings = _filter_findings_by_category(findings, args.category)

        if not displayed_findings:
            print(
                f"No security findings in category: {', '.join(sorted(set(args.category)))}."
            )
        elif args.report == "nis2":
            print(NIS2_REPORT_DISCLAIMER)
            print()
            for letter, title, note, group in _group_findings_by_nis2_measure(
                displayed_findings
            ):
                print(_nis2_measure_heading(letter, title))
                if note:
                    print(f"  note: {note}")
                if not group:
                    print("  No CDS findings map to this measure.")
                for f in group:
                    print(f"[{f['severity'].upper()}] {f['rule_id']} {f['message']}")
                    print(f"  object: {f['path']}")
                    print(f"  module: {f['module']}")
                    if f["value"] is not None:
                        print(f"  value: {f['value']}")
                    for rec in f["recommendation"]:
                        print(f"  fix: {rec}")
                print()
        elif args.group_by_category:
            for category, group in _group_findings_by_category(
                displayed_findings
            ).items():
                print(_category_heading(category))
                for f in group:
                    print(f"[{f['severity'].upper()}] {f['rule_id']} {f['message']}")
                    print(f"  object: {f['path']}")
                    print(f"  module: {f['module']}")
                    if f["value"] is not None:
                        print(f"  value: {f['value']}")
                    for rec in f["recommendation"]:
                        print(f"  fix: {rec}")
                    print()
        else:
            for f in displayed_findings:
                print(f"[{f['severity'].upper()}] {f['rule_id']} {f['message']}")
                print(f"  object: {f['path']}")
                print(f"  module: {f['module']}")
                if f["value"] is not None:
                    print(f"  value: {f['value']}")
                for rec in f["recommendation"]:
                    print(f"  fix: {rec}")
                print()

        # As above: a W096 warning means some rendered-compose-scoped rules
        # were skipped, so even when only non-high findings are present the
        # scan must not report success (GHSA-mx5p-cv63-6829).
        return (
            1
            if render_scan_skipped or any(f["severity"] == "high" for f in findings)
            else 0
        )

    if args.command == "use":
        if args.clear and args.profile:
            print(
                f"ERROR --clear cannot be combined with a profile argument ('{args.profile}')."
            )
            return 1

        if args.clear:
            try:
                cleared = clear_saved_profile()
            except ConfigIOError as exc:
                print(f"ERROR {exc}")
                return 1
            if cleared:
                print(f"Cleared saved default profile ({get_config_path()}).")
            else:
                print("No saved default profile to clear.")
            return 0

        if not args.profile:
            saved_profile = load_saved_profile()
            if saved_profile:
                print(saved_profile)
            else:
                print("No default profile saved. Run `cds use <profile>` to set one.")
            return 0

        try:
            resolved = _resolve_profile_for_config(args.profile)
        except ValueError as exc:
            print(f"ERROR {exc}")
            return 1

        try:
            config_path = save_profile(resolved)
        except ConfigIOError as exc:
            print(f"ERROR {exc}")
            return 1
        print(f"Saved default profile: {args.profile} (resolves to {resolved})")
        print(f"Stored in {config_path}")
        return 0

    if args.command == "config":
        # --shared targets the committable team file (cds.shared.json), which
        # only accepts module.<id>.config.<path> overrides (issue #1220).
        target_path = (
            get_shared_config_path() if getattr(args, "shared", False) else None
        )
        if (
            target_path is not None
            and args.config_command != "list"
            and not args.key.startswith("module.")
        ):
            print(
                "ERROR Only 'module.<id>.config.<path>' keys can be stored in "
                f"the shared file ({target_path}); use the per-machine "
                ".cds/config.json for CLI-level settings."
            )
            return 1

        if args.config_command == "list":
            print(json.dumps(_read_config(target_path), indent=2, sort_keys=True))
            return 0

        if args.config_command == "get":
            value = _config_value(args.key, target_path)
            if value is None:
                print(f"ERROR Config key '{args.key}' is not set.")
                return 1
            print(json.dumps(value) if isinstance(value, bool) else value)
            return 0

        if args.config_command == "set":
            if args.key == "profile":
                try:
                    value = _resolve_profile_for_config(args.value)
                except ValueError as exc:
                    print(f"ERROR {exc}")
                    return 1
            elif args.key == "environment":
                value = args.value
                try:
                    _validate_environment_setting(value)
                except ValueError as exc:
                    print(f"ERROR {exc}")
                    return 1
            elif args.key == "security.strict":
                if args.value not in {"true", "false"}:
                    print("ERROR Config key 'security.strict' must be true or false.")
                    return 1
                value = args.value
            elif args.key == "image.source":
                if args.value not in {"build", "registry"}:
                    print(
                        "ERROR Config key 'image.source' must be 'build' or 'registry'."
                    )
                    return 1
                value = args.value
            elif args.key == "target":
                if args.value not in {"compose", "helm"}:
                    print("ERROR Config key 'target' must be 'compose' or 'helm'.")
                    return 1
                value = args.value
            elif args.key == "audit.enabled":
                if args.value not in {"true", "false"}:
                    print("ERROR Config key 'audit.enabled' must be true or false.")
                    return 1
                value = args.value
            elif args.key == "get.allowedSources":
                entries = parse_allowed_sources(args.value)
                if "*" in entries:
                    print(
                        "ERROR Config key 'get.allowedSources' does not accept '*'; "
                        "set CDS_GET_ALLOWED_SOURCES=* for a single run instead."
                    )
                    return 1
                if not entries:
                    print(
                        "ERROR Config key 'get.allowedSources' must list at least one "
                        "comma-separated 'owner' or 'owner/repo'."
                    )
                    return 1
                value = args.value
            elif args.key.startswith("module."):
                try:
                    value = _validate_module_override_setting(args.key, args.value)
                except ValueError as exc:
                    print(f"ERROR {exc}")
                    return 1
            else:
                value = args.value
            try:
                config_path = set_config_value(args.key, value, config_path=target_path)
            except ConfigIOError as exc:
                print(f"ERROR {exc}")
                return 1
            display = json.dumps(value) if args.key.startswith("module.") else value
            print(f"Set {args.key} = {display} ({config_path})")
            return 0

        try:
            removed = unset_config_value(args.key, config_path=target_path)
        except ConfigIOError as exc:
            print(f"ERROR {exc}")
            return 1
        if removed:
            print(f"Unset {args.key} ({target_path or get_config_path()})")
        else:
            print(f"Config key '{args.key}' is not set.")
        return 0

    if args.command == "check-update":
        current = _cds_version()
        latest = update_check.latest_version(use_cache=False)
        if latest is None:
            print(
                "ERROR Could not determine the latest CDS release from PyPI.",
                file=sys.stderr,
            )
            return 1
        if update_check.is_newer(latest, current):
            print(update_check.format_notice(current, latest))
        else:
            print(f"CDS {current} is up to date (latest release: {latest}).")
        return 0

    if args.command == "completion":
        print(_completion_instructions(args.shell))
        return 0

    if args.command == "diff":
        try:
            profile_path = resolve_profile_path(args.profile)
        except ValueError as exc:
            print(f"ERROR {exc}")
            return 1

        from_profile, _, from_diags = resolve_profile(
            profile_path, args.from_environment
        )
        to_profile, to_provenance, to_diags = resolve_profile(
            profile_path, args.to_environment
        )
        all_diags = from_diags + to_diags

        if from_profile is None or to_profile is None:
            print_diagnostics(all_diags)
            print("Cannot diff because one or both environments failed to resolve.")
            return 1
        if all_diags:
            print_diagnostics(all_diags)

        # Profiles only ever hold secret *references* (e.g. "secrets.db_password"),
        # never resolved secret values, so diffing the resolved profile dicts
        # directly cannot leak a secret value.
        changes: list[tuple[str, str, Any, Any]] = []
        _diff_values("", from_profile, to_profile, changes)

        # Persisted `module.<id>.config.<path>` overrides (issue #1220) apply
        # equally to both sides above, so show their effect separately: the
        # `--to` environment resolved with and without them. Values come from
        # the persisted config files (gitignored .cds/config.json and/or the
        # committable cds.shared.json) and stay secret *aliases* when set.
        persisted_changes: list[tuple[str, str, Any, Any]] = []
        if _config_value("module") or _config_value("module", get_shared_config_path()):
            to_base, _, _ = resolve_profile(
                profile_path, args.to_environment, apply_persisted=False
            )
            if to_base is not None:
                _diff_values("", to_base, to_profile, persisted_changes)

        if not changes and not persisted_changes:
            print(
                f"No differences between environment '{args.from_environment}' and '{args.to_environment}'."
            )
            return 0

        if changes:
            print(
                f"Differences from '{args.from_environment}' to '{args.to_environment}':\n"
            )
            for path, kind, old, new in sorted(changes, key=lambda c: c[0]):
                if kind == "added":
                    print(f"  + {path}: {json.dumps(new)}")
                elif kind == "removed":
                    print(f"  - {path}: {json.dumps(old)}")
                else:
                    print(f"  ~ {path}: {json.dumps(old)} -> {json.dumps(new)}")

        if persisted_changes:
            sources = sorted(
                {
                    to_provenance[path]
                    for path, _, _, _ in persisted_changes
                    if path in to_provenance
                }
            )
            print(
                f"\nPersisted module overrides ({', '.join(sources)}) applied on "
                f"top of '{args.to_environment}':"
            )
            for path, kind, old, new in sorted(persisted_changes, key=lambda c: c[0]):
                if kind == "added":
                    print(f"  + {path}: {json.dumps(new)}")
                elif kind == "removed":
                    print(f"  - {path}: {json.dumps(old)}")
                else:
                    print(f"  ~ {path}: {json.dumps(old)} -> {json.dumps(new)}")

        return 0

    print("Base validation not shown here.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
