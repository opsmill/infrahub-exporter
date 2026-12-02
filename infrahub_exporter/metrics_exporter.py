import asyncio
import logging
import time
from dataclasses import dataclass
from typing import Any, Generator, Iterable

from prometheus_client.core import GaugeMetricFamily
from prometheus_client.registry import Collector, CollectorRegistry
from opentelemetry.exporter.otlp.proto.grpc.metric_exporter import OTLPMetricExporter
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.metrics import CallbackOptions, Observation
from opentelemetry.sdk.metrics.export import PeriodicExportingMetricReader

from infrahub_sdk import InfrahubClient
from infrahub_sdk.exceptions import FieldNotFoundError, SchemaNotFoundError
from infrahub_sdk.node.relationship import RelationshipManager
from infrahub_sdk.node.related_node import RelatedNode, RelatedNodeBase

from .config import MetricsKind, SidecarSettings

logger = logging.getLogger(name="infrahub-sidecar")

LabelRow = dict[str, str]
"""The labels of one node, keyed by label name."""


@dataclass(frozen=True)
class InfoMetric:
    """Name, description and label names of the info metric for one kind.

    Both the Prometheus and the OTLP export read this definition, so the two
    exports cannot drift apart.
    """

    kind: str
    name: str
    description: str
    label_names: list[str]

    @classmethod
    def for_kind(cls, kp: MetricsKind) -> "InfoMetric":
        return cls(
            kind=kp.kind,
            name=f"infrahub_{kp.kind.lower()}_info",
            description=f"Info about Infrahub {kp.kind}",
            label_names=["id", "hfid", *kp.include],
        )

    def label_values(self, row: LabelRow) -> list[str]:
        return [row.get(label, "") for label in self.label_names]


def _related_label(peer: RelatedNodeBase) -> str:
    """Use the peer reference returned by GraphQL without fetching the peer."""
    if peer.hfid_str:
        return peer.hfid_str
    if peer.hfid and peer.typename:
        return "__".join([peer.typename, *(str(part) for part in peer.hfid)])
    return peer.id or ""


class _KindPoller:
    """Queries the nodes of one kind and turns them into label rows.

    A kind whose schema does not exist has no nodes, so it returns no rows.
    Any other failure raises.
    """

    def __init__(self, client: InfrahubClient, branch: str) -> None:
        self.client = client
        self.branch = branch

    async def poll(self, kp: MetricsKind) -> list[LabelRow]:
        logger.debug(f"Fetching items for kind '{kp.kind}'")
        items = await self._query_items(kp)
        logger.debug(f"Fetched {len(items)} items for kind '{kp.kind}'")
        return [self._label_row(kp, item) for item in items]

    async def _query_items(self, kp: MetricsKind) -> list[Any]:
        """Query the nodes of one kind with only the fields used as labels."""
        filter_args: dict[str, Any] = {}
        for f in kp.filters:
            filter_args.update(f)
        fields = list(dict.fromkeys(["hfid", *kp.include]))

        while True:
            try:
                if filter_args:
                    return await self.client.filters(
                        kind=kp.kind,
                        branch=self.branch,
                        only=fields,
                        populate_store=False,
                        **filter_args,
                    )
                return await self.client.all(
                    kind=kp.kind,
                    branch=self.branch,
                    only=fields,
                    populate_store=False,
                )
            except FieldNotFoundError as exc:
                # Keep the label empty for a field the kind does not have,
                # instead of dropping every metric of the kind.
                if exc.field not in fields:
                    raise
                logger.warning(
                    f"Field '{exc.field}' is not an attribute or relationship "
                    f"of kind '{kp.kind}'; its label will be empty"
                )
                fields = [field for field in fields if field != exc.field]

    @staticmethod
    def _label_row(kp: MetricsKind, item: Any) -> LabelRow:
        labels: LabelRow = {
            "id": str(item.id or ""),
            "hfid": item.get_human_friendly_id_as_string(include_kind=True) or "",
        }
        for field in kp.include:
            if field in ("id", "hfid"):
                # Already set from the node itself; do not overwrite.
                continue
            attr = getattr(item, field, None)
            value: Any
            if isinstance(attr, RelatedNode):
                value = _related_label(attr)
            elif isinstance(attr, RelationshipManager):
                value = ",".join(_related_label(peer) for peer in attr.peers)
            elif isinstance(attr, str):
                # Node properties such as display_label are plain strings.
                value = attr
            else:
                value = getattr(attr, "value", None)
            labels[field] = "" if value is None else str(value)
        return labels


