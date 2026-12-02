"""SFTP 上传大小限制回归测试:

upload 握手时只校验客户端声明的 size,之后 uchunk 把解码后的数据
无限追加进 up_buf,从未校验实际收到的数据量——声明 1KB、实发
1GB 也能把面板进程内存撑爆(OOM)。另外超限/未开始上传时调
udone,旧代码仍会以 "wb" 写出一个空文件,可能把目标位置的已有
文件截断为空。修复后:累计超限立即报错并丢弃缓冲,udone 拒绝写文件。

运行:python -m unittest tests.test_sftp_upload -v
"""
import asyncio
import base64
import json
import os
import tempfile
import unittest

os.environ.setdefault("DATA_DIR", tempfile.mkdtemp(prefix="sftp-test-"))

import asyncssh  # noqa: E402
from starlette.websockets import WebSocketDisconnect  # noqa: E402

from app import security  # noqa: E402
from app.routers import wssh  # noqa: E402
from app.security import init as security_init  # noqa: E402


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


class FakeSFTPFile:
    def __init__(self, sftp):
        self._sftp = sftp

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def write(self, data):
        self._sftp.writes.append(bytes(data))

    async def read(self, n=-1):
        return b""


class FakeSFTP:
    def __init__(self):
        self.writes = []
        self.opened = []

    async def realpath(self, path):
        return "/home/u"

    async def readdir(self, path):
        return []

    def open(self, path, mode="rb"):
        self.opened.append((path, mode))
        return FakeSFTPFile(self)


class FakeConn:
    def __init__(self, sftp):
        self._sftp = sftp

    async def start_sftp_client(self):
        return self._sftp

    def close(self):
        pass


def _b64(n_bytes):
    return base64.b64encode(b"x" * n_bytes).decode()


class TestSftpUploadLimit(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        security_init()

    def setUp(self):
        self.sftp = FakeSFTP()
        sftp = self.sftp
        self.orig_connect = asyncssh.connect

        async def fake_connect(host, **kw):
            return FakeConn(sftp)

        asyncssh.connect = fake_connect
        self.orig_max = wssh.MAX_TRANSFER
        wssh.MAX_TRANSFER = 1024   # 测试用小上限,避免真发 50MB
        self.token = security.create_session()

    def tearDown(self):
        asyncssh.connect = self.orig_connect
        wssh.MAX_TRANSFER = self.orig_max

    def _drive(self, messages):
        async def _main():
            ws = FakeWS({security.COOKIE_NAME: self.token})
            task = asyncio.create_task(wssh.ws_sftp(ws))
            for m in messages:
                await ws.queue.put(json.dumps(m))
                await asyncio.sleep(0.01)
            await ws.queue.put(None)
            await asyncio.wait_for(task, timeout=5)
            return ws

        return asyncio.run(_main())

    def _open(self):
        return {"type": "open", "host": "h1", "port": 22,
                "username": "root", "auth": "password", "secret": "pw"}

    def test_chunks_beyond_limit_are_rejected_and_nothing_written(self):
        """声明 100B、实发 1200B:第 2 个 chunk 后必须报错,udone 不写文件。"""
        ws = self._drive([
            self._open(),
            {"type": "upload", "path": "/up/file.txt", "size": 100},
            {"type": "uchunk", "data": _b64(600)},
            {"type": "uchunk", "data": _b64(600)},
            {"type": "udone"},
        ])
        errs = [m for m in ws.sent if m.get("type") == "error"]
        self.assertTrue(any("超过" in m.get("message", "") for m in errs),
                        "累计超限后没有报错: %r" % (ws.sent,))
        self.assertEqual(self.sftp.writes, [], "超限上传仍写出了文件")

    def test_upload_within_limit_still_works(self):
        """上限内上传不受影响:100B 正常写出并回 ok。"""
        ws = self._drive([
            self._open(),
            {"type": "upload", "path": "/up/file.txt", "size": 100},
            {"type": "uchunk", "data": _b64(100)},
            {"type": "udone"},
        ])
        self.assertEqual(self.sftp.writes, [b"x" * 100])
        self.assertTrue(any(m.get("type") == "ok" for m in ws.sent))

    def test_declared_oversize_then_udone_writes_nothing(self):
        """声明就超限时,随后 udone 不得再写出空文件(旧代码会截断目标文件)。"""
        ws = self._drive([
            self._open(),
            {"type": "upload", "path": "/up/file.txt", "size": 999999},
            {"type": "udone"},
        ])
        self.assertEqual(self.sftp.writes, [], "超限声明后 udone 写出了空文件")


if __name__ == "__main__":
    unittest.main(verbosity=2)
