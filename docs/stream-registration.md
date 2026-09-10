# Native RustDesk TCP and WebSocket registration

RustDesk 1.4.9 sends RegisterPk on its persistent ID-server connection and, after
success, waits for server-initiated empty binary heartbeats. It echoes those
heartbeats without advancing encrypted TCP nonces. The upstream server snapshot
accepted the registration, then closed it after 30 seconds; unchanged registrations
did not refresh presence. Notifications were sent to UDP even for stream peers,
and OnlineRequest on the WebSocket listener was unsupported.

The patched dispatcher retains validated stream registrations, advertises a
10-second heartbeat, updates presence on echoes, routes inbound messages over the
registered stream, and expires that session on disconnect. Older sessions cannot
expire or refresh a newer registration. OnlineRequest uses the same ordered bitset
response on the NAT helper and WebSocket paths. Stream targets request relay;
observed proxy/TCP addresses are not used as UDP hole-punch destinations. Existing
UUID/public-key checks and signed peer-key responses remain in place.

Build this source with `docker build -f Dockerfile.source -t rustdesk-server:local .`.
The regular upstream Dockerfile copies prebuilt binaries and does not build local
changes. The source build uses the checked-in Cargo.lock, including the previously
missing direct reqwest dependency. Existing inherited compiler warnings remain.

## Regression check

Create a disposable hbbs instance with its own empty data directory. Never run the
registration test against production. In a Python virtual environment install
`websockets` and `pynacl`, then run:

```
python tests/stream_registration.py ws://127.0.0.1:21118 127.0.0.1:21116 PUBLIC_KEY
```

The test creates random `codex-test-*` peers only in that disposable database. It
checks registration beyond 30 seconds, status bits, inbound rendezvous delivery,
a separate response connection and signed peer key, reconnect ownership, offline
cleanup, and encrypted TCP across raw heartbeat frames. Destroy the disposable
data directory and test server afterward. A real client connection is additionally
required to verify relay transport and desktop permissions.

Public ports remain TCP 21115–21119 and UDP 21116. API HTTPS remains behind the
reverse proxy; there is no new public port requirement.

## Verified deployment (2026-09-10)

The wire regression passed against an isolated instance built from commit
`15e65e4`. The patched hbbs was then deployed while leaving the API and relay
running. An official Linux RustDesk 1.4.9 client connected inbound to a Mac running
1.4.9 through the public TLS WebSocket relay, received display information and
H.265 video, and stayed connected past the original 30-second failure window.
The live online query returned the online bit for that Mac after deployment.

Both databases passed integrity checks, all pre-deployment peer IDs remained,
and both server key files were byte-identical to backup. The temporary client's
single connection-audit record was deleted after stopping the client; it created
no peer or login records. Disposable protocol records were removed with the test
database/container. Reboot behavior and complete Server Pro API parity were not
established by this connection fix.
