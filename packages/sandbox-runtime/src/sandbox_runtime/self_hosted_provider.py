"""Self-hosted OpenAI-compatible endpoint for OpenCode: settings intake, provider config, model id.

The control plane injects ``SELF_HOSTED_*`` from the ``self-hosted`` model provider's
connection (Settings > Model providers): the endpoint's base URL, the model name it
serves, an optional API key, optional context/output limits and whether the model
accepts images. The catalog has one fixed model, ``self-hosted/default``; it stands
for whatever ``SELF_HOSTED_MODEL`` names.

``consume_environment`` removes ``SELF_HOSTED_API_KEY`` from ``os.environ`` once and
keeps it in this module, so a repository's own tools never see it; it reaches
OpenCode only through its config. The other settings are not secret and stay in
``os.environ``: the bridge is a separate process that maps ``self-hosted/default``
to the served model name the same way the supervisor does.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Final

if TYPE_CHECKING:
    from collections.abc import Mapping, MutableMapping

SELF_HOSTED_PROVIDER_ID: Final = "self-hosted"

BASE_URL_ENV: Final = "SELF_HOSTED_BASE_URL"
MODEL_ENV: Final = "SELF_HOSTED_MODEL"
API_KEY_ENV: Final = "SELF_HOSTED_API_KEY"
CONTEXT_LIMIT_ENV: Final = "SELF_HOSTED_CONTEXT_LIMIT"
OUTPUT_LIMIT_ENV: Final = "SELF_HOSTED_OUTPUT_LIMIT"
SUPPORTS_IMAGES_ENV: Final = "SELF_HOSTED_SUPPORTS_IMAGES"

DEFAULT_CONTEXT_LIMIT: Final = 131_072
DEFAULT_OUTPUT_LIMIT: Final = 32_768

_TRUE: Final = frozenset({"1", "true", "yes", "on"})
_FALSE: Final = frozenset({"0", "false", "no", "off"})

# Module state: the process environment no longer holds the key after intake.
_api_key: str | None = None


def consume_environment(environ: MutableMapping[str, str]) -> None:
    """Move the API key out of ``environ`` into module state.

    Idempotent: a repeat call (a restart in the same process) finds nothing in
    ``environ`` and keeps what the first call stored.
    """
    global _api_key
    value = (environ.pop(API_KEY_ENV, None) or "").strip()
    if value:
        _api_key = value


def reset_for_tests() -> None:
    global _api_key
    _api_key = None


@dataclass(frozen=True)
class SelfHostedSettings:
    base_url: str
    model: str
    api_key: str | None
    context_limit: int
    output_limit: int
    supports_images: bool


@dataclass(frozen=True)
class SelfHostedIntake:
    """``settings`` is ``None`` when a required setting is missing; ``warnings`` say why."""

    settings: SelfHostedSettings | None
    warnings: list[str] = field(default_factory=list)


def served_model(environ: Mapping[str, str]) -> str | None:
    """The model name the endpoint expects: what ``self-hosted/default`` stands for."""
    return (environ.get(MODEL_ENV) or "").strip() or None


def opencode_model_id(model_id: str, environ: Mapping[str, str]) -> str:
    """``model_id`` as OpenCode knows it: the served name, else the catalog placeholder."""
    return served_model(environ) or model_id


def _limit(environ: Mapping[str, str], name: str, default: int, warnings: list[str]) -> int:
    raw = (environ.get(name) or "").strip()
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError:
        value = 0
    if value <= 0:
        warnings.append(f"{name}={raw!r} is not a positive integer; using {default}")
        return default
    return value


def _flag(environ: Mapping[str, str], name: str, warnings: list[str]) -> bool:
    raw = (environ.get(name) or "").strip()
    if not raw or raw.lower() in _FALSE:
        return False
    if raw.lower() in _TRUE:
        return True
    warnings.append(f"{name}={raw!r} is not true/false; treating it as false")
    return False


def self_hosted_settings(environ: Mapping[str, str]) -> SelfHostedIntake:
    """Read the non-secret ``SELF_HOSTED_*`` settings plus the consumed API key."""
    base_url = (environ.get(BASE_URL_ENV) or "").strip().rstrip("/")
    model = served_model(environ) or ""
    missing = [name for name, value in ((BASE_URL_ENV, base_url), (MODEL_ENV, model)) if not value]
    if missing:
        return SelfHostedIntake(
            settings=None,
            warnings=[
                "Self-hosted model is selected but its "
                + " and ".join(missing)
                + (" is" if len(missing) == 1 else " are")
                + " not set. Connect the Self-hosted provider under Settings > Model providers."
            ],
        )
    warnings: list[str] = []
    if not base_url.startswith(("http://", "https://")):
        warnings.append(f"{BASE_URL_ENV} should start with http:// or https:// (got {base_url!r})")
    return SelfHostedIntake(
        settings=SelfHostedSettings(
            base_url=base_url,
            model=model,
            api_key=_api_key,
            context_limit=_limit(environ, CONTEXT_LIMIT_ENV, DEFAULT_CONTEXT_LIMIT, warnings),
            output_limit=_limit(environ, OUTPUT_LIMIT_ENV, DEFAULT_OUTPUT_LIMIT, warnings),
            supports_images=_flag(environ, SUPPORTS_IMAGES_ENV, warnings),
        ),
        warnings=warnings,
    )


def self_hosted_provider_config(settings: SelfHostedSettings) -> dict[str, Any]:
    """The OpenCode ``provider`` entry: an ``@ai-sdk/openai-compatible`` provider, one model."""
    options: dict[str, Any] = {"baseURL": settings.base_url}
    if settings.api_key:
        options["apiKey"] = settings.api_key
    # Modalities are always declared. OpenCode 2 sends images to a custom model that
    # declares none (OpenCode 1 did the opposite); with ``input: ["text"]`` it swaps
    # image parts for an "unsupported" note before the request leaves the sandbox.
    # Images are opt-in: a text-only server rejects image content.
    model: dict[str, Any] = {
        "name": settings.model,
        "tool_call": True,
        "attachment": settings.supports_images,
        "modalities": {
            "input": ["text", "image"] if settings.supports_images else ["text"],
            "output": ["text"],
        },
        "limit": {"context": settings.context_limit, "output": settings.output_limit},
    }
    return {
        "npm": "@ai-sdk/openai-compatible",
        "name": "Self-hosted",
        "options": options,
        "models": {settings.model: model},
    }
