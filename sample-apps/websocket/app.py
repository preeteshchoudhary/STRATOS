import asyncio
import os
import signal
from websockets.asyncio.server import serve


async def echo(connection):
    async for message in connection:
        await connection.send(message)


async def main():
    stopped = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, stopped.set)
    async with serve(echo, os.getenv("LISTEN", "127.0.0.1"), 8082,
                     max_size=65536, max_queue=8, close_timeout=3):
        await stopped.wait()


if __name__ == "__main__":
    asyncio.run(main())
