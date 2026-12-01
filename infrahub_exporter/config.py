import logging
import os
import re

import yaml
from pydantic import BaseModel, Field, field_validator, model_validator
from pydantic_settings import BaseSettings

logger = logging.getLogger("infrahub-sidecar")


# --- Metrics Configuration ---
class MetricsKind(BaseModel):
    """Defines filter and parameters for a specific Infrahub Kind."""

    kind: str
    include: list[str] = Field(default_factory=list)
    filters: list[dict[str, str]] = Field(default_factory=list)


class MetricsConfig(BaseModel):
    """Configuration for metrics collection."""

    kind: list[MetricsKind] = Field(default_factory=list)

    @field_validator("kind")
    @classmethod
    def _one_entry_per_kind(cls, kinds: list[MetricsKind]) -> list[MetricsKind]:
        # Each kind produces one info metric, so a second entry for the same
        # kind would overwrite the first one's values.
        seen: set[str] = set()
        duplicates: list[str] = []
        for entry in kinds:
            if entry.kind in seen and entry.kind not in duplicates:
                duplicates.append(entry.kind)
            seen.add(entry.kind)
        if duplicates:
            raise ValueError(
                "each kind may appear only once in metrics.kind; "
                f"duplicated: {', '.join(duplicates)}"
            )
        return kinds


# --- Infrahub Configuration ---
class InfrahubConfig(BaseModel):
    """Configuration for Infrahub connection."""

    address: str = Field(
        default="http://localhost:8000", description="Infrahub API base URL"
    )
    token: str = Field(..., description="Bearer token for Infrahub authentication")
    branch: str = Field(default="main", description="Git branch or version to query")


# --- Exporters Configuration ---
_FASTAPI_PATHS = frozenset(
    {"/docs", "/docs/oauth2-redirect", "/redoc", "/openapi.json"}
)
"""Paths of the API documentation routes that FastAPI adds by default."""

_UNROUTABLE_PATH_CHARACTERS = frozenset("?#{}")
"""Characters that stop a path from being requested, or make it match other paths."""


class PrometheusConfig(BaseModel):
    """Configuration for Prometheus exporter."""

    enabled: bool = Field(
        default=False, description="Enable Prometheus metrics endpoint"
    )
    metrics_path: str = Field(
        default="/metrics", description="HTTP path for metrics exposure"
    )
    exporter_metrics: bool = Field(
        default=False,
        description=(
            "Export the time of the last successful poll of each kind and of the "
            "last successful refresh of each discovery query"
        ),
    )

    @field_validator("metrics_path")
    @classmethod
    def _metrics_path_is_free(cls, path: str) -> str:
        # The health check owns "/" and service discovery owns "/sd/".
        if not path.startswith("/"):
            raise ValueError(f"metrics_path must start with '/': {path!r}")
        # '?' and '#' end the path of a request, so the endpoint could never be
        # reached; '{' and '}' make a route that matches other paths, such as
        # the service discovery endpoints registered after it.
        if not path.isprintable() or _UNROUTABLE_PATH_CHARACTERS.intersection(path):
            raise ValueError(
                f"metrics_path {path!r} contains '?', '#', '{{', '}}' or a "
                "control character"
            )
        if path == "/" or path == "/sd" or path.startswith("/sd/"):
            raise ValueError(
                f"metrics_path {path!r} is used by the health check or by "
                "service discovery"
            )
        # FastAPI registers these routes before the metrics endpoint, so they
        # would answer instead of it.
        if path in _FASTAPI_PATHS:
            raise ValueError(
                f"metrics_path {path!r} is used by the API documentation of the "
                "HTTP server"
            )
        return path


class OTLPConfig(BaseModel):
    """Configuration for OTLP exporter."""

    enabled: bool = Field(
        default=False, description="Enable OpenTelemetry exporting via OTLP"
    )
    endpoint: str = Field(
        default="http://otel-collector:4317", description="OTLP collector endpoint URL"
    )
    timeout_seconds: int = Field(
        default=10, gt=0, description="Request timeout in seconds for OTLP exporter"
    )


class ExportersConfig(BaseModel):
    prometheus: PrometheusConfig = Field(default_factory=PrometheusConfig)
    otlp: OTLPConfig = Field(default_factory=OTLPConfig)


# --- Service Discovery Configuration ---
_SIMPLE_QUERY_NAME = re.compile(r"[A-Za-z0-9_-]+")
_UNROUTABLE_CHARACTERS = _UNROUTABLE_PATH_CHARACTERS | {"/"}
"""Characters that stop /sd/<name> from being requested, or make it match other paths."""


def split_field_path(path: str) -> list[str]:
    """Split a field path into its parts, or raise ValueError if it can never match.

    Parts are separated by dots. A part ending in `[]` reads every item of a
    list or of relationship edges and ends the path.
    """
    parts = path.split(".")
    for part in parts:
        field = part[:-2] if part.endswith("[]") else part
        if not field or "[" in field or "]" in field:
            raise ValueError(f"invalid field path {path!r}: invalid part {part!r}")
    return parts


def _check_field_path(path: str) -> str:
    parts = split_field_path(path)
    for index, part in enumerate(parts[:-1]):
        if part.endswith("[]"):
            # A part after [] is ignored, so the path reads the same values
            # as the path that ends at the [] part.
            ignored = ".".join(parts[index + 1 :])
            logger.warning(
                f"field path {path!r}: {ignored!r} after {part!r} is ignored"
            )
            break
    return path


