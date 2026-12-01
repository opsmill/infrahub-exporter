import os
import yaml
from typing import Any

from pydantic import BaseModel, Field, field_validator
from pydantic_settings import BaseSettings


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
class ServiceDiscoveryQuery(BaseModel):
    """Configuration for a single service discovery GraphQL query."""

    file_path: str
    target_field: str
    refresh_interval_seconds: int = Field(default=60, gt=0)
    label_mappings: dict[str, str] = Field(default_factory=dict)
    port_field: str | None = None
    name: str | None = None

    def __init__(self, **data: Any):
        super().__init__(**data)
        self.name: str | None = self.file_path.split("/")[-1].split(".")[0]


class ServiceDiscoveryConfig(BaseModel):
    """Configuration for Prometheus HTTP Service Discovery."""

    enabled: bool = Field(default=False)
    queries: list[ServiceDiscoveryQuery] = Field(default_factory=list)

    @field_validator("queries")
    @classmethod
    def _one_query_per_name(
        cls, queries: list[ServiceDiscoveryQuery]
    ) -> list[ServiceDiscoveryQuery]:
        # The name, taken from the query file name, sets the /sd/<name> path
        # and the cache entry, so a second query with the same name would
        # never be served.
        seen: set[str | None] = set()
        duplicates: list[str] = []
        for query in queries:
            if query.name in seen and str(query.name) not in duplicates:
                duplicates.append(str(query.name))
            seen.add(query.name)
        if duplicates:
            raise ValueError(
                "each query file name may appear only once in "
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
