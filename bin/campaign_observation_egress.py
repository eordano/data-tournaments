#!/usr/bin/env python3
"""Filesystem-authorized opaque TLS tunnel to one Langfuse origin.

The exporter reaches this Unix socket with end-to-end TLS. The broker has network
but no Langfuse credential; the exporter has the credential but no IP network.
"""

from __future__ import annotations

import argparse
import asyncio
import os
import re
import stat
from dataclasses import dataclass
from pathlib import Path

MAX_STREAM_CHUNK = 64 * 1024
DEFAULT_SOCKET_MODE = 0o660
MAX_HOST_CHARS = 253
_LABEL_RE = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")


@dataclass(frozen=True)
class Destination:
    host: str
    port: int


def parse_destination(value: str) -> Destination:
    value = value.strip()
    if not value or value.count(":") != 1:
        raise ValueError("observation egress destination must be hostname:port")
    host, raw_port = value.rsplit(":", 1)
    host = host.lower()
    labels = host.split(".")
    if (
        len(host) > MAX_HOST_CHARS
        or len(labels) < 2
        or all(label.isdigit() for label in labels)
        or any(not _LABEL_RE.fullmatch(label) for label in labels)
    ):
        raise ValueError("observation egress destination must be an exact DNS name")
    try:
        port = int(raw_port)
    except ValueError as exc:
        raise ValueError("observation egress destination port must be an integer") from exc
    if port != 443:
        raise ValueError("observation egress destination must use TLS port 443")
    return Destination(host=host, port=port)


async def _relay(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    try:
        while chunk := await reader.read(MAX_STREAM_CHUNK):
            writer.write(chunk)
            await writer.drain()
    except (ConnectionError, asyncio.CancelledError):
        pass
    finally:
        writer.close()


async def handle_tunnel(
    reader: asyncio.StreamReader,
    writer: asyncio.StreamWriter,
    destination: Destination,
) -> None:
    try:
        upstream_reader, upstream_writer = await asyncio.open_connection(
            destination.host, destination.port
        )
        await asyncio.gather(
            _relay(reader, upstream_writer),
            _relay(upstream_reader, writer),
        )
    except (ConnectionError, OSError) as exc:
        print(f"campaign-observation-egress: upstream failure: {type(exc).__name__}")
    finally:
        if not writer.is_closing():
            writer.close()
        try:
            await writer.wait_closed()
        except ConnectionError:
            pass


async def serve(
    destination: Destination,
    *,
    socket_path: Path,
    socket_mode: int = DEFAULT_SOCKET_MODE,
) -> None:
    if not socket_path.is_absolute():
        raise ValueError("observation egress socket path must be absolute")
    if not socket_path.parent.is_dir():
        raise ValueError("observation egress socket parent must already exist")
    if socket_path.exists() or socket_path.is_symlink():
        mode = socket_path.lstat().st_mode
        if not stat.S_ISSOCK(mode):
            raise ValueError("refusing to replace a non-socket observation egress path")
        socket_path.unlink()
    server = await asyncio.start_unix_server(
        lambda reader, writer: handle_tunnel(reader, writer, destination),
        path=socket_path,
    )
    os.chmod(socket_path, socket_mode)
    print(
        "campaign-observation-egress: listening on "
        f"{socket_path}; destination={destination.host}:{destination.port}",
        flush=True,
    )
    try:
        async with server:
            await server.serve_forever()
    finally:
        socket_path.unlink(missing_ok=True)


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--destination",
        default=os.environ.get("CAMPAIGN_OBSERVATION_EGRESS_DESTINATION", ""),
    )
    parser.add_argument(
        "--socket",
        type=Path,
        default=Path(
            os.environ.get(
                "CAMPAIGN_OBSERVATION_EGRESS_SOCKET",
                "/run/data-tournaments-observation-egress/egress.sock",
            )
        ),
    )
    args = parser.parse_args(argv)
    args.destination = parse_destination(args.destination)
    return args


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    asyncio.run(serve(args.destination, socket_path=args.socket))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
