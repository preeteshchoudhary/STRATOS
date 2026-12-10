"""Fixed-destination TCP relay executed inside the trusted ingress container."""
import asyncio
import sys

active = 0


async def copy(reader, writer):
    while data := await reader.read(32768):
        writer.write(data)
        await writer.drain()
    if writer.can_write_eof():
        writer.write_eof()


async def handle(reader, writer):
    global active
    if active >= 64:
        writer.close()
        return
    active += 1
    upstream = None
    try:
        async with asyncio.timeout(120):
            remote, upstream = await asyncio.wait_for(asyncio.open_connection(sys.argv[1], int(sys.argv[2])), 5)
            async with asyncio.TaskGroup() as group:
                group.create_task(copy(reader, upstream))
                group.create_task(copy(remote, writer))
    finally:
        if upstream:
            upstream.close()
        writer.close()
        active -= 1


async def main():
    server = await asyncio.start_server(handle, "0.0.0.0", 8080, backlog=64)
    async with server:
        await server.serve_forever()


if __name__ == "__main__":
    asyncio.run(main())
