"""Provider selection. Historical sessions without a provider remain Codex-owned."""
from storage.errors import ContractError
from adapters.contracts import ProviderAdapter


# The model→provider rule lives in the one model catalog (P11); its names stay importable here.
from adapters import catalog  # noqa: F401 - reached as `adapters.catalog` through the runs host
from adapters.catalog import PREFIXES, PROVIDERS, ANY_MODEL  # noqa: F401 - historical names of this module
from adapters.catalog import provider_of as _model_provider


def provider_for(model=None, provider=None, session=None):
    current = (session or {}).get("provider", "codex")
    selected = provider or (_model_provider(model) if isinstance(model, str) and model else current)
    if selected not in PROVIDERS:
        raise ContractError("provider_invalid", "Unknown execution provider")
    # An explicit Antigravity provider may run any of its models by plain identifier.
    if provider and model and provider not in ANY_MODEL and _model_provider(model) != provider:
        raise ContractError("provider_model_mismatch", "Use a claude-* model for Claude and gemini-* or antigravity/<id> for Antigravity")
    if session and session.get("sessionId") and selected != current:
        raise ContractError("provider_session_mismatch", "Start a new chat or clear the conversation before changing provider; history is retained")
    return selected


def adapter(provider) -> ProviderAdapter:
    if provider == "claude":
        from adapters import claude
        return claude
    if provider == "antigravity":
        from adapters import antigravity
        return antigravity
    if provider == "codex":
        from adapters import codex
        return codex
    raise ContractError("provider_invalid", "Unknown execution provider")


def usage(provider):
    """The provider's account usage module (`adapters/<provider>/usage.py`)."""
    import importlib
    if provider not in PROVIDERS:
        raise ContractError("provider_invalid", "Unknown execution provider")
    return importlib.import_module(f"adapters.{provider}.usage")


def side_question(provider, session, prompt, transcript):
    """A side question or recap answered without tools and outside the conversation (`adapters/side_questions.py`)."""
    from adapters import side_questions
    return side_questions.mode(provider, session), side_questions.answer(provider, session, prompt, transcript)


def for_session(session) -> ProviderAdapter:
    return adapter(session.get("provider", "codex"))


def inherited_host_policy():
    """Identify the invoking host independently of the selected child provider."""
    import os
    thread = os.environ.get("CODEX_THREAD_ID")
    if thread:
        from adapters.codex.policy import _rollout_policy
        return _rollout_policy(thread)
    return None
