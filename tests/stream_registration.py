"""Wire regression against a disposable hbbs database ONLY.
Requires websockets and PyNaCl. Pass WS URL, TCP host:port, and server public key.
Registers random codex-test IDs; destroy the disposable server/data after running.
"""
import asyncio
import base64
import hashlib
import os
import sys
import uuid

import websockets
from nacl.public import Box, PrivateKey, PublicKey
from nacl.secret import SecretBox
from nacl.signing import SigningKey, VerifyKey


def varint(n):
    out = bytearray()
    while n > 127:
        out.append((n & 127) | 128)
        n >>= 7
    return bytes(out) + bytes([n])


def field(number, data):
    if isinstance(data, str):
        data = data.encode()
    return varint(number * 8 + 2) + varint(len(data)) + data


def fields(data):
    pos = 0
    def read():
        nonlocal pos
        n = shift = 0
        while True:
            b = data[pos]
            pos += 1
            n |= (b & 127) << shift
            if b < 128:
                return n
            shift += 7
    result = {}
    while pos < len(data):
        tag = read()
        wire = tag & 7
        if wire == 0:
            value = read()
        elif wire == 2:
            size = read()
            value = data[pos:pos + size]
            pos += size
        else:
            raise AssertionError(f'unexpected protobuf wire type {wire}')
        result.setdefault(tag >> 3, []).append(value)
    return result


async def recv_message(conn, expected):
    while True:
        payload = await asyncio.wait_for(conn.recv(), 15)
        if payload == b'':
            await conn.send(b'')
            continue
        message = fields(payload)
        assert expected in message, (expected, message)
        return fields(message[expected][0])


