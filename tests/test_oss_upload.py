"""OSS 对象上传大小预检回归测试:

object_upload 曾经先把整个 content_b64 解码进内存,到
put_object_content 才触发 50MB 上限——超大请求会在校验前就占满
内存。修复后:先按 base64 长度估算原始大小(约为编码长度 3/4)并
拦截,解码后再由 put_object_content 执行精确上限。

运行:python -m unittest tests.test_oss_upload -v
"""
import base64
import os
import tempfile
import unittest

os.environ.setdefault("DATA_DIR", tempfile.mkdtemp(prefix="oss-test-"))

from fastapi import HTTPException  # noqa: E402

from app.routers import oss  # noqa: E402
from app.schemas import OssObjectIn  # noqa: E402


class TestOssUploadPrecheck(unittest.TestCase):
    def setUp(self):
        self.orig_account = oss._oci_account
        self.orig_get_account = oss._get_account
        self.orig_put = oss.oci_client.put_object_content
        self.orig_max = oss.oci_client.MAX_OSS_OBJECT
        oss._oci_account = lambda account_id: {"id": 1, "provider": "oci"}
        oss._get_account = lambda account_id: {"id": 1, "provider": "oci"}
        oss.oci_client.MAX_OSS_OBJECT = 1024   # 测试用小上限
        self.put_calls = []

        def fake_put(acct, bucket, name, content):
            self.put_calls.append((bucket, name, content))
            return {"ok": True, "size": len(content)}

        oss.oci_client.put_object_content = fake_put

    def tearDown(self):
        oss._oci_account = self.orig_account
        oss._get_account = self.orig_get_account
        oss.oci_client.put_object_content = self.orig_put
        oss.oci_client.MAX_OSS_OBJECT = self.orig_max

    def _body(self, content_b64):
        return OssObjectIn(account_id=1, bucket="b", name="f.bin",
                           content_b64=content_b64)

    def test_oversize_rejected_before_decode_and_put(self):
        """2048 字符 base64(约 1536B 解码后)必须 413,且 put 未被调用。"""
        with self.assertRaises(HTTPException) as cm:
            oss.object_upload(self._body("A" * 2048))
        self.assertEqual(cm.exception.status_code, 413)
        self.assertEqual(self.put_calls, [])

    def test_within_limit_uploads_normally(self):
        """上限内上传不受影响,解码后内容正确传给 put。"""
        raw = b"y" * 100
        res = oss.object_upload(self._body(base64.b64encode(raw).decode()))
        self.assertEqual(res, {"ok": True, "size": 100})
        self.assertEqual(len(self.put_calls), 1)
        self.assertEqual(self.put_calls[0][2], raw)

    def test_exactly_at_limit_is_not_falsely_rejected(self):
        """恰好等于上限的文件不得被预检误拒(base64 填充容差)。"""
        raw = b"z" * 1024
        res = oss.object_upload(self._body(base64.b64encode(raw).decode()))
        self.assertEqual(res, {"ok": True, "size": 1024})
        self.assertEqual(len(self.put_calls), 1)


if __name__ == "__main__":
    unittest.main(verbosity=2)
