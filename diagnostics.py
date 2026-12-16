"""Application diagnostics — run MANUALLY: uv run python diagnostics.py

Complements the startup banner (llm.config_banner): the banner says WHAT is configured,
diagnostics check WHETHER it works. Makes real, paid model calls —
never wire it into an endpoint or the startup path.
"""

import os
import sys
import time
from typing import Callable, Literal
from langchain_core.exceptions import LangChainException, OutputParserException

Level = Literal["OK", "WARN", "FAIL"]
Result = tuple[Level, list[str]]

_ORDER = {"OK": 0, "WARN": 1, "FAIL": 2}
_MARK = {"OK": "OK  ", "WARN": "WARN", "FAIL": "FAIL"}

# Spec prefix → API key variable (extend when adding a provider)
PROVIDER_KEY_ENV = {
    "anthropic": "ANTHROPIC_API_KEY",
    "openai": "OPENAI_API_KEY",
    "openrouter": "OPENROUTER_API_KEY",
    "custom": "CUSTOM_API_KEY",
}



def _llm_for(key: str):
    """Key from describe_config() → model instance. 'role:main' | 'profile:fast'."""
    from llm import get_profile_llm, get_role_llm

    kind, _, name = key.partition(":")
    if kind == "profile":
        return get_profile_llm(name)
    if kind == "role":
        return get_role_llm(name)
    raise ValueError(f"Unknown config entry type: {key!r}")

# Entries that MUST support tool calling -> also probe tool_choice and structured output
ROLES_REQUIRING_TOOLS = {"profile:fast", "profile:balanced", "profile:deep", "role:main", "role:distiller", "role:classifier"}


def _query(sql: str, params=()):
    import psycopg
    with psycopg.connect(os.environ["DATABASE_URL"], connect_timeout=10) as conn:
        return conn.execute(sql, params).fetchall()
    

def _worst(a: Level, b: Level) -> Level:
    return a if _ORDER[a] >= _ORDER[b] else b


def _cap(level: Level, ceiling: Level) -> Level:
    return level if _ORDER[level] <= _ORDER[ceiling] else ceiling


# ---------------------------------------------------------------- checks

def check_env() -> Result:
    from llm import ROLE_ENV, describe_config

    lines: list[str] = []
    level: Level = "OK"

    for var in ("DATABASE_URL", "WORKSPACE_DIR", "SUPABASE_URL", *ROLE_ENV.values()):
        if not os.environ.get(var):
            lines.append(f"missing {var}")
            level = "FAIL"

    sb = os.environ.get("SUPABASE_URL", "")
    if sb and not sb.startswith("https://"):
        lines.append("SUPABASE_URL does not start with https://")
        level = "FAIL"

    uri = os.environ.get("DATABASE_URL", "")
    if uri and not uri.startswith("postgresql://"):
        lines.append("DATABASE_URL does not start with postgresql://")
        level = "FAIL"

    if level != "FAIL":
        for role, spec in describe_config().items():
            provider = spec.split(":", 1)[0]
            key_var = PROVIDER_KEY_ENV.get(provider)
            if key_var is None:
                lines.append(f"{role}: unknown prefix '{provider}' — no API key mapping")
                level = _worst(level, "WARN")
            elif not os.environ.get(key_var):
                lines.append(f"{role}: spec '{provider}:' requires {key_var} (missing)")
                level = "FAIL"

    if not lines:
        lines.append("all required variables present")
    return level, lines


def check_database() -> Result:
    if not os.environ.get("DATABASE_URL"):
        return "FAIL", ["missing DATABASE_URL"]
    t0 = time.perf_counter()
    try:
        (reg,) = _query("select to_regclass('public.checkpoints')")[0]
    except Exception as e:
        return "FAIL", [f"{type(e).__name__} — check DATABASE_URL"]
    dt = time.perf_counter() - t0
    tables = "present" if reg else "missing (setup() creates them on startup)"
    return "OK", [f"connection OK ({dt:.2f}s), checkpointer tables: {tables}"]


def check_auth_jwks() -> Result:
    from jwt import PyJWKClient
    from jwt.exceptions import PyJWKClientError, PyJWKSetError

    base = os.environ.get("SUPABASE_URL", "").rstrip("/")
    if not base:
        return "FAIL", ["missing SUPABASE_URL"]
    allowed = {"ES256", "RS256"}
    try:
        jwk_set = PyJWKClient(f"{base}/auth/v1/.well-known/jwks.json", timeout=5).get_jwk_set()
    except (PyJWKClientError, PyJWKSetError) as e:
        return "FAIL", [f"JWKS unreachable or empty: {type(e).__name__}"]

    algs = sorted({k.algorithm_name for k in jwk_set.keys})
    if not allowed & set(algs):
        return "FAIL", [f"no key with an allowed algorithm {sorted(allowed)}; found: {algs}"]
    return "OK", [f"{len(jwk_set.keys)} key(s), algorithms: {algs}"]


