"""The settings deciding which models load, and the layered sources every settings class reads."""

import os
from collections.abc import Iterator
from pathlib import Path
from typing import Self

from pydantic import BaseModel, model_validator
from pydantic_settings import (
    BaseSettings,
    NestedSecretsSettingsSource,
    PydanticBaseSettingsSource,
    SettingsConfigDict,
    TomlConfigSettingsSource,
)

from ..security import OperatorRoutes
from .common import ProviderEndpoint, unknown_reference
from .compute import ChunkingSettings, ComputeSettings, ConversionSettings
from .infra import NetworkSettings
from .integrations import PluginSettings
from .limits import LimitsSettings
from .llm import LlmSettings, MultimodalSettings
from .observability import LoggingSettings
from .retrieval import EmbeddingSettings, LocalEmbeddingSettings, RerankSettings
from .security import SecuritySettings

__all__ = [
    "CONFIG_FILE_ENV_VAR",
    "ENV_PREFIX",
    "ModelSettings",
]

CONFIG_FILE_ENV_VAR = "HIVEGENT_CONFIG_FILE"

_DEFAULT_CONFIG_FILE = Path("config.toml")

ENV_PREFIX = "HIVEGENT_"


def _endpoints(
    model: BaseModel, path: str = ""
) -> Iterator[tuple[str, ProviderEndpoint]]:
    """The sections of *model* naming a catalog endpoint, with their dotted paths."""
    for name, value in model:
        if isinstance(value, ProviderEndpoint):
            yield path + name, value
        elif isinstance(value, BaseModel):
            yield from _endpoints(value, f"{path}{name}.")


class ModelSettings(BaseSettings):
    """The sections that decide which models the pipelines and local retrieval load, read from init kwargs, env, credentials, TOML, defaults.

    Every reader of these sections reads them here, and `hivegent fetch`
    reads nothing else, so it downloads the models without the rest of the
    configuration, whose integrations require their secrets.  `Settings` adds
    every other section and holds these only to validate the configuration as
    a whole.  Other sections are ignored here, while `Settings` refuses unknown
    ones.
    See :meth:`settings_customise_sources` for the layered source order.
    """

    model_config = SettingsConfigDict(
        env_prefix=ENV_PREFIX,
        env_nested_delimiter="__",
        extra="ignore",
    )

    @classmethod
    def settings_customise_sources(
        cls,
        settings_cls: type[BaseSettings],
        init_settings: PydanticBaseSettingsSource,
        env_settings: PydanticBaseSettingsSource,
        dotenv_settings: PydanticBaseSettingsSource,
        file_secret_settings: PydanticBaseSettingsSource,
    ) -> tuple[PydanticBaseSettingsSource, ...]:
        """Layer credential files and a TOML config file underneath env vars.

        No ``.env`` file is read, since the working directory is the writable
        data directory in production, where a planted file would outrank the
        operator's configuration.  The TOML path is read from ``HIVEGENT_CONFIG_FILE`` so deployments can
        relocate it without code changes, and it must then exist, while a
        missing ``config.toml`` in the working directory is empty.
        Credential files come from ``$CREDENTIALS_DIRECTORY``, see the
        backend README's "Secrets are credential files".

        Raises:
            FileNotFoundError: When ``HIVEGENT_CONFIG_FILE`` names no file.
        """
        if (configured := os.environ.get(CONFIG_FILE_ENV_VAR)) is None:
            toml_path = _DEFAULT_CONFIG_FILE
        elif not (toml_path := Path(configured)).is_file():
            raise FileNotFoundError(f"{CONFIG_FILE_ENV_VAR} names no file: {toml_path}")

        credentials = NestedSecretsSettingsSource(
            file_secret_settings,
            secrets_dir=os.environ.get("CREDENTIALS_DIRECTORY"),
            secrets_dir_missing="ok",
            secrets_prefix="hivegent.",
        )

        return (
            init_settings,
            env_settings,
            credentials,
            TomlConfigSettingsSource(settings_cls, toml_file=toml_path),
        )

    logging: LoggingSettings = LoggingSettings()
    llm: LlmSettings = LlmSettings()
    multimodal: MultimodalSettings = MultimodalSettings()
    plugins: PluginSettings = PluginSettings()
    embedding: EmbeddingSettings = LocalEmbeddingSettings()
    rerank: RerankSettings | None = None
    compute: ComputeSettings = ComputeSettings()
    conversion: ConversionSettings = ConversionSettings()
    chunking: ChunkingSettings = ChunkingSettings()
    limits: LimitsSettings = LimitsSettings()
    # Read by the model clients as by every other, so the fetcher reaches their endpoints alike.
    network: NetworkSettings = NetworkSettings()
    security: SecuritySettings = SecuritySettings()

    def operator_routes(self) -> OperatorRoutes:
        """How the operator clients reach the hosts of their endpoints."""
        return OperatorRoutes(
            proxy_url=self.security.operator_proxy_url,
            direct_hosts=frozenset(self.security.operator_direct_hosts),
            unix_sockets=self.network.unix_sockets,
            proxy_hosts=None
            if self.security.operator_proxy_hosts is None
            else frozenset(self.security.operator_proxy_hosts),
        )

    @model_validator(mode="after")
    def _check_endpoints(self) -> Self:
        """Refuse a section, nested ones included, naming an unknown catalog endpoint."""
        for section, config in _endpoints(self):
            provider = self.llm.providers.get(config.endpoint)

            if provider is None:
                raise unknown_reference("Section", section, "provider")

            if not provider.inference_provider.writes_text:
                raise ValueError(
                    f"Section {section!r} names a decision model provider, which serves no OpenAI API"
                )

        return self
