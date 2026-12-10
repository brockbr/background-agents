from __future__ import annotations

import asyncio
import json
import os
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from sandbox_runtime import self_hosted_provider
from sandbox_runtime.bedrock_provider import opencode_model_id
from sandbox_runtime.entrypoint import build_supervisor
from sandbox_runtime.harness.opencode_stream import OpenCodePromptStream
from sandbox_runtime.opencode_server import OpenCodeServer
from sandbox_runtime.runtime_config import OpenCodeConfig
from sandbox_runtime.self_hosted_provider import (
    API_KEY_ENV,
    BASE_URL_ENV,
    CONTEXT_LIMIT_ENV,
    DEFAULT_CONTEXT_LIMIT,
    DEFAULT_OUTPUT_LIMIT,
    MODEL_ENV,
    OUTPUT_LIMIT_ENV,
    SUPPORTS_IMAGES_ENV,
    consume_environment,
    self_hosted_provider_config,
    self_hosted_settings,
)
from tests.runtime_helpers import make_runtime_config

if TYPE_CHECKING:
    from pathlib import Path

ENDPOINT = {BASE_URL_ENV: "http://vllm.internal:8000/v1", MODEL_ENV: "qwen3.6-35b-a3b"}


@pytest.fixture
def endpoint_env(monkeypatch):
    for name, value in ENDPOINT.items():
        monkeypatch.setenv(name, value)
    return monkeypatch


def server(tmp_path: Path, provider: str = "self-hosted", model: str = "default"):
    warnings: list[dict] = []
    config = OpenCodeConfig(
        provider=provider,
        model=model,
        mcp_servers=(),
        has_repository=True,
        workspace_path=tmp_path,
        session_id="sess-1",
    )
    instance = OpenCodeServer(
        config,
        asyncio.Event(),
        MagicMock(),
        lambda **kwargs: warnings.append(kwargs),
        environ={},
    )
    return instance, warnings


# --- intake ---------------------------------------------------------------


def test_settings_from_the_environment(endpoint_env):
    endpoint_env.setenv(API_KEY_ENV, "sk-local")
    endpoint_env.setenv(CONTEXT_LIMIT_ENV, "262144")
    consume_environment(os.environ)
    intake = self_hosted_settings(os.environ)
    assert intake.warnings == []
    settings = intake.settings
    assert settings is not None
    assert settings.base_url == "http://vllm.internal:8000/v1"
    assert settings.model == "qwen3.6-35b-a3b"
    assert settings.api_key == "sk-local"
    assert settings.context_limit == 262_144
    assert settings.output_limit == DEFAULT_OUTPUT_LIMIT
    assert settings.supports_images is False


def test_consume_pops_the_key_only_and_is_idempotent(endpoint_env):
    endpoint_env.setenv(API_KEY_ENV, "sk-local")
    consume_environment(os.environ)
    assert API_KEY_ENV not in os.environ
    assert os.environ[BASE_URL_ENV] == ENDPOINT[BASE_URL_ENV]
    consume_environment(os.environ)  # a restart in the same process
    assert self_hosted_settings(os.environ).settings.api_key == "sk-local"


def test_trims_whitespace_and_trailing_slash():
    intake = self_hosted_settings({BASE_URL_ENV: " http://host:8000/v1/ ", MODEL_ENV: " m \n"})
    assert intake.settings.base_url == "http://host:8000/v1"
    assert intake.settings.model == "m"


@pytest.mark.parametrize(
    ("env", "missing"),
    [
        ({}, [BASE_URL_ENV, MODEL_ENV]),
        ({MODEL_ENV: "m"}, [BASE_URL_ENV]),
        ({BASE_URL_ENV: "http://h/v1"}, [MODEL_ENV]),
        ({BASE_URL_ENV: "  ", MODEL_ENV: "m"}, [BASE_URL_ENV]),
    ],
)
def test_missing_required_settings(env, missing):
    intake = self_hosted_settings(env)
    assert intake.settings is None
    assert len(intake.warnings) == 1
    for name in missing:
        assert name in intake.warnings[0]
    assert "Model providers" in intake.warnings[0]


