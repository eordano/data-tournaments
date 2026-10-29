"""The observer's egress broker exposes one exact TLS destination over a UDS."""

import asyncio
import stat
from pathlib import Path

import pytest

from bin import campaign_observation_egress as egress


@pytest.mark.parametrize(
    "value",
    [
        "",
        "127.0.0.1:443",
        "localhost:443",
        "host:80",
        "bad/path.example:443",
        ".example.com:443",
        "example.com.:443",
        "-bad.example:443",
        "bad-.example:443",
        f"{'a' * 64}.example:443",
        f"{'a' * 250}.com:443",
    ],
)
def test_destination_is_one_bounded_exact_dns_name_on_tls_port(value):
    with pytest.raises(ValueError):
        egress.parse_destination(value)


def test_destination_normalizes_case_but_not_a_trailing_dot():
    assert egress.parse_destination("Langfuse.Example:443") == egress.Destination(
        "langfuse.example", 443
    )


def test_socket_refuses_relative_missing_parent_or_non_socket_paths(tmp_path):
    destination = egress.Destination("langfuse.example", 443)
    with pytest.raises(ValueError, match="must be absolute"):
        asyncio.run(egress.serve(destination, socket_path=Path("relative.sock")))
    with pytest.raises(ValueError, match="parent must already exist"):
        asyncio.run(egress.serve(destination, socket_path=tmp_path / "missing" / "x"))
    occupied = tmp_path / "egress.sock"
    occupied.write_text("do not replace")
    with pytest.raises(ValueError, match="non-socket"):
        asyncio.run(egress.serve(destination, socket_path=occupied))
    assert occupied.read_text() == "do not replace"


@pytest.mark.asyncio
async def test_tunnel_relays_only_to_configured_destination(tmp_path):
    seen = []

    async def upstream(reader, writer):
        seen.append(await reader.readexactly(4))
        writer.write(b"pong")
        await writer.drain()
        writer.close()

    tcp = await asyncio.start_server(upstream, "127.0.0.1", 0)
    port = tcp.sockets[0].getsockname()[1]
    socket_path = tmp_path / "observation-egress.sock"
    task = asyncio.create_task(
        egress.serve(egress.Destination("127.0.0.1", port), socket_path=socket_path)
    )
    for _ in range(100):
        if socket_path.exists():
            break
        await asyncio.sleep(0.01)
    assert stat.S_IMODE(socket_path.stat().st_mode) == 0o660
    assert stat.S_ISSOCK(socket_path.stat().st_mode)
    reader, writer = await asyncio.open_unix_connection(socket_path)
    writer.write(b"ping")
    await writer.drain()
    assert await reader.readexactly(4) == b"pong"
    writer.close()
    await writer.wait_closed()
    assert seen == [b"ping"]
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    tcp.close()
    await tcp.wait_closed()
    assert not socket_path.exists()
