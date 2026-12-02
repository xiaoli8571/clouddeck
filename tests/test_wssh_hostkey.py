"""Web SSH 主机密钥不匹配回归测试:

ws_ssh 的 TOFU 校验在指纹不匹配时只发了 error 就 continue,没有关闭
那条已经完成认证的 SSH 连接。连接会一直挂着,直到 WebSocket 断开;
若用户再发一次 open,conn 被覆盖,旧连接彻底泄漏——等于留了一条
到可疑主机(可能中间人)的已认证会话。修复后:不匹配时立即
conn.close() 并置空。

运行:python -m unittest tests.test_wssh_hostkey -v
"""
import asyncio
import json
import os
import tempfile
import unittest

os.environ.setdefault("DATA_DIR", tempfile.mkdtemp(prefix="wssh-test-"))

import asyncssh  # noqa: E402
from starlette.websockets import WebSocketDisconnect  # noqa: E402

from app import security  # noqa: E402
from app.routers import wssh  # noqa: E402
from app.security import init as security_init  # noqa: E402


class FakeKey:
    def __init__(self, fp):
        self._fp = fp

    def get_fingerprint(self, hash_name="sha256"):
        return self._fp


class FakeConn:
    """假 SSH 连接:记录 close() 是否被调用。"""

    def __init__(self, fp):
        self._fp = fp
        self.closed = False
        self.close_calls = 0

    def get_server_host_key(self):
        return FakeKey(self._fp)

    def close(self):
        self.closed = True
        self.close_calls += 1


class FakeWS:
    def __init__(self, cookies):
        self.cookies = cookies
        self.sent = []
        self.queue = asyncio.Queue()
        self.closed_code = None

    async def accept(self):
        pass

    async def send_text(self, text):
        self.sent.append(json.loads(text))

    async def receive_text(self):
        msg = await self.queue.get()
        if msg is None:
            raise WebSocketDisconnect()
        return msg

    async def close(self, code=None):
        self.closed_code = code


class TestHostkeyMismatchClosesConn(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        security_init()

    def setUp(self):
        self.created = []
        self.orig_connect = asyncssh.connect

        async def fake_connect(host, **kw):
            conn = FakeConn("SHA256:BBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBB")
            self.created.append(conn)
            return conn

        asyncssh.connect = fake_connect
        # known_hosts 里记的是另一枚指纹 -> 触发不匹配分支
        self.known_path = wssh.KNOWN_HOSTS_PATH
        self.known_path.parent.mkdir(parents=True, exist_ok=True)
        self._had_known = self.known_path.exists()
        self._old_known = self.known_path.read_text() if self._had_known else None
        self.known_path.write_text(json.dumps(
            {"h1:22": "SHA256:AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA"}))
        self.token = security.create_session()

    def tearDown(self):
        asyncssh.connect = self.orig_connect
        if self._had_known:
            self.known_path.write_text(self._old_known)
        else:
            try:
                self.known_path.unlink()
            except FileNotFoundError:
                pass

    def _run_mismatch(self):
        async def _main():
            ws = FakeWS({security.COOKIE_NAME: self.token})
            task = asyncio.create_task(wssh.ws_ssh(ws))
            await ws.queue.put(json.dumps({
                "type": "open", "host": "h1", "port": 22,
                "username": "root", "auth": "password", "secret": "pw"}))
            # 等不匹配报错发出
            for _ in range(200):
                if any(m.get("type") == "error" and "主机密钥不匹配" in m.get("message", "")
                       for m in ws.sent):
                    break
                await asyncio.sleep(0.01)
            else:
                raise AssertionError("no hostkey mismatch error sent: %r" % (ws.sent,))
            mismatch_conn = self.created[0]
            # 关键断言:报错发出时,连接必须已经关掉(而不是等 WebSocket 断开才关)
            closed_at_error = mismatch_conn.closed
            await ws.queue.put(None)   # 断开
            await asyncio.wait_for(task, timeout=5)
            return closed_at_error, ws

        return asyncio.run(_main())

    def test_mismatch_closes_connection_immediately(self):
        closed_at_error, ws = self._run_mismatch()
        self.assertTrue(closed_at_error, "指纹不匹配报错后,已认证的 SSH 连接仍开着")
        self.assertEqual(len(self.created), 1)


if __name__ == "__main__":
    unittest.main(verbosity=2)
