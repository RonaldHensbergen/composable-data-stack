"""Per-(pipeline, workflow) host-port overrides for the Docker runtime proof tests.

Under CI (CDS_CI set, see scripts/ci/compose-project-env.sh) several pipelines
share one host daemon, and one pipeline can run several docker=true workflows,
so fixed host-publish ports would collide. The ports come from CDS_*_PORT env
vars derived from CI_PIPELINE_NUMBER + CI_WORKFLOW_NAME.
"""

import os

_MODULE_PORT_ENV = {
    "postgres": "CDS_POSTGRES_PORT",
    "keydb": "CDS_KEYDB_PORT",
    "dagster": "CDS_DAGSTER_WEB_PORT",
    "superset": "CDS_SUPERSET_WEB_PORT",
}

# module-independent host-publish fields (observability stack)
_FIELD_PORT_ENV = {
    "ingestPort": "CDS_OBS_INGEST_PORT",
    "otlpHttpPort": "CDS_OBS_OTLP_PORT",
    "healthPort": "CDS_OBS_HEALTH_PORT",
}


def ci_port(env_name: str, default: int) -> int:
    if not os.getenv("CDS_CI"):
        return default
    return int(os.environ.get(env_name, str(default)))


def patch_plan_ports(plan):
    """Rewrite host-publish port fields in a built plan to per-pipeline values."""
    if not os.getenv("CDS_CI"):
        return plan

    def walk(obj):
        if isinstance(obj, dict):
            cfg = obj.get("config")
            if isinstance(cfg, dict):
                module_env = _MODULE_PORT_ENV.get(obj.get("id"))
                for field, current in list(cfg.items()):
                    env_name = None
                    if field in ("port", "webPort") and module_env:
                        env_name = module_env
                    elif field in _FIELD_PORT_ENV:
                        env_name = _FIELD_PORT_ENV[field]
                    if env_name and isinstance(current, int):
                        cfg[field] = ci_port(env_name, current)
            for value in obj.values():
                walk(value)
        elif isinstance(obj, list):
            for value in obj:
                walk(value)

    walk(plan)
    return plan