def check_db_threads_table() -> Result:
    try:
        (reg,) = _query("select to_regclass('public.threads')")[0]
    except Exception as e:
        return "FAIL", [f"{type(e).__name__} — check DATABASE_URL"]
    if reg is None:
        return "FAIL", ["table threads does not exist — run sql/001_threads_and_rls.sql"]
    return "OK", ["table threads exists"]


def check_db_rls_public() -> Result:
    try:
        rows = _query(
            "select c.relname from pg_class c join pg_namespace n on n.oid = c.relnamespace "
            "where n.nspname = 'public' and c.relkind in ('r', 'p') "
            "and not c.relrowsecurity order by c.relname"
        )
    except Exception as e:
        return "FAIL", [f"{type(e).__name__} — check DATABASE_URL"]
    if rows:
        return "FAIL", [f"tables in public WITHOUT RLS: {', '.join(r[0] for r in rows)}"]
    return "OK", ["all tables in public have RLS"]


def check_workspace() -> Result:
    try:
        from tools import workspace_dir
        return "OK", [f"{workspace_dir()} — write confirmed"]
    except Exception as e:
        return "FAIL", [f"{type(e).__name__}: {e}"]


def probe_tool_support(role: str) -> tuple[Level, str, float]:
    """(level, message, latency). Tells a failed call apart from a missing capability."""
    from langchain_core.tools import tool

    @tool
    def _ping(x: str) -> str:
        """Return the given text. Always use this tool."""
        return x

    t0 = time.perf_counter()
    try:
        msg = _llm_for(role).bind_tools([_ping]).invoke("Use the _ping tool with x='ok'.")
    except Exception as e:
        return "FAIL", f"ERROR: {type(e).__name__} (model unreachable or wrong name)", time.perf_counter() - t0

    dt = time.perf_counter() - t0
    if getattr(msg, "tool_calls", None):
        return "OK", "tool_calls: YES", dt
    if role in ROLES_REQUIRING_TOOLS:
        return "FAIL", "tool_calls: NO — this entry requires tools!", dt
    return "OK", "tool_calls: NO (not required for this entry)", dt


def probe_tool_choice(role: str) -> tuple[Level, str, float]:
    """Whether the backend honours a forced tool call."""
    from langchain_core.tools import tool

    @tool
    def _ping(x: str) -> str:
        """Return the given text."""
        return x

    t0 = time.perf_counter()
    try:
        # Question DELIBERATELY unrelated to the tool — without forcing, the model answers in text
        msg = _llm_for(role).bind_tools([_ping], tool_choice="any").invoke(
            "What is the capital of France?"
        )
    except (OutputParserException, LangChainException) as e:
        # LangChain-specific errors (e.g. the model does not support tool_choice)
        return "WARN", f"tool_choice: framework integration error ({type(e).__name__}: {e})", time.perf_counter() - t0
    except Exception as e:
        # Network errors, missing API key, timeouts, etc.
        return "WARN", f"infrastructure/API error ({type(e).__name__}: {e})", time.perf_counter() - t0

    dt = time.perf_counter() - t0
    if getattr(msg, "tool_calls", None):
        return "OK", "tool_choice: honoured", dt
    return "WARN", "tool_choice: IGNORED (model answered in text despite forcing)", dt


def probe_structured_output(role: str) -> tuple[Level, str, float]:
    """Whether the backend returns a response in the enforced shape."""
    from pydantic import BaseModel, Field

    class _Answer(BaseModel):
        """Capital and country."""
        city: str = Field(description="City name")
        country: str = Field(description="Country name")

    t0 = time.perf_counter()
    try:
        result = _llm_for(role).with_structured_output(_Answer).invoke("What is the capital of Germany?")
    except Exception as e:
        return "WARN", f"structured_output: unsupported ({type(e).__name__})", time.perf_counter() - t0

    dt = time.perf_counter() - t0
    if isinstance(result, _Answer) and result.city:
        return "OK", f"structured_output: OK ({result.city} / {result.country})", dt
    return "WARN", f"structured_output: unexpected shape ({type(result).__name__})", dt


