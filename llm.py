import os
from functools import cache

from langchain.chat_models import init_chat_model
from langchain_core.language_models.chat_models import BaseChatModel

ROLE_ENV = {"main": "LLM_MAIN", "classifier": "LLM_CLASSIFIER", "distiller": "LLM_DISTILLER"}
CUSTOM_PREFIX = "custom:"


# --- Profile catalog: what the user chooses from ---
MODEL_PROFILES = {
    "fast": {
        "spec": "openai:gpt-6-luna",
        "label": "Fast (GPT)",
        "supports_temperature": False,
    },
    "balanced": {
        "spec": "openrouter:deepseek/deepseek-chat-v3.1",
        "label": "Balanced (DeepSeek)",
        "supports_temperature": True,
        "temperature": 0.2,
    },
    "deep": {
        "spec": "anthropic:claude-haiku-4-5-20251001",
        "label": "Thorough (Haiku)",
        "supports_temperature": True,
        "temperature": 0.0,
    },
}


def _spec(role: str) -> str:
    """Resolve a role to a model spec. Fail fast, no default."""
    var = ROLE_ENV[role]
    spec = os.environ.get(var)
    if not spec:
        raise RuntimeError(f"{var} is not set in .env — set a model spec (provider:model).")
    return spec


def _kwargs() -> dict:
    """Optional parameters: an empty value means the parameter is not sent."""
    t = os.environ.get("LLM_TEMPERATURE", "").strip()
    return {"temperature": float(t)} if t else {}


def _resolve(spec: str) -> tuple[str, dict]:
    """Return (spec_for_factory, extra_kwargs).

    The 'custom:' prefix routes an OpenAI-compatible endpoint without a dedicated
    package through the OpenAI adapter, overriding the base URL and key.
    """
    if not spec.startswith(CUSTOM_PREFIX):
        return spec, {}

    model = spec[len(CUSTOM_PREFIX):]
    base_url = os.environ.get("CUSTOM_BASE_URL")
    api_key = os.environ.get("CUSTOM_API_KEY")
    model_provider = os.environ.get("CUSTOM_MODEL_PROVIDER", "openai")
    if not base_url or not api_key:
        raise RuntimeError("The 'custom:' prefix requires CUSTOM_BASE_URL and CUSTOM_API_KEY in .env.")
    return model, {"model_provider": model_provider, "base_url": base_url, "api_key": api_key}


def resolve_profile(key: str) -> str:
    """'' → default from env; unknown → ValueError (second line of defence)."""
    k = key or os.environ.get("LLM_DEFAULT_PROFILE", "")
    if k not in MODEL_PROFILES:
        raise ValueError(f"Unknown model profile: {key!r}")
    return k


def public_profiles() -> list[dict]:
    """For the client: key + label. NO spec — provider and model are not disclosed."""
    return [{"key": k, "label": p["label"]} for k, p in MODEL_PROFILES.items()]


def _profile_kwargs(profile: dict) -> dict:
    """Temperature is a property of the profile, not a global variable."""
    if not profile.get("supports_temperature"):
        return {}
    return {"temperature": profile.get("temperature", 0.0)}


def describe_config() -> dict[str, str]:
    cfg = {f"role:{r}": _spec(r) for r in ROLE_ENV}
    cfg.update({f"profile:{k}": p["spec"] for k, p in MODEL_PROFILES.items()})
    return cfg


def config_banner() -> str:
    """One line with the resolved role configuration and profile catalog."""
    cfg = describe_config()
    line = " | ".join(f"{k}={v}" for k, v in cfg.items())

    default = os.environ.get("LLM_DEFAULT_PROFILE", "")
    if default not in MODEL_PROFILES:
        line += f"\n   ⚠ LLM_DEFAULT_PROFILE={default!r} is not in the catalog"

    return f"[LLM] {line}"


@cache
def get_profile_llm(profile_key: str) -> BaseChatModel:
    """Main model for a profile. Cache key = catalog key, so the cache is bounded by the catalog."""
    profile = MODEL_PROFILES[resolve_profile(profile_key)]
    spec, extra = _resolve(profile["spec"])
    return init_chat_model(spec, **extra, **_profile_kwargs(profile))


@cache
def get_role_llm(role: str) -> BaseChatModel:
    """Server-side role model — from operator configuration, never from the client."""
    spec, extra = _resolve(_spec(role))
    return init_chat_model(spec, **extra, **_kwargs())
