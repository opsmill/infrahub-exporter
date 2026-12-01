import asyncio
import time
import logging
from pathlib import Path
from typing import Any

from pydantic import BaseModel
from infrahub_sdk import InfrahubClient

from .config import ServiceDiscoveryQuery

logger = logging.getLogger(name="infrahub-sidecar")


class TargetsUnavailable(Exception):
    """A discovery query has failed and has no last good target groups to serve."""

    def __init__(self, query_name: str) -> None:
        super().__init__(
            f"No target groups available for discovery query '{query_name}'"
        )
        self.query_name = query_name


class CachedTargets(BaseModel):
    """Last good target groups of a discovery query and when they were fetched."""

    timestamp: float
    """Monotonic time of the refresh, used for the refresh interval."""
    fetched_at: float
    """Unix time of the refresh, used for reporting."""
    targets: list[dict[str, Any]]


class ServiceDiscoveryManager:
    """Serves Prometheus target groups for discovery queries.

    Each discovery query is refreshed at most once per refresh interval, and
    simultaneous requests share one refresh. When a refresh fails, the last
    good target groups are served with no age limit; when none exist,
    `get_targets` raises `TargetsUnavailable`. Failures are not cached, so the
    next request tries Infrahub again.
    """

    def __init__(self, client: InfrahubClient):
        self.client = client
        self._cache: dict[str, CachedTargets] = {}
        self._inflight: dict[str, asyncio.Task[list[dict[str, Any]]]] = {}

    def last_refresh_success(self, query_name: str) -> float | None:
        """Unix time of the last successful refresh of a discovery query, or None."""
        cached = self._cache.get(query_name)
        return cached.fetched_at if cached else None

    async def get_targets(self, query: ServiceDiscoveryQuery) -> list[dict[str, Any]]:
        """Return the target groups for a discovery query.

        Raises `TargetsUnavailable` when the refresh fails and no earlier
        refresh of this query succeeded.
        """
        if not query.name:
            return []
        name = query.name

        cached = self._cache.get(name)
        if (
            cached
            and time.monotonic() - cached.timestamp < query.refresh_interval_seconds
        ):
            logger.debug(f"Returning cached SD for '{name}'")
            return cached.targets

        task = self._inflight.get(name)
        if task is None:
            task = asyncio.ensure_future(self._refresh(query))
            self._inflight[name] = task
            task.add_done_callback(lambda done: self._forget_inflight(name, done))
        # Shield the shared refresh so a cancelled caller does not cancel it
        # for the other callers waiting on it.
        return await asyncio.shield(task)

    def _forget_inflight(
        self, name: str, done: "asyncio.Task[list[dict[str, Any]]]"
    ) -> None:
        if self._inflight.get(name) is done:
            del self._inflight[name]
        if not done.cancelled():
            # Mark the exception as retrieved when every caller was cancelled.
            done.exception()

    async def _refresh(self, query: ServiceDiscoveryQuery) -> list[dict[str, Any]]:
        """Fetch fresh target groups, or fall back to the last good ones."""
        name = query.name or ""
        try:
            targets = await self._fetch_and_transform(query)
        except Exception as exc:
            last_good = self._cache.get(name)
            if last_good is None:
                logger.error(
                    f"SD '{name}' refresh failed and no earlier refresh succeeded: {exc}"
                )
                raise TargetsUnavailable(name) from exc
            age = time.monotonic() - last_good.timestamp
            logger.warning(
                f"SD '{name}' refresh failed, serving last good target groups "
                f"from {age:.0f}s ago: {exc}"
            )
            return last_good.targets

        self._cache[name] = CachedTargets(
            timestamp=time.monotonic(), fetched_at=time.time(), targets=targets
        )
        return targets

    async def _fetch_and_transform(
        self, query: ServiceDiscoveryQuery
    ) -> list[dict[str, Any]]:
        """Run the discovery query and convert its response to target groups.

        Raises on any failure: unreadable query file, GraphQL error, or a
        response that cannot be turned into target groups.
        """
        path = Path(query.file_path)
        if not path.is_absolute():
            path = Path.cwd() / query.file_path

        content = path.read_text(encoding="utf-8")
        response = await self.client.execute_graphql(query=content)
        targets = target_groups(response, query)
        logger.info(f"SD '{query.name}' generated {len(targets)} targets")
        return targets


def target_groups(
    response: dict[str, Any], query: ServiceDiscoveryQuery
) -> list[dict[str, Any]]:
    """Convert the GraphQL response of a discovery query to target groups.

    Each node under the `edges` of a top-level block gives one target group,
    unless its target field has no value. Blocks without `edges` are skipped.
    Raises when the response does not have the expected shape.
    """
    targets: list[dict[str, Any]] = []
    for kind_name, data_block in response.items():
        edges = data_block.get("edges") if isinstance(data_block, dict) else None
        if not isinstance(edges, list):
            continue

        for edge in edges:
            node = edge.get("node", {})
            addr = _extract_field(node, query.target_field)
            if not addr:
                continue
            if query.port_field:
                port = _extract_field(node, query.port_field)
                if port:
                    addr = f"{addr}:{port}"

            labels: dict[str, Any] = {}
            for key, field_path in query.label_mappings.items():
                val = _extract_field(node, field_path)
                if val is not None:
                    labels[key] = val

            labels["__meta_infrahub_id"] = node.get("id")
            labels["__meta_infrahub_kind"] = kind_name
            targets.append({"targets": [addr], "labels": labels})
    return targets


def _extract_field(node: dict[str, Any], path_expr: str) -> str | None:
    """Read the value at a field path of a node, as text, or None when missing.

    Parts are separated by dots. A part present in a `node` wrapper is read
    from it, so `site.name.value` and `site.node.name.value` are equal. A dict
    at the end of the path gives its `value`. A part ending in `[]` ends the
    path: on relationship edges it joins the peers' `name.value`, on a list it
    joins the items or their `value`, with commas.
    """
    parts = path_expr.split(".")
    current: Any = node

    for part in parts:
        # Handle arrays with [] notation
        if part.endswith("[]"):
            arr_field = part[:-2]
            arr = current.get(arr_field)
            values: list[str] = []
            if isinstance(arr, dict) and "edges" in arr:
                for entry in arr["edges"]:
                    txt = entry.get("node", {}).get("name", {}).get("value")
                    if txt is not None:
                        values.append(str(txt))
            elif isinstance(arr, list):
                for item in arr:
                    if isinstance(item, (str, int, float, bool)):
                        values.append(str(item))
                    elif isinstance(item, dict) and item.get("value") is not None:
                        values.append(str(item["value"]))
            return ",".join(values) if values else None

        # Standard nested access or GraphQL node unwrapping
        if isinstance(current, dict) and part in current:
            current = current[part]
        elif (
            isinstance(current, dict) and "node" in current and part in current["node"]
        ):
            current = current["node"][part]
        else:
            return None

        if current is None:
            return None

    # Final extraction
    if isinstance(current, dict):
        # An attribute without a value is missing, not the string "None".
        value = current.get("value")
        return str(value) if value is not None else None
    if isinstance(current, (str, int, float, bool)):
        return str(current)
    return None