class ServiceDiscoveryQuery(BaseModel):
    """Configuration for a single service discovery GraphQL query."""

    @model_validator(mode="before")
    @classmethod
    def _warn_about_unknown_keys(cls, data: object) -> object:
        # An unknown key, such as a misspelled one, has no effect.
        if isinstance(data, dict):
            # YAML can give keys that are not text, such as `on:` (a boolean).
            unknown = sorted(str(key) for key in set(data) - set(cls.model_fields))
            if unknown:
                logger.warning(
                    f"discovery query {data.get('file_path')!r}: unknown keys "
                    f"{', '.join(unknown)} have no effect"
                )
        return data

    file_path: str
    target_field: str
    refresh_interval_seconds: int = Field(default=60, gt=0)
    label_mappings: dict[str, str] = Field(default_factory=dict)
    port_field: str | None = None
    name: str = Field(
        default="",
        description=(
            "Name of the query and of its /sd/<name> endpoint. Defaults to the "
            "file name up to its first dot."
        ),
    )
    endpoint_path: str | None = Field(
        default=None, description="Has no effect. Kept so that older files load."
    )

    @field_validator("name", mode="before")
    @classmethod
    def _empty_name_is_not_set(cls, name: object) -> object:
        # `name:` with no value in YAML is null: use the file name.
        return "" if name is None else name

    @model_validator(mode="after")
    def _resolve_name(self) -> "ServiceDiscoveryQuery":
        if not self.name:
            self.name = self.file_path.split("/")[-1].split(".")[0]
        if (
            not self.name
            or not self.name.isprintable()
            or _UNROUTABLE_CHARACTERS.intersection(self.name)
        ):
            raise ValueError(
                f"discovery query {self.file_path!r} has the name {self.name!r}, "
                "which cannot be the endpoint /sd/<name>: it is empty, or contains "
                "'/', '?', '#', '{', '}' or a control character. "
                "Set 'name' for this query."
            )
        if not _SIMPLE_QUERY_NAME.fullmatch(self.name):
            logger.warning(
                f"discovery query {self.file_path!r} has the name {self.name!r}, "
                "which contains characters other than letters, digits, '-' and "
                "'_'. Prometheus must request /sd/<name> URL-encoded. Set 'name' "
                "to use a simpler endpoint."
            )
        if self.endpoint_path is not None:
            logger.warning(
                f"discovery query '{self.name}': endpoint_path has no effect; "
                f"the endpoint is "
                f"/sd/{self.name}. Remove endpoint_path, and set name to change "
                "the endpoint."
            )
        return self

    @field_validator("target_field")
    @classmethod
    def _target_field_is_a_path(cls, path: str) -> str:
        return _check_field_path(path)

    @field_validator("port_field")
    @classmethod
    def _port_field_is_a_path(cls, path: str | None) -> str | None:
        # An empty port_field meant no port in earlier versions.
        return _check_field_path(path) if path else None

    @field_validator("label_mappings")
    @classmethod
    def _label_mappings_are_paths(cls, mappings: dict[str, str]) -> dict[str, str]:
        for path in mappings.values():
            _check_field_path(path)
        return mappings


class ServiceDiscoveryConfig(BaseModel):
    """Configuration for Prometheus HTTP Service Discovery."""

    enabled: bool = Field(default=False)
    queries: list[ServiceDiscoveryQuery] = Field(default_factory=list)

    @field_validator("queries")
    @classmethod
    def _one_query_per_name(
        cls, queries: list[ServiceDiscoveryQuery]
    ) -> list[ServiceDiscoveryQuery]:
        # The name sets the /sd/<name> path and the cache entry, so a second
        # query with the same name would never be served.
        seen: set[str] = set()
        duplicates: list[str] = []
        for query in queries:
            if query.name in seen and query.name not in duplicates:
                duplicates.append(query.name)
            seen.add(query.name)
        if duplicates:
            raise ValueError(
                "each query name may appear only once in "
                f"service_discovery.queries; duplicated: {', '.join(duplicates)}"
            )
        return queries


# --- Sidecar Settings ---
class SidecarSettings(BaseSettings):
    """Main configuration for the sidecar service."""

    infrahub: InfrahubConfig
    exporters: ExportersConfig = Field(default_factory=ExportersConfig)
    service_discovery: ServiceDiscoveryConfig = Field(
        default_factory=ServiceDiscoveryConfig
    )
    metrics: MetricsConfig = Field(default_factory=MetricsConfig)
    poll_interval_seconds: int = Field(default=60, gt=1)
    listen_address: str = Field(default="0.0.0.0")
    listen_port: int = Field(default=8001, gt=0)
    log_level: str = Field(default="INFO")

    class Config:
        env_prefix = "INFRAHUB_SIDECAR_"
        case_sensitive = False

    @classmethod
    def load(cls, path: str) -> "SidecarSettings":
        """Load configuration from a YAML file and validate with Pydantic."""
        if not os.path.exists(path):
            raise FileNotFoundError(f"Configuration file not found: {path}")

        with open(path, "r") as f:
            raw = yaml.safe_load(f)

        if not isinstance(raw, dict) or not raw:
            raise ValueError(f"Empty or invalid YAML in configuration file: {path}")

        # Instantiate and validate nested settings
        return cls(**raw)
