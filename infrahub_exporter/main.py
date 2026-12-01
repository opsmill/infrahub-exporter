import asyncio
import logging
import argparse
import signal
import sys
from types import FrameType
from typing import Generator

import uvicorn

from fastapi import FastAPI, Response
from fastapi.responses import JSONResponse, PlainTextResponse
from prometheus_client import (
    GC_COLLECTOR,
    PLATFORM_COLLECTOR,
    PROCESS_COLLECTOR,
    CollectorRegistry,
    generate_latest,
)
from prometheus_client.core import GaugeMetricFamily
from prometheus_client.registry import Collector

from infrahub_sdk import Config, InfrahubClient

from .config import ServiceDiscoveryQuery, SidecarSettings
from .service_discovery import (
    QueryFileError,
    ServiceDiscoveryManager,
    TargetsUnavailable,
)
from .metrics_exporter import MetricsExporter

# Setup root logger
logger = logging.getLogger("infrahub-sidecar")
handler = logging.StreamHandler(sys.stdout)
handler.setFormatter(
    logging.Formatter("%(asctime)s - %(name)s - %(levelname)s - %(message)s")
)
logger.addHandler(handler)


def _new_registry() -> CollectorRegistry:
    """A registry with the same process, platform and GC metrics as the global one."""
    registry = CollectorRegistry()
    for collector in (PROCESS_COLLECTOR, PLATFORM_COLLECTOR, GC_COLLECTOR):
        registry.register(collector)
    return registry


class _StatusCollector(Collector):
    """Prometheus adapter for the optional exporter status metrics.

    These show when the exporter last read Infrahub successfully, which the
    other metrics hide because they keep serving the last good data.
    """

    def __init__(self, app: "ExporterApp") -> None:
        self.app = app

    def collect(self) -> Generator[GaugeMetricFamily, None, None]:
        poll = GaugeMetricFamily(
            "infrahub_exporter_poll_last_success_timestamp_seconds",
            "Unix time of the last successful poll of a kind",
            labels=["kind"],
        )
        for kp in self.app.settings.metrics.kind:
            polled_at = self.app.metrics.last_poll_success(kp.kind)
            if polled_at is not None:
                poll.add_metric([kp.kind], polled_at)
        yield poll

        if self.app.sd_manager:
            sd = GaugeMetricFamily(
                "infrahub_exporter_sd_last_success_timestamp_seconds",
                "Unix time of the last successful refresh of a discovery query",
                labels=["query"],
            )
            for query in self.app.settings.service_discovery.queries:
                refreshed_at = self.app.sd_manager.last_refresh_success(query.name)
                if refreshed_at is not None:
                    sd.add_metric([query.name], refreshed_at)
            yield sd