@pytest.mark.parametrize("raw", ["0", "-5", "lots", "1.5"])
def test_invalid_limits_fall_back_with_a_warning(raw):
    intake = self_hosted_settings({**ENDPOINT, OUTPUT_LIMIT_ENV: raw})
    assert intake.settings.output_limit == DEFAULT_OUTPUT_LIMIT
    assert intake.settings.context_limit == DEFAULT_CONTEXT_LIMIT
    assert any(OUTPUT_LIMIT_ENV in warning for warning in intake.warnings)


def test_warns_on_url_without_scheme():
    intake = self_hosted_settings({**ENDPOINT, BASE_URL_ENV: "vllm.internal:8000/v1"})
    assert intake.settings is not None
    assert any("http://" in warning for warning in intake.warnings)


@pytest.mark.parametrize("raw", ["true", "TRUE", "1", "yes", " on "])
def test_images_on(raw):
    intake = self_hosted_settings({**ENDPOINT, SUPPORTS_IMAGES_ENV: raw})
    assert intake.warnings == []
    assert intake.settings.supports_images is True


@pytest.mark.parametrize("raw", ["false", "0", "no", "off", ""])
def test_images_off(raw):
    intake = self_hosted_settings({**ENDPOINT, SUPPORTS_IMAGES_ENV: raw})
    assert intake.warnings == []
    assert intake.settings.supports_images is False


def test_images_invalid_value_warns_and_stays_off():
    intake = self_hosted_settings({**ENDPOINT, SUPPORTS_IMAGES_ENV: "maybe"})
    assert intake.settings.supports_images is False
    assert any(SUPPORTS_IMAGES_ENV in warning for warning in intake.warnings)


# --- provider config -------------------------------------------------------


def test_provider_config_text_only():
    entry = self_hosted_provider_config(self_hosted_settings(ENDPOINT).settings)
    assert entry == {
        "npm": "@ai-sdk/openai-compatible",
        "name": "Self-hosted",
        "options": {"baseURL": "http://vllm.internal:8000/v1"},
        "models": {
            "qwen3.6-35b-a3b": {
                "name": "qwen3.6-35b-a3b",
                "tool_call": True,
                # Declared even when off: OpenCode 2 sends images to undeclared models.
                "attachment": False,
                "modalities": {"input": ["text"], "output": ["text"]},
                "limit": {"context": DEFAULT_CONTEXT_LIMIT, "output": DEFAULT_OUTPUT_LIMIT},
            }
        },
    }


def test_provider_config_with_key_and_images(endpoint_env):
    endpoint_env.setenv(API_KEY_ENV, "sk-local")
    endpoint_env.setenv(SUPPORTS_IMAGES_ENV, "true")
    consume_environment(os.environ)
    entry = self_hosted_provider_config(self_hosted_settings(os.environ).settings)
    assert entry["options"]["apiKey"] == "sk-local"
    model = entry["models"]["qwen3.6-35b-a3b"]
    assert model["attachment"] is True
    assert model["modalities"] == {"input": ["text", "image"], "output": ["text"]}


# --- OpenCode server -------------------------------------------------------


def test_build_config_targets_the_served_model(endpoint_env, tmp_path):
    endpoint_env.setenv(API_KEY_ENV, "sk-local")
    consume_environment(os.environ)
    instance, _ = server(tmp_path)
    config = instance.build_config({})
    assert config["model"] == "self-hosted/qwen3.6-35b-a3b"
    entry = config["provider"]["self-hosted"]
    assert entry["options"] == {"baseURL": "http://vllm.internal:8000/v1", "apiKey": "sk-local"}
    # The key reaches OpenCode through its config only, never the environment.
    assert API_KEY_ENV not in os.environ