def check_models() -> Result:
    from llm import describe_config

    lines: list[str] = []
    level: Level = "OK"
    for role, spec in describe_config().items():
        lvl, msg, dt = probe_tool_support(role)
        lines.append(f"{role:<12} {spec:<45} {msg}  ({dt:.2f}s)")
        level = _worst(level, lvl)

        if lvl == "OK" and role in ROLES_REQUIRING_TOOLS:
            lvl2, msg2, dt2 = probe_tool_choice(role)
            lines.append(f"{'':<12} {'':<45} {msg2}  ({dt2:.2f}s)")
            level = _worst(level, lvl2)

        if lvl == "OK":
            lvl3, msg3, dt3 = probe_structured_output(role)
            lines.append(f"{'':<12} {'':<45} {msg3}  ({dt3:.2f}s)")
            level = _worst(level, lvl3)

    return level, lines


def check_langsmith() -> Result:
    if os.environ.get("LANGSMITH_TRACING", "").lower() != "true":
        return "WARN", ["tracing disabled (LANGSMITH_TRACING != true)"]
    if not os.environ.get("LANGSMITH_API_KEY"):
        return "WARN", ["TRACING=true but LANGSMITH_API_KEY is missing"]
    try:
        from langsmith import Client
        t0 = time.perf_counter()
        list(Client().list_projects(limit=1))
        return "OK", [f"project: {os.environ.get('LANGSMITH_PROJECT', '?')} "
                      f"({time.perf_counter() - t0:.2f}s)"]
    except Exception as e:
        return "WARN", [f"{type(e).__name__} — check the key and LANGSMITH_ENDPOINT (EU region?)"]


def check_db_run_log() -> Result:
    try:
        runs, run_events, has_index = _query(
            "select to_regclass('public.runs'), to_regclass('public.run_events'), "
            "exists(select 1 from pg_indexes where schemaname = 'public' "
            "and indexname = 'uq_runs_one_running_per_thread')"
        )[0]
    except Exception as e:
        return "FAIL", [f"{type(e).__name__} — check DATABASE_URL"]
    missing = [name for name, reg in (("runs", runs), ("run_events", run_events)) if reg is None]
    if missing:
        return "FAIL", [f"missing tables: {', '.join(missing)} — run sql/002_runs_and_events.sql"]
    if not has_index:
        return "FAIL", ["missing index uq_runs_one_running_per_thread — one-run-per-thread is not enforced"]
    return "OK", ["runs, run_events and one-running-run index present"]


def check_db_api_grants() -> Result:
    try:
        rows = _query(
            "select c.relname from pg_class c join pg_namespace n on n.oid = c.relnamespace "
            "where n.nspname = 'public' and c.relkind in ('r', 'p') and ("
            " has_table_privilege('anon', c.oid, 'select,insert,update,delete,truncate') or "
            " has_table_privilege('authenticated', c.oid, 'select,insert,update,delete,truncate'))"
        )
    except Exception as e:
        return "FAIL", [f"{type(e).__name__} — check DATABASE_URL"]
    if rows:
        return "WARN", [f"API roles hold grants on: {', '.join(r[0] for r in rows)} — see sql/003"]
    return "OK", ["no grants for anon/authenticated on public tables"]


# ---------------------------------------------------------------- runner

CHECKS: list[tuple[str, Callable[[], Result], Level]] = [
    ("Environment",               check_env,              "FAIL"),
    ("Database connection",       check_database,         "FAIL"),
    ("Thread registry table",     check_db_threads_table, "FAIL"),
    ("RLS on schema public",      check_db_rls_public,    "FAIL"),
    ("Run log tables",            check_db_run_log,       "FAIL"),
    ("API role grants",           check_db_api_grants,    "WARN"),
    ("Verification keys (JWKS)",  check_auth_jwks,        "FAIL"),
    ("Tool workspace",            check_workspace,        "FAIL"),
    ("Model capabilities",        check_models,           "FAIL"),
    ("Tracing",                   check_langsmith,        "WARN"),
]


def run_all() -> int:
    from llm import config_banner
    print("=== DIAGNOSTICS ===\n")
    print(config_banner(), "\n")

    worst: Level = "OK"
    for name, func, ceiling in CHECKS:
        try:
            level, lines = func()
        except Exception as e:
            level, lines = "FAIL", [f"check crashed: {type(e).__name__}: {e}"]
        level = _cap(level, ceiling)
        worst = _worst(worst, level)
        print(f"[{_MARK[level]}] {name}")
        for line in lines:
            print(f"       {line}")
        print()

    print(f"=== RESULT: {worst} ===")
    return 1 if worst == "FAIL" else 0


if __name__ == "__main__":
    from dotenv import load_dotenv
    load_dotenv()
    sys.exit(run_all())