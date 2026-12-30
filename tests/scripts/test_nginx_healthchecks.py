"""nginx 容器的健康檢查必須連 127.0.0.1，不可用 localhost。

nginx 只有 `listen 8080;`（IPv4）。容器內的 localhost 可能先解析成 ::1，而 BusyBox
wget 不會改試下一個位址：frontend 會變成 unhealthy，proxy 因此不啟動，網頁打不開。
"""

from pathlib import Path
import re
import unittest

REPO_ROOT = Path(__file__).resolve().parents[2]
# 檔案 -> wget 健康檢查的網址數
WGET_URLS = {
    "docker/docker-compose.yml": 3,
    "docker/proxy/Dockerfile": 1,
    "frontend/Dockerfile": 1,
}


class TestNginxHealthchecks(unittest.TestCase):
    def test_wget_checks_use_the_ipv4_loopback(self) -> None:
        for rel_path, count in WGET_URLS.items():
            text = (REPO_ROOT / rel_path).read_text(encoding="utf-8")
            hosts = re.findall(r"wget -qO- http://([^:/\s]+)", text)
            with self.subTest(file=rel_path):
                self.assertEqual(
                    hosts,
                    ["127.0.0.1"] * count,
                    f"{rel_path}: nginx 只監聽 IPv4，健康檢查請用 127.0.0.1",
                )


if __name__ == "__main__":
    unittest.main()
