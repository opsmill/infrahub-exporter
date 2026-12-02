import asyncio
import time
import logging
from pathlib import Path
from typing import Any

from pydantic import BaseModel
from infrahub_sdk import InfrahubClient

from .config import ServiceDiscoveryQuery, split_field_path

logger = logging.getLogger(name="infrahub-sidecar")


class TargetsUnavailable(Exception):
    """A discovery query has failed and has no last good target groups to serve."""

    def __init__(self, query_name: str) -> None:
        super().__init__(
            f"No target groups available for discovery query '{query_name}'"
        )
        self.query_name = query_name


class QueryFileError(Exception):
    """No query file of the discovery queries can be read at startup."""

    def __init__(self, errors: list[str]) -> None:
        super().__init__("Cannot read any discovery query file: " + "; ".join(errors))
        self.errors = errors


class _QueryFile:
    """The text of a query file, read again only when the file changes."""

    def __init__(self, query: ServiceDiscoveryQuery) -> None:
        self.query = query
        path = Path(query.file_path)
        self.path = path if path.is_absolute() else Path.cwd() / path
        self._version: tuple[int, int] | None = None
        self._text: str | None = None

    def text(self) -> str:
        """Return the query text, reading the file when it changed.

        When the file cannot be read but was read before, returns the text
        read before and logs a warning. Raises OSError, or UnicodeDecodeError
        for a file that is not UTF-8, when it was never read.
        """
        try:
            stat = self.path.stat()
            version = (stat.st_mtime_ns, stat.st_size)
            if version != self._version:
                text = self.path.read_text(encoding="utf-8")
                if self._version is not None:
                    logger.info(f"SD '{self.query.name}' reloaded {self.path}")
                self._version, self._text = version, text
        except (OSError, UnicodeDecodeError) as exc:
            if self._text is None:
                raise
            logger.warning(
                f"SD '{self.query.name}' cannot read {self.path}, using the "
                f"version read before: {exc}"
            )
        assert self._text is not None
        return self._text


class CachedTargets(BaseModel):
    """Last good target groups of a discovery query and when they were fetched."""

    timestamp: float
    """Monotonic time of the refresh, used for the refresh interval."""
    fetched_at: float
    """Unix time of the refresh, used for reporting."""
    targets: list[dict[str, Any]]


class ServiceDiscoveryManager:
    """Serves Prometheus target groups for discovery queries.

    `load` reads the query files at startup; a refresh reads a file again only
    when it changed. Each discovery query is refreshed at most once per
    refresh interval, and
    simultaneous requests share one refresh. When a refresh fails, the last
    good target groups are served with no age limit; when none exist,
    `get_targets` raises `TargetsUnavailable`. Failures are not cached, so the
    next request tries Infrahub again.
    """

    def __init__(self, client: InfrahubClient):
        self.client = client
        self._cache: dict[str, CachedTargets] = {}
        self._inflight: dict[str, asyncio.Task[list[dict[str, Any]]]] = {}
        self._files: dict[str, _QueryFile] = {}

    def load(self, queries: list[ServiceDiscoveryQuery]) -> None:
        """Read the query file of each discovery query.

        A query whose file cannot be read is logged as an error, and its
        endpoint answers HTTP 503 until a refresh can read the file. Raises
        `QueryFileError` when no file can be read, because no query could be
        served. After this, a refresh reads a file again only when it changed.
        """
        errors: list[str] = []
        for query in queries:
            try:
                self._query_file(query).text()
            except (OSError, UnicodeDecodeError) as exc:
                errors.append(
                    f"query file {query.file_path!r} of discovery query "
                    f"'{query.name}': {exc}"
                )
        if errors and len(errors) == len(queries):
            raise QueryFileError(errors)
        for error in errors:
            logger.error(
                f"Cannot read the {error}. Its endpoint answers HTTP 503 until "
                "the file can be read."
            )

    def _query_file(self, query: ServiceDiscoveryQuery) -> _QueryFile:
        query_file = self._files.get(query.name)
        if query_file is None or query_file.query is not query:
            query_file = self._files[query.name] = _QueryFile(query)
        return query_file

    def last_refresh_success(self, query_name: str) -> float | None:
        """Unix time of the last successful refresh of a discovery query, or None."""
        cached = self._cache.get(query_name)
        return cached.fetched_at if cached else None

    async def get_targets(self, query: ServiceDiscoveryQuery) -> list[dict[str, Any]]:
        """Return the target groups for a discovery query.

        Raises `TargetsUnavailable` when the refresh fails and no earlier
        refresh of this query succeeded.
        """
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
        name = query.name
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

        Raises on any failure: a query file that was never read, a GraphQL
        error, or a response that cannot be turned into target groups.
        """
        content = self._query_file(query).text()
        response = await self.client.execute_graphql(query=content)
        targets = target_groups(response, query)
        logger.info(f"SD '{query.name}' generated {len(targets)} targets")
        return targets


def target_groups(
    response: dict[str, Any], query: ServiceDiscoveryQuery
) -> list[dict[str, Any]]:
    """Convert the GraphQL response of a discovery query to target groups.

    Each node under the `edges` of a top-level block gives one target group,
    unless its target field has no value. Raises ValueError when the response
    has no block, or a block without an `edges` list: returning no target
    groups for it would make Prometheus remove every target of the job.
    """
    if not response:
        raise ValueError("the response has no top-level block")
    targets: list[dict[str, Any]] = []
    for kind_name, data_block in response.items():
        edges = data_block.get("edges") if isinstance(data_block, dict) else None
        if not isinstance(edges, list):
            raise ValueError(
                f"the top-level block {kind_name!r} of the response has no 'edges' list"
            )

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
    parts = split_field_path(path_expr)
    current: Any = node

    for part in parts:
        is_list = part.endswith("[]")
        field = part[:-2] if is_list else part

        # Standard nested access or GraphQL node unwrapping. A relationship
        # without a peer is `{"node": null}`: its fields are missing.
        if not isinstance(current, dict):
            return None
        if field in current:
            current = current[field]
        elif isinstance(current.get("node"), dict) and field in current["node"]:
            current = current["node"][field]
        else:
            return None

        if is_list:
            return _join_items(current)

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


def _join_items(items: Any) -> str | None:
    """Join the values read by a `[]` part with commas, or None when there are none.

    On relationship edges, reads the `name.value` of each peer; on a list, each
    item or its `value`. An entry without a value is left out.
    """
    values: list[str] = []
    if isinstance(items, dict) and isinstance(items.get("edges"), list):
        for entry in items["edges"]:
            peer = entry.get("node") if isinstance(entry, dict) else None
            name = peer.get("name") if isinstance(peer, dict) else None
            text = name.get("value") if isinstance(name, dict) else None
            if text is not None:
                values.append(str(text))
    elif isinstance(items, list):
        for item in items:
            if isinstance(item, (str, int, float, bool)):
                values.append(str(item))
            elif isinstance(item, dict) and item.get("value") is not None:
                values.append(str(item["value"]))
    return ",".join(values) if values else None
