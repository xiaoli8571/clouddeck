"""Lightsail 换 IP 停机超时回归测试:

lightsail_change_ip 的停机等待循环曾经没有超时分支:实例 5 分钟内
一直停不下来时,循环静默退出、代码继续调 start_instance,最终把
没换过的旧 IP 当作新 IP 返回(假成功)。EC2 的同款函数
(change_public_ip)一直有 else: raise 超时分支,此处补齐。

运行:python -m unittest tests.test_change_ip -v
"""
import os
import tempfile
import unittest

os.environ.setdefault("DATA_DIR", tempfile.mkdtemp(prefix="changeip-test-"))

from app import aws_cloud  # noqa: E402
from app.pcreds import ProviderError  # noqa: E402


class FakeTime:
    """每次 time() 前进 10 秒,300 秒等待在测试里瞬间跑完。"""

    def __init__(self):
        self.now = 1000.0

    def time(self):
        self.now += 10.0
        return self.now

    def sleep(self, sec):
        pass


class FakeLSStuck:
    """停机卡住:状态永远是 running。"""

    def __init__(self):
        self.stop_called = False
        self.start_called = False

    def get_instance(self, instanceName=""):
        return {"instance": {"state": {"name": "running"},
                             "publicIpAddress": "1.2.3.4"}}

    def stop_instance(self, instanceName=""):
        self.stop_called = True

    def start_instance(self, instanceName=""):
        self.start_called = True


class FakeLSOk:
    """正常流转:stop 后变 stopped,start 后变 running 并换新 IP。"""

    def __init__(self):
        self.state = "running"
        self.ip = "1.2.3.4"
        self.start_called = False

    def get_instance(self, instanceName=""):
        return {"instance": {"state": {"name": self.state},
                             "publicIpAddress": self.ip}}

    def stop_instance(self, instanceName=""):
        self.state = "stopped"

    def start_instance(self, instanceName=""):
        self.start_called = True
        self.state = "running"
        self.ip = "5.6.7.8"


class TestLightsailChangeIpTimeout(unittest.TestCase):
    def setUp(self):
        self.acct = {"id": 1}
        self.orig_ls = aws_cloud._ls
        self.orig_time = aws_cloud.time
        aws_cloud.time = FakeTime()

    def tearDown(self):
        aws_cloud._ls = self.orig_ls
        aws_cloud.time = self.orig_time

    def test_stop_timeout_raises_and_never_starts(self):
        """停机超时必须抛错,且绝不能继续调 start_instance。"""
        ls = FakeLSStuck()
        aws_cloud._ls = lambda acct, region: ls
        with self.assertRaises(ProviderError) as cm:
            aws_cloud.lightsail_change_ip(lambda m: None, self.acct, "ap-northeast-1", "web")
        self.assertIn("等待停止超时", str(cm.exception))
        self.assertTrue(ls.stop_called)
        self.assertFalse(ls.start_called)

    def test_happy_path_still_returns_new_ip(self):
        """正常停机/开机流程不受影响,新旧 IP 正确返回。"""
        ls = FakeLSOk()
        aws_cloud._ls = lambda acct, region: ls
        res = aws_cloud.lightsail_change_ip(lambda m: None, self.acct, "ap-northeast-1", "web")
        self.assertEqual(res, {"old_ip": "1.2.3.4", "new_ip": "5.6.7.8"})
        self.assertTrue(ls.start_called)


if __name__ == "__main__":
    unittest.main(verbosity=2)
