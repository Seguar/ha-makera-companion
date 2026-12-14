"""Tier 2 client against a fake machine on localhost: it must send exactly the '?' frame."""
import asyncio

from custom_components.makera_companion import protocol as P
from custom_components.makera_companion.tier2 import query_status


def frame(t, data):   # test-only encoder
    body = (len(data) + 3).to_bytes(2, "big") + bytes([t]) + data
    return P.HEADER + body + P.crc16_ccitt(body).to_bytes(2, "big") + P.FOOTER


async def test_query_sends_only_status_frame(socket_enabled):
    got = bytearray()

    async def handle(reader, writer):
        got.extend(await reader.read(64))
        await asyncio.sleep(0.05)
        writer.write(frame(0x90, b"hello\n") + frame(0x81, b"<Run|F:400.0,400.0,100.0|T:2,-1.000,2|P:10,5,60>\n"))
        await writer.drain()
        got.extend(await reader.read(64))     # anything else the client sends before closing
        writer.close()

    server = await asyncio.start_server(handle, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    async with server:
        parsed, line, _wire = await query_status("127.0.0.1", port)
        await asyncio.sleep(0.1)
    assert bytes(got) == P.STATUS_QUERY
    assert parsed["state"] == "Run" and parsed["tool"] == 2 and parsed["progress"] == 5.0