def test_build_config_without_settings_keeps_the_placeholder(tmp_path):
    instance, _ = server(tmp_path)
    config = instance.build_config({})
    assert config["model"] == "self-hosted/default"
    assert "self-hosted" not in config["provider"]


def test_other_sessions_also_get_the_provider_when_configured(endpoint_env, tmp_path):
    """A session can switch to the self-hosted model mid-way, so the entry is always present."""
    instance, _ = server(tmp_path, provider="anthropic", model="claude-haiku-4-5")
    config = instance.build_config({})
    assert config["model"] == "anthropic/claude-haiku-4-5"
    assert "self-hosted" in config["provider"]


async def test_start_records_a_boot_warning_when_settings_are_missing(tmp_path):
    instance, warnings = server(tmp_path)
    with (
        patch.object(instance, "_assemble_workspace_opencode"),
        patch.object(instance, "_install_skills", return_value={}),
        patch.object(instance, "_install_plugins", return_value={}),
        patch("sandbox_runtime.opencode_server.install_bin_scripts"),
        patch(
            "sandbox_runtime.opencode_server.asyncio.create_subprocess_exec",
            side_effect=RuntimeError("stop here"),
        ),
        pytest.raises(RuntimeError, match="stop here"),
    ):
        await instance.start([], tmp_path)
    assert [w["scope"] for w in warnings] == ["model"]
    assert MODEL_ENV in warnings[0]["message"]


# --- model id mapping (supervisor and bridge) ------------------------------


def test_model_id_maps_to_the_served_name(endpoint_env):
    assert opencode_model_id("self-hosted", "default") == "qwen3.6-35b-a3b"
    assert opencode_model_id("anthropic", "claude-haiku-4-5") == "claude-haiku-4-5"


def test_model_id_without_settings_is_the_placeholder():
    assert opencode_model_id("self-hosted", "default") == "default"


async def test_bridge_selects_the_served_model(endpoint_env):
    client = MagicMock()
    client.model_variants = AsyncMock(return_value=[])
    client.select_model = AsyncMock()
    stream = OpenCodePromptStream(
        client=client,
        attachment_processor=MagicMock(),
        log=MagicMock(),
        sse_inactivity_timeout_seconds=1,
        prompt_max_duration_seconds=1,
        prompt_cleanup_timeout_seconds=1,
    )
    await stream._select_model("oc-1", "self-hosted/default", None)
    client.select_model.assert_awaited_once_with(
        "oc-1", {"providerID": "self-hosted", "id": "qwen3.6-35b-a3b"}
    )


def test_build_supervisor_consumes_the_key_before_any_child_exists(endpoint_env, tmp_path):
    endpoint_env.setenv(API_KEY_ENV, "sk-local")
    seen: dict[str, bool] = {}

    def spy(*_args, **_kwargs):
        seen["key_in_env"] = API_KEY_ENV in os.environ
        seen["model_in_env"] = MODEL_ENV in os.environ
        return MagicMock()

    config = make_runtime_config(
        {
            "SANDBOX_ID": "sb",
            "REPO_OWNER": "acme",
            "REPO_NAME": "app",
            "CONTROL_PLANE_URL": "https://cp.example.com/",
            "SANDBOX_AUTH_TOKEN": "t",
            "SESSION_CONFIG": json.dumps({"session_id": "s"}),
        },
        workspace_path=tmp_path,
    )
    with (
        patch("sandbox_runtime.entrypoint.RuntimeConfig.from_env", return_value=config),
        patch("sandbox_runtime.entrypoint.RepositoryBoot", side_effect=spy),
    ):
        build_supervisor(asyncio.Event())
    assert seen == {"key_in_env": False, "model_in_env": True}
    assert self_hosted_provider.self_hosted_settings(os.environ).settings.api_key == "sk-local"
