"""Exercise concurrent relay arrivals on a disposable hbbr. Pass host:port, WS URL and test public key."""
import asyncio
import os
import sys
import uuid

import websockets

from stream_registration import SecureTCP, field


async def exchange(address, ws_url, key, ws):
    async def connect():
        if ws:
            return await websockets.connect(ws_url, compression=None)
        host, port = address.rsplit(':', 1)
        return SecureTCP(*await asyncio.open_connection(host, int(port)))

    a, b = await asyncio.gather(connect(), connect())
    try:
        request = field(18, field(2, str(uuid.uuid4())) + field(6, key))
        await asyncio.gather(a.send(request), b.send(request))
        # hbbr upgrades TCP to raw after the two RequestRelay frames.
        await asyncio.sleep(.15)
        for sender, receiver in [(a, b), (b, a)]:
            payload = os.urandom(131072)
            if ws:
                await sender.send(payload)
                assert await receiver.recv() == payload
            else:
                sender.writer.write(payload)
                await sender.writer.drain()
                assert await receiver.reader.readexactly(len(payload)) == payload
    finally:
        await asyncio.gather(a.close(), b.close())


async def main():
    address, ws_url, key = sys.argv[1:]
    for ws in (False, True):
        await asyncio.wait_for(asyncio.gather(*(
            exchange(address, ws_url, key, ws) for _ in range(8)
        )), timeout=15)
        print('PASS', 'WebSocket' if ws else 'TCP', 'concurrent relay pairing and bidirectional data')


if __name__ == '__main__':
    asyncio.run(main())