class SecureTCP:
    def __init__(self, reader, writer):
        self.reader, self.writer = reader, writer
        self.box = self.receive_box = None
        self.send_seq = self.recv_seq = 0

    async def send(self, data):
        if data and self.box:
            self.send_seq += 1
            data = self.box.encrypt(data, self.send_seq.to_bytes(24, 'little')).ciphertext
        count = max(1, ((len(data) << 2).bit_length() + 7) // 8)
        self.writer.write(((len(data) << 2) | (count - 1)).to_bytes(count, 'little') + data)
        await self.writer.drain()

    async def recv(self):
        head = await self.reader.readexactly(1)
        head += await self.reader.readexactly(head[0] & 3)
        data = await self.reader.readexactly(int.from_bytes(head, 'little') >> 2)
        if data and self.box:
            self.recv_seq += 1
            data = self.receive_box.decrypt(data, self.recv_seq.to_bytes(24, 'little'))
        return data

    async def close(self):
        self.writer.close()
        await self.writer.wait_closed()

    @classmethod
    async def connect(cls, address, key, version=0):
        host, port = address.rsplit(':', 1)
        conn = cls(*await asyncio.open_connection(host, int(port)))
        hello = await recv_message(conn, 25)
        server_box_key = VerifyKey(base64.b64decode(key)).verify(hello[1][0])
        private = PrivateKey.generate()
        secret = os.urandom(32)
        encrypted = Box(private, PublicKey(server_box_key)).encrypt(secret, bytes(24)).ciphertext
        reply = field(1, bytes(private.public_key)) + field(1, encrypted)
        if version:
            params = VerifyKey(base64.b64decode(key)).verify(hello[3][0])
            assert params.startswith(b'rdkx-params')
            signed = fields(params[len(b'rdkx-params'):])
            assert signed[1] == [server_box_key] and signed[2] == hello[2] == [1]
            reply += varint(2 << 3) + varint(version)
        await conn.send(field(25, reply))
        def stream_key(direction):
            if not version:
                return SecretBox(secret)
            data = (b'rdkx-spl' + bytes([direction]) + hello[2][0].to_bytes(4, 'little')
                    + version.to_bytes(4, 'little') + bytes(private.public_key) + server_box_key)
            return SecretBox(hashlib.blake2b(data, key=secret, digest_size=32).digest())
        conn.box, conn.receive_box = stream_key(1), stream_key(2)
        return conn


async def register(conn, peer_id, identity):
    await conn.send(field(15, field(1, peer_id) + field(2, identity[0]) + field(3, identity[1])))
    response = await recv_message(conn, 16)
    assert response.get(1, [0])[0] == 0, response
    assert response.get(2) == [10], response


async def online(ws_url, peer_id, expected):
    async with websockets.connect(ws_url) as conn:
        # Include a nonexistent peer to verify ordering and bit packing.
        await conn.send(field(23, field(1, 'codex-probe') + field(2, peer_id) + field(2, 'codex-no-such-id')))
        response = await recv_message(conn, 24)
        assert response.get(1) == [b'\x80' if expected else b'\0'], response


async def routed_request(ws_url, target, peer_id, server_key):
    async with websockets.connect(ws_url) as caller:
        await caller.send(field(8, field(1, peer_id) + field(3, server_key)))
        punch = await recv_message(target, 9)
        assert punch.get(3) == [2], 'registered stream targets must request relay'
        # Response uses the address supplied by hbbs; no synthetic UDP endpoint.
        async with websockets.connect(ws_url) as reply:
            await reply.send(field(19, field(1, punch[1][0]) + field(2, str(uuid.uuid4()))
                                   + field(3, punch[2][0]) + field(4, peer_id) + field(7, '1.4.9')))
            response = await recv_message(caller, 19)
            peer_info = fields(VerifyKey(base64.b64decode(server_key)).verify(response[5][0]))
            assert peer_info[1] == [peer_id.encode()]
            assert len(peer_info[2][0]) == 32


async def native_route(address, target, peer_id, key, forced):
    caller = await SecureTCP.connect(address, key, version=1)
    try:
        request = field(1, peer_id) + field(3, key) + field(6, '1.5.5')
        if forced:
            request += varint(8 << 3) + varint(1)
        await caller.send(field(8, request))
        if forced:
            assert (await recv_message(target, 9))[3] == [2]
            return
        fetch = await recv_message(target, 12)
        reply = await SecureTCP.connect(address, key, version=1)
        try:
            local = os.urandom(8)
            await reply.send(field(13, field(1, fetch[1][0]) + field(2, local)
                                   + field(4, peer_id) + field(5, '1.5.5')))
            response = await recv_message(caller, 11)
            assert response[6] == [1] and response[1] == [local]
            signed = VerifyKey(base64.b64decode(key)).verify(response[2][0])
            assert fields(signed)[1] == [peer_id.encode()]
        finally:
            await reply.close()
    finally:
        await caller.close()


async def main():
    ws_url, tcp_addr, key = sys.argv[1:]
    peer_id = 'codex-test-' + uuid.uuid4().hex
    identity = (uuid.uuid4().bytes, bytes(SigningKey.generate().verify_key))
    async with websockets.connect(ws_url) as target:
        await register(target, peer_id, identity)
        await online(ws_url, peer_id, True)
        await routed_request(ws_url, target, peer_id, key)
        # Exceeds old 30-second lifetime and verifies SERVER-initiated binary heartbeat.
        for _ in range(4):
            assert await asyncio.wait_for(target.recv(), 15) == b''
            await target.send(b'')
        await online(ws_url, peer_id, True)
        await routed_request(ws_url, target, peer_id, key)
        print('PASS WS: registration survives >30s; status and inbound routing', flush=True)
        # Newer connection takes ownership. Closing old connection must not expire it.
        async with websockets.connect(ws_url) as replacement:
            await register(replacement, peer_id, identity)
            await target.close()
            await online(ws_url, peer_id, True)
            await routed_request(ws_url, replacement, peer_id, key)
        await asyncio.sleep(.2)
        await online(ws_url, peer_id, False)
        print('PASS reconnect: ownership, cleanup, offline transition', flush=True)
    tcp = await SecureTCP.connect(tcp_addr, key)
    try:
        await register(tcp, peer_id, identity)
        for _ in range(2):
            assert await asyncio.wait_for(tcp.recv(), 15) == b''
            await tcp.send(b'')
        await online(ws_url, peer_id, True)
        await routed_request(ws_url, tcp, peer_id, key)
        print('PASS encrypted TCP: signed key exchange, heartbeat nonce continuity, inbound routing', flush=True)
    finally:
        await tcp.close()
    await asyncio.sleep(.2)
    await online(ws_url, peer_id, False)
    tcp = await SecureTCP.connect(tcp_addr, key, version=1)
    try:
        await register(tcp, peer_id, identity)
        await native_route(tcp_addr, tcp, peer_id, key, False)
        await native_route(tcp_addr, tcp, peer_id, key, True)
        print('PASS encrypted v1: native LAN route, signed host key and explicit relay', flush=True)
    finally:
        await tcp.close()
    await asyncio.sleep(.2)
    await online(ws_url, peer_id, False)
    print('PASS final disconnect marks host offline. Remove disposable test database.', flush=True)


if __name__ == '__main__':
    asyncio.run(main())