class _PrometheusCollector(Collector):
    """Prometheus adapter: yields one info metric per polled kind."""

    def __init__(self, exporter: "MetricsExporter") -> None:
        self.exporter = exporter

    def collect(self) -> Generator[GaugeMetricFamily, None, None]:
        # The configuration lists each kind at most once (see MetricsConfig).
        for kp in self.exporter.settings.metrics.kind:
            rows = self.exporter.label_rows(kp.kind)
            if rows is None:
                continue
            metric = InfoMetric.for_kind(kp)
            family = GaugeMetricFamily(
                metric.name, metric.description, labels=metric.label_names
            )
            for row in rows:
                family.add_metric(metric.label_values(row), 1)
            yield family


class _OtlpCallback:
    """OTLP adapter: observes the info metric of one configured kind."""

    def __init__(self, exporter: "MetricsExporter", kp: MetricsKind) -> None:
        self.exporter = exporter
        self.metric = InfoMetric.for_kind(kp)

    def __call__(self, options: CallbackOptions | None) -> Iterable[Observation]:
        for row in self.exporter.label_rows(self.metric.kind) or []:
            yield Observation(
                value=1,
                attributes=dict(
                    zip(self.metric.label_names, self.metric.label_values(row))
                ),
            )


class MetricsExporter:
    """Polls the configured kinds from Infrahub and exports their info metrics.

    The last good label rows of each kind are kept: a failed poll leaves the
    previous rows in place, so the Prometheus and OTLP exports keep answering
    while Infrahub is unavailable.
    """

    def __init__(self, client: InfrahubClient, settings: SidecarSettings):
        self.client = client
        self.settings = settings
        self._poller = _KindPoller(client=client, branch=settings.infrahub.branch)
        self._rows: dict[str, list[LabelRow]] = {}
        self._last_success: dict[str, float] = {}
        self._poll_task: asyncio.Task | None = None
        self._otlp_provider: MeterProvider | None = None

    def label_rows(self, kind: str) -> list[LabelRow] | None:
        """Return the last good label rows of a kind, or None before its first poll."""
        return self._rows.get(kind)

    def last_poll_success(self, kind: str) -> float | None:
        """Unix time of the last successful poll of a kind, or None if none succeeded."""
        return self._last_success.get(kind)

    async def poll_once(self) -> None:
        """Poll every configured kind once.

        A failure for one kind is logged and keeps that kind's last good rows;
        it does not stop the poll of the other kinds.
        """
        await asyncio.gather(
            *(self._poll_kind(kp) for kp in self.settings.metrics.kind)
        )

    async def _poll_kind(self, kp: MetricsKind) -> None:
        try:
            rows = await self._poller.poll(kp)
        except SchemaNotFoundError:
            # A failed poll, like any other: the kind keeps its last good rows,
            # which a schema change in progress must not erase, and the status
            # gauge shows that the kind is not read.
            logger.error(f"Schema not found for kind '{kp.kind}'")
            return
        except Exception as exc:
            logger.error(f"Error fetching items for kind '{kp.kind}': {exc}")
            return
        self._rows[kp.kind] = rows
        self._last_success[kp.kind] = time.time()

    def register_prometheus(self, registry: CollectorRegistry) -> Collector:
        """Register the Prometheus adapter in a registry and return it."""
        collector = _PrometheusCollector(self)
        registry.register(collector)
        logger.info("Prometheus metrics collector registered")
        return collector

    async def start_otlp(self) -> None:
        """Setup OTLP meter provider and observable gauges for each kind."""
        otlp_cfg = self.settings.exporters.otlp
        exporter = OTLPMetricExporter(
            endpoint=otlp_cfg.endpoint,
            timeout=otlp_cfg.timeout_seconds,
        )
        reader = PeriodicExportingMetricReader(exporter)
        # Use this provider, not the process-wide one: the process-wide provider
        # can be set only once, so a second exporter would add its gauges to
        # the first exporter's provider and endpoint.
        provider = MeterProvider(metric_readers=[reader])
        self._otlp_provider = provider
        meter = provider.get_meter(__name__)

        for kp in self.settings.metrics.kind:
            callback = _OtlpCallback(self, kp)
            meter.create_observable_gauge(
                name=callback.metric.name,
                description=callback.metric.description,
                callbacks=[callback],
            )
        logger.info("OTLP observable gauges created")

    async def _poll_loop(self) -> None:
        """Background loop to fetch metrics periodically."""
        interval = self.settings.poll_interval_seconds
        while True:
            await self.poll_once()
            await asyncio.sleep(interval)

    async def start(self) -> None:
        """Start the OTLP export, when enabled, and the polling loop.

        The Prometheus adapter is registered by the caller, which owns the
        registry that the metrics endpoint reads.
        """
        if self.settings.exporters.otlp.enabled:
            await self.start_otlp()
        # Kick off background fetching
        self._poll_task = asyncio.create_task(self._poll_loop())
        logger.info("Started background polling for metrics")

    async def stop(self) -> None:
        """Cancel background tasks if running."""
        if self._poll_task:
            self._poll_task.cancel()
            try:
                await self._poll_task
            except asyncio.CancelledError:
                pass
        logger.info("Stopped background polling for metrics")
