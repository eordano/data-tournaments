#!/usr/bin/env python3
"""Exact-destination HTTP CONNECT proxy for campaign microVMs.

CONNECT is accepted only when the lower-cased ``host:port`` is in
``CAMPAIGN_EGRESS_ALLOW``; the supervisor's QEMU process is host-firewalled to this proxy
alone. No credentials injected, bodies never logged; LLM calls go through the separate
loopback relay that holds the fleet token.
"""

from __future__ import annotations

import asyncio
import os
from dataclasses import dataclass

MAX_HEADER_BYTES = 16 * 1024
DEFAULT_BIND = "127.0.0.1"
DEFAULT_PORT = 18443


@dataclass(frozen=True, order=True)
class Destination:
    host: str
    port: int


def parse_destination(value: str) -> Destination:
    """Parse one exact ``hostname:port`` destination; IP literals refuse."""
    value = value.strip()
    if not value or value.count(":") != 1:
        raise ValueError(f"destination must be hostname:port, got {value!r}")
    host, raw_port = value.rsplit(":", 1)
    host = host.rstrip(".").lower()
    if (
        not host
        or host == "localhost"
        or all(part.isdigit() for part in host.split("."))
        or any(c not in "abcdefghijklmnopqrstuvwxyz0123456789.-" for c in host)
        or ".." in host
        or host.startswith("-")
        or host.endswith("-")
    ):
        raise ValueError(f"destination host must be an exact DNS name, got {host!r}")
    try:
        port = int(raw_port)
    except ValueError as exc:
        raise ValueError(
            f"destination port must be an integer, got {raw_port!r}"
        ) from exc
    if not 1 <= port <= 65535:
        raise ValueError(f"destination port is out of range: {port}")
    return Destination(host, port)


def parse_allowlist(raw: str) -> frozenset[Destination]:
    destinations = frozenset(
        parse_destination(value) for value in raw.split(",") if value.strip()
    )
    if not destinations:
        raise ValueError("CAMPAIGN_EGRESS_ALLOW must name at least one hostname:port")
    return destinations


async def _relay(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    try:
        while chunk := await reader.read(64 * 1024):
            writer.write(chunk)
            await writer.drain()
    except (ConnectionError, asyncio.CancelledError):
        pass
    finally:
        writer.close()


async def handle_connect(
    reader: asyncio.StreamReader,
    writer: asyncio.StreamWriter,
    allowed: frozenset[Destination],
) -> None:
    peer = writer.get_extra_info("peername")
    try:
        header = await reader.readuntil(b"\r\n\r\n")
        if len(header) > MAX_HEADER_BYTES:
            raise ValueError("request header is too large")
        first = header.split(b"\r\n", 1)[0].decode("ascii", errors="strict")
        method, authority, version = first.split(" ", 2)
        if method != "CONNECT" or not version.startswith("HTTP/1."):
            raise ValueError("only HTTP CONNECT is supported")
        destination = parse_destination(authority)
        if destination not in allowed:
            writer.write(b"HTTP/1.1 403 Forbidden\r\nConnection: close\r\n\r\n")
            await writer.drain()
            print(
                f"campaign-egress: REFUSED {destination.host}:{destination.port} from {peer}"
            )
            return
        upstream_reader, upstream_writer = await asyncio.open_connection(
            destination.host, destination.port
        )
        writer.write(b"HTTP/1.1 200 Connection Established\r\n\r\n")
        await writer.drain()
        print(f"campaign-egress: allowed {destination.host}:{destination.port}")
        await asyncio.gather(
            _relay(reader, upstream_writer),
            _relay(upstream_reader, writer),
        )
    except (
        ValueError,
        UnicodeError,
        asyncio.IncompleteReadError,
        asyncio.LimitOverrunError,
    ) as exc:
        writer.write(b"HTTP/1.1 400 Bad Request\r\nConnection: close\r\n\r\n")
        await writer.drain()
        print(f"campaign-egress: malformed request from {peer}: {exc}")
    except (ConnectionError, OSError) as exc:
        writer.write(b"HTTP/1.1 502 Bad Gateway\r\nConnection: close\r\n\r\n")
        await writer.drain()
        print(f"campaign-egress: upstream failure from {peer}: {type(exc).__name__}")
    finally:
        if not writer.is_closing():
            writer.close()
        try:
            await writer.wait_closed()
        except ConnectionError:
            pass


async def serve(
    allowed: frozenset[Destination],
    *,
    bind: str = DEFAULT_BIND,
    port: int = DEFAULT_PORT,
) -> None:
    server = await asyncio.start_server(
        lambda reader, writer: handle_connect(reader, writer, allowed),
        bind,
        port,
        limit=MAX_HEADER_BYTES,
    )
    rendered = ", ".join(f"{d.host}:{d.port}" for d in sorted(allowed))
    print(f"campaign-egress: listening on {bind}:{port}; allow={rendered}")
    async with server:
        await server.serve_forever()


def main() -> None:
    allowed = parse_allowlist(os.environ.get("CAMPAIGN_EGRESS_ALLOW", ""))
    bind = os.environ.get("CAMPAIGN_EGRESS_BIND", DEFAULT_BIND)
    port = int(os.environ.get("CAMPAIGN_EGRESS_PORT", str(DEFAULT_PORT)))
    asyncio.run(serve(allowed, bind=bind, port=port))


if __name__ == "__main__":
    main()
