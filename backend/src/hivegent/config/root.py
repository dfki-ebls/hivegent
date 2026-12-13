"""The root settings, the model settings with every other section."""

import os
from pathlib import Path
from typing import Self

from pydantic import model_validator
from pydantic_settings import SettingsConfigDict

from ..security import origin
from .common import CatalogId
from .compute import IsolationSettings, JobSettings
from .infra import DatabaseSettings
from .integrations import (
    ApiSettings,
    HttpMcpServer,
    McpServer,
    McpSettings,
    RagoldSettings,
    SourceSettings,
    SqlDatabaseSettings,
)
from .limits import RateLimitSettings
from .llm import SubagentSettings
from .models import CONFIG_FILE_ENV_VAR, ENV_PREFIX, ModelSettings
from .observability import DebugSettings, LogfireSettings, TransparencySettings
from .security import AuthSettings, ClaimSettings
from .tools import (
    ConversationSettings,
    SandboxSettings,
    SkillSettings,
    TmpSettings,
    ToolsSettings,
)

__all__ = ["Settings"]


class Settings(ModelSettings):
    """Application settings, the model settings with every other section, from the same layered sources.

    Unlike the model settings, an unknown section is refused, in the TOML
    file as in the environment.
    """

    model_config = SettingsConfigDict(extra="forbid")

    subagents: SubagentSettings = SubagentSettings()
    logfire: LogfireSettings = LogfireSettings()
    debug: DebugSettings = DebugSettings()
    transparency: TransparencySettings | None = None
    ragold: RagoldSettings = RagoldSettings()
    mcp: McpSettings = McpSettings()
    # The external MCP servers, keyed by the id that prefixes their tools.
    mcp_servers: dict[CatalogId, McpServer] = {}
    # The SQL databases and HTTP APIs offered as tools, whose ids prefix them like a server's.
    databases: dict[CatalogId, SqlDatabaseSettings] = {}
    apis: dict[CatalogId, ApiSettings] = {}
    # The external sources, keyed by the id that names their root `/mnt/<id>`.
    sources: dict[CatalogId, SourceSettings] = {}
    claims: ClaimSettings = ClaimSettings()
    auth: AuthSettings = AuthSettings()
    tools: ToolsSettings = ToolsSettings()
    sandbox: SandboxSettings = SandboxSettings()
    conversations: ConversationSettings = ConversationSettings()
    tmp: TmpSettings = TmpSettings()
    skills: SkillSettings = SkillSettings()
    rate_limits: RateLimitSettings = RateLimitSettings()
    jobs: JobSettings = JobSettings()
    isolation: IsolationSettings = IsolationSettings()
    db: DatabaseSettings = DatabaseSettings()

    data_dir: Path = Path("data")
    # Where the handbook is served, which the SPA links to, or none to hide the link.
    docs_url: str | None = None
    # The operator's explicit consent to the additional terms in `TERMS`,
    # without which the server refuses to start.
    accept_terms: bool = False

    @model_validator(mode="after")
    def _check_env(self) -> Self:
        """Refuse a ``HIVEGENT_*`` variable naming no section, as the sections refuse unknown keys."""
        fields = type(self).model_fields
        unknown = sorted(
            name
            for name in os.environ
            if name.startswith(ENV_PREFIX)
            and name != CONFIG_FILE_ENV_VAR
            and name.removeprefix(ENV_PREFIX).split("__")[0].lower() not in fields
        )

        if unknown:
            raise ValueError(
                f"Unknown settings in the environment: {', '.join(unknown)}"
            )

        return self

    @model_validator(mode="after")
    def _check_operator_hosts(self) -> Self:
        """Refuse an operator endpoint that no route of a confined backend reaches."""
        servers = [
            server
            for server in self.mcp_servers.values()
            if isinstance(server, HttpMcpServer)
        ]
        urls = [
            self.auth.issuer,
            self.tools.search_url,
            *(provider.base_url for provider in self.llm.providers.values()),
            *(api.url for api in self.apis.values()),
            *(server.url for server in servers),
            *(server.oauth.issuer for server in servers if server.oauth),
            *(str(source.url) for source in self.sources.values() if source.url),
        ]
        hosts = [origin(url)[1] for url in urls if url]
        hosts += [host for source in self.sources.values() for host in source.hosts]

        if missing := self.operator_routes().unreachable(hosts):
            raise ValueError(
                f"No operator route reaches {', '.join(missing)}, "
                "add it to security.operator_direct_hosts or security.operator_proxy_hosts"
            )

        return self

    @model_validator(mode="after")
    def _check_tool_ids(self) -> Self:
        """Refuse an id that prefixes the tools of two servers, databases, or APIs."""
        ids = [*self.mcp_servers, *self.databases, *self.apis]

        if taken := sorted({name for name in ids if ids.count(name) > 1}):
            raise ValueError(f"Tool prefixes are used twice: {', '.join(taken)}")

        return self
