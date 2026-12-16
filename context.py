from dataclasses import dataclass


@dataclass(frozen=True)
class RunContext:
    """Per-run choices. Catalog KEYS only —
    resolving a key to a model spec or prompt happens on the server."""

    profile: str = ""        # "" = default from LLM_DEFAULT_PROFILE
    persona: str = ""        # "" = default from LLM_DEFAULT_PERSONA