class ExporterApp:
    """The exporter: metric polling plus the health, metrics and service discovery endpoints.

    Built from the settings and an Infrahub client. It owns the Prometheus
    registry that the metrics endpoint reads, so two instances do not share
    state. Raises `QueryFileError` when a discovery query file cannot be read.
    """

    def __init__(self, settings: SidecarSettings, client: InfrahubClient) -> None:
        self.settings = settings
        self.registry = _new_registry()
        self.metrics = MetricsExporter(client=client, settings=settings)
        if settings.exporters.prometheus.enabled:
            self.metrics.register_prometheus(self.registry)
        self.sd_manager: ServiceDiscoveryManager | None = None
        if settings.service_discovery.enabled:
            self.sd_manager = ServiceDiscoveryManager(client)
            self.sd_manager.load(settings.service_discovery.queries)
        prometheus = settings.exporters.prometheus
        if prometheus.enabled and prometheus.exporter_metrics:
            self.registry.register(_StatusCollector(self))
        self.http = FastAPI(title="Infrahub Sidecar")
        self._setup_routes()

    def _setup_routes(self) -> None:
        @self.http.get("/")
        async def health() -> PlainTextResponse:
            return PlainTextResponse("OK")

        metrics_path = self.settings.exporters.prometheus.metrics_path

        @self.http.get(metrics_path)
        async def metrics() -> Response:
            return Response(
                content=generate_latest(self.registry),
                media_type="text/plain; version=0.0.4",
            )

        logger.info(f"Registered metrics endpoint: {metrics_path}")

        if self.sd_manager:
            for query in self.settings.service_discovery.queries:
                self._add_sd_route(query)

    def _add_sd_route(self, query: ServiceDiscoveryQuery) -> None:
        path = f"/sd/{query.name}"

        # The endpoint takes no parameters: FastAPI reads a parameter typed with
        # a Pydantic model from the request body, which would let a client
        # replace the configured query.
        @self.http.get(path)
        async def sd_endpoint() -> Response:
            return await self._handle_sd(query)

        logger.info(f"Registered SD endpoint: {path}")

    async def _handle_sd(self, query: ServiceDiscoveryQuery) -> Response:
        if not self.sd_manager:
            return JSONResponse(content=[], status_code=404)

        try:
            targets = await self.sd_manager.get_targets(query)
        except TargetsUnavailable:
            # Prometheus keeps its current targets when a refresh returns an error.
            return Response(status_code=503)

        resp = JSONResponse(content=targets)
        resp.headers["X-Prometheus-Refresh-Interval-Seconds"] = str(
            query.refresh_interval_seconds
        )
        return resp

    async def run(self, stop: asyncio.Event) -> None:
        """Run until `stop` is set or the HTTP listener exits, then shut down.

        When `stop` is set, metric polling stops and then the HTTP listener.
        On SIGINT or SIGTERM, uvicorn stops the HTTP listener first, and metric
        polling stops after it. Both are awaited before this returns.
        """
        await self.metrics.start()
        config = uvicorn.Config(
            app=self.http,
            host=self.settings.listen_address,
            port=self.settings.listen_port,
            log_level=logging.getLevelName(logger.getEffectiveLevel()).lower(),
        )
        server = uvicorn.Server(config)
        serve_task = asyncio.create_task(server.serve())
        stop_task = asyncio.create_task(stop.wait())
        logger.info(
            f"Server listening on {self.settings.listen_address}:{self.settings.listen_port}"
        )
        try:
            await asyncio.wait(
                {serve_task, stop_task}, return_when=asyncio.FIRST_COMPLETED
            )
        finally:
            stop_task.cancel()
            await self.metrics.stop()
            logger.info("Stopping server...")
            server.should_exit = True
            await serve_task
            logger.info("Server stopped")


async def main() -> None:
    parser = argparse.ArgumentParser(description="Infrahub Sidecar Service")
    parser.add_argument(
        "-c", "--config", default="config.yml", help="Path to YAML config file"
    )
    parser.add_argument(
        "--log-level",
        choices=["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"],
        help="Override logging level",
    )
    args = parser.parse_args()

    try:
        cfg = SidecarSettings.load(args.config)
    except Exception as e:
        logger.error(f"Failed to load config: {e}")
        sys.exit(1)

    if args.log_level:
        logger.setLevel(args.log_level)
    else:
        logger.setLevel(cfg.log_level)
    logger.info(f"Config loaded from {args.config}")

    client = InfrahubClient(
        address=cfg.infrahub.address,
        config=Config(
            api_token=cfg.infrahub.token,
            default_branch=cfg.infrahub.branch,
            tls_insecure=False,
            timeout=10,
        ),
    )

    stop = asyncio.Event()
    loop = asyncio.get_running_loop()

    def request_stop(signum: int, frame: FrameType | None) -> None:
        # The handler stays installed after the event loop closes, while the
        # process exits; a signal then has nothing left to stop.
        if loop.is_closed():
            return
        logger.info(f"{signal.Signals(signum).name} received, shutting down")
        loop.call_soon_threadsafe(stop.set)

    # uvicorn replaces these handlers while it serves, then restores them and
    # raises the signal again after it stops, so `request_stop` still runs.
    for signum in (signal.SIGINT, signal.SIGTERM):
        signal.signal(signum, request_stop)

    try:
        app = ExporterApp(settings=cfg, client=client)
    except QueryFileError as e:
        logger.error(str(e))
        sys.exit(1)
    await app.run(stop)


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        # Ctrl+C before `main` installs its signal handlers.
        pass
