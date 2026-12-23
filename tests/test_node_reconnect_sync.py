"""A node that restarted must get its users back at once, not ten minutes later.

marznode keeps users in memory. Node 14 rebooted twice on 21-22.12.2026 and both
times came back empty: the panel had quietly opened a new connection, still
believed the node was synced, and only the drift check noticed, ten minutes on.
Everything here runs against a real gRPC server on localhost.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import ssl
from types import SimpleNamespace

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID
from grpclib.const import Status
from grpclib.exceptions import GRPCError
from grpclib.server import Server

from app.marznode import grpclib as g
from app.marznode.marznode_grpc import MarzServiceBase
from app.marznode.marznode_pb2 import BackendsResponse, Empty, UsersDigest
from app.models.node import NodeStatus


@pytest.fixture(scope="module")
def tls(tmp_path_factory):
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "node")])
    now = dt.datetime(2026, 1, 1)
    cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name)
            .public_key(key.public_key()).serial_number(1)
            .not_valid_before(now).not_valid_after(now + dt.timedelta(days=36500))
            .sign(key, hashes.SHA256()))
    key_pem = key.private_bytes(serialization.Encoding.PEM,
                                serialization.PrivateFormat.PKCS8,
                                serialization.NoEncryption())
    cert_pem = cert.public_bytes(serialization.Encoding.PEM)
    folder = tmp_path_factory.mktemp("tls")
    (folder / "key.pem").write_bytes(key_pem)
    (folder / "cert.pem").write_bytes(cert_pem)
    ctx = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH)
    ctx.load_cert_chain(folder / "cert.pem", folder / "key.pem")
    ctx.set_alpn_protocols(["h2"])
    return ctx, key_pem.decode(), cert_pem.decode()


class Marznode(MarzServiceBase):
    """Users in memory, like the real one: a new instance is a restarted node."""

    def __init__(self):
        self.users: set[int] = set()
        self.repopulated = 0
        self.deaf = False
        self.on_repopulate = None

    async def FetchBackends(self, stream):
        await stream.recv_message()
        await stream.send_message(BackendsResponse())

    async def RepopulateUsers(self, stream):
        request = await stream.recv_message()
        if self.on_repopulate:
            await self.on_repopulate()
        self.users = {u.user.id for u in request.users_data}
        self.repopulated += 1
        await stream.send_message(Empty())

    async def SyncUsers(self, stream):
        async for update in stream:
            self.users.add(update.user.id)
        await stream.send_message(Empty())

    async def GetUsersDigest(self, stream):
        await stream.recv_message()
        if self.deaf:
            await asyncio.sleep(3600)
        await stream.send_message(UsersDigest(count=len(self.users)))

    async def _unused(self, stream):
        raise GRPCError(Status.UNIMPLEMENTED)


for _name in MarzServiceBase.__abstractmethods__ - set(vars(Marznode)):
    setattr(Marznode, _name, Marznode._unused)
Marznode.__abstractmethods__ = frozenset()


class Host(Server):
    """A server that can drop its connections the way a reboot does."""

    def _protocol_factory(self):
        protocol = super()._protocol_factory()
        self.__dict__.setdefault("protocols", []).append(protocol)
        return protocol

    def die(self):
        self.close()
        for protocol in self.__dict__.get("protocols", []):
            transport = getattr(protocol.connection, "_transport", None)
            if transport is not None:
                transport.abort()


class Bench:
    def __init__(self, ctx, key, cert):
        self.ctx, self.key, self.cert = ctx, key, cert
        self.panel_users = {1, 2, 3}
        self.statuses: list[str] = []
        self.port = None
        self.server = None
        self.node = None

    async def boot(self) -> Marznode:
        service = Marznode()
        self.server = Host([service])
        await self.server.start("127.0.0.1", self.port or 0, ssl=self.ctx)
        self.port = self.server._server.sockets[0].getsockname()[1]
        return service

    async def halt(self):
        self.server.die()
        await asyncio.sleep(0)

    def connect(self):
        node = g.MarzNodeGRPCLIB(14, "127.0.0.1", self.port, self.key, self.cert)
        node.store_backends = lambda backends: None
        node.list_users = lambda: [
            {"id": i, "username": f"u{i}", "key": "k", "inbounds": []}
            for i in sorted(self.panel_users)]
        node.set_status = lambda status, message=None: self.statuses.append(status)
        self.node = node
        return node


async def until(condition, seconds=5.0):
    for _ in range(int(seconds / 0.02)):
        if condition():
            return True
        await asyncio.sleep(0.02)
    return False


@pytest.fixture
def bench(tls, monkeypatch, tmp_path):
    def on_disk(content):  # Windows cannot open a NamedTemporaryFile twice
        path = tmp_path / f"{hash(content)}.pem"
        path.write_text(content)
        return SimpleNamespace(name=str(path))

    monkeypatch.setattr(g, "string_to_temp_file", on_disk)
    monkeypatch.setattr(g, "RECONNECT_BASE_SEC", 0.1)
    monkeypatch.setattr(g, "PING_EVERY_SEC", 0.1, raising=False)
    monkeypatch.setattr(g, "PING_TIMEOUT_SEC", 0.2, raising=False)

    def run(scenario):
        async def main():
            b = Bench(*tls)
            try:
                await scenario(b)
            finally:
                if b.node:
                    await b.node.stop()
                if b.server:
                    b.server.die()
        asyncio.run(main())
    return run


def test_a_quick_restart_is_noticed_and_the_users_are_sent_again(bench):
    async def scenario(b):
        await b.boot()
        node = b.connect()
        assert await until(lambda: node.synced)
        await b.halt()
        after = await b.boot()          # back before any reconnect could fail
        assert await until(lambda: after.users == {1, 2, 3}), "the node stayed empty"
        assert await until(lambda: node.synced)
    bench(scenario)


def test_a_node_that_stays_up_is_not_resynced(bench):
    async def scenario(b):
        service = await b.boot()
        node = b.connect()
        assert await until(lambda: node.synced)
        await asyncio.sleep(1.0)        # ten turns of the loop, as many pings
        assert service.repopulated == 1
        assert NodeStatus.unhealthy not in b.statuses
    bench(scenario)


def test_a_connection_nobody_answers_on_is_not_healthy(bench):
    """Thirteen minutes of a powered-off node 14 were "healthy" all through."""
    async def scenario(b):
        service = await b.boot()
        node = b.connect()
        assert await until(lambda: node.synced)
        service.deaf = True
        assert await until(lambda: service.repopulated > 1), "still trusted a dead connection"
        assert NodeStatus.unhealthy in b.statuses
    bench(scenario)


def test_an_update_that_lands_during_the_sync_is_not_lost(bench):
    async def scenario(b):
        service = await b.boot()

        async def meanwhile():
            service.on_repopulate = None
            b.panel_users.add(4)        # bought while the full list was in flight
            await b.node.update_user(SimpleNamespace(id=4, username="u4", key="k"))

        service.on_repopulate = meanwhile
        node = b.connect()
        assert await until(lambda: node.synced)
        assert service.users == {1, 2, 3, 4}
        assert service.repopulated == 2
    bench(scenario)


def test_updates_reach_a_node_that_has_been_resynced(bench):
    async def scenario(b):
        await b.boot()
        node = b.connect()
        assert await until(lambda: node.synced)
        await b.halt()
        after = await b.boot()
        assert await until(lambda: after.users == {1, 2, 3} and node.synced)
        await node.update_user(SimpleNamespace(id=9, username="u9", key="k"))
        assert await until(lambda: 9 in after.users)
    bench(scenario)
