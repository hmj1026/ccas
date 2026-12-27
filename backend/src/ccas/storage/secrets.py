"""Master key 管理與 Fernet 對稱加密。

本模組提供 ``MasterKeyManager``，封裝 ``${CCAS_DATA_LOCATION}/secrets/master.key``
的 lazy 讀取、首次自動產生（權限 0600），以及 Fernet encrypt / decrypt。

設計要點：
- ``load_or_create`` 為冪等：首次呼叫產生新 key，其後皆讀既有檔。
- 寫檔先寫入同目錄 0600 暫存檔並 ``fsync``，再以 ``os.link`` 原子硬連結建立
  避免 race，並在既有 dir 缺少時自動建立。
- ``decrypt`` 在 master.key 不匹配時 raise ``MasterKeyMismatchError``，
  訊息明示「請確認 ${CCAS_DATA_LOCATION} 完整還原」，便於 operator 排查
  備份遺失情況（spec oauth-onboarding-ui §1.1 要求 fail-loud）。

不依賴 ``Settings``（只吃 ``Path``），便於單元測試與 entrypoint 端的呼叫者解耦。
"""

from __future__ import annotations

import logging
import os
import tempfile
import threading
from pathlib import Path

from cryptography.fernet import Fernet, InvalidToken

from ccas.errors import CcasError

logger = logging.getLogger(__name__)


class MasterKeyMismatchError(CcasError):
    """master.key 與既有 ciphertext 不匹配。

    最常見成因：使用者只還原了 SQLite / staging，未還原 ``data/secrets/``，
    導致 entrypoint 自動產生新 master.key 但既有 ``bank_secrets`` 仍以舊 key
    加密。錯誤訊息會引導操作者還原備份。
    """


class MasterKeyManager:
    """封裝 master.key 檔的 lazy 讀寫與 Fernet 加密／解密。

    Attributes:
        master_key_path: master.key 檔路徑（通常為
            ``${CCAS_DATA_LOCATION}/secrets/master.key``）。
    """

    def __init__(self, master_key_path: Path) -> None:
        self.master_key_path = Path(master_key_path)
        self._fernet: Fernet | None = None
        # Guard the lazy ``_fernet`` cache against double-init when callers run
        # in a threadpool (e.g. FastAPI ``loop.run_in_executor``). The double-
        # checked locking pattern keeps the fast path lock-free.
        self._fernet_lock = threading.Lock()

    def load_or_create(self) -> bytes:
        """讀取既有 master.key；若不存在則產生新 key 並原子建立 0600 檔。

        先寫入同目錄 0600 暫存檔並 ``fsync``，再以 ``os.link`` 原子硬連結至
        目標路徑，避免多行程首次並發啟動時讀到空檔或半寫入檔；若競爭失敗
        （``FileExistsError``）則讀取已完整寫入的目標檔。

        Returns:
            44-byte base64 url-safe encoded Fernet key。
        """
        try:
            return self.master_key_path.read_bytes()
        except FileNotFoundError:
            pass

        self.master_key_path.parent.mkdir(parents=True, exist_ok=True)
        key = Fernet.generate_key()
        tmp = tempfile.NamedTemporaryFile(
            dir=str(self.master_key_path.parent),
            delete=False,
            prefix=f".{self.master_key_path.name}.",
            suffix=".tmp",
        )
        tmp_path = Path(tmp.name)
        try:
            try:
                os.chmod(tmp_path, 0o600)
                tmp.write(key)
                tmp.flush()
                os.fsync(tmp.fileno())
            finally:
                tmp.close()
            try:
                os.link(tmp_path, self.master_key_path)
            except FileExistsError:
                # 另一個行程已先完成寫入並 link，讀取完整目標檔。
                return self.master_key_path.read_bytes()
        finally:
            tmp_path.unlink(missing_ok=True)

        logger.info(
            "已自動產生 master.key",
            extra={"path": str(self.master_key_path)},
        )
        return key

    def get_fernet(self) -> Fernet:
        """回傳已綁定 master key 的 Fernet instance（lazy + 快取，thread-safe）。"""
        if self._fernet is None:
            with self._fernet_lock:
                if self._fernet is None:
                    self._fernet = Fernet(self.load_or_create())
        return self._fernet

    def encrypt(self, plaintext: str) -> str:
        """Fernet 加密；回傳 base64 url-safe ciphertext。"""
        token = self.encrypt_bytes(plaintext.encode("utf-8"))
        return token.decode("ascii")

    def encrypt_bytes(self, plaintext: bytes) -> bytes:
        """Fernet 加密 bytes，供二進位 secret 共用同一把 master key。"""
        return self.get_fernet().encrypt(plaintext)

    def decrypt(self, ciphertext: str) -> str:
        """Fernet 解密；不匹配時 raise MasterKeyMismatchError。

        Args:
            ciphertext: ``encrypt`` 產生的 base64 url-safe ciphertext。

        Raises:
            MasterKeyMismatchError: 當前 master.key 無法解密該 ciphertext，
                通常代表 ``data/secrets/master.key`` 與既有加密資料不同源。
        """
        plaintext = self.decrypt_bytes(ciphertext.encode("ascii"))
        return plaintext.decode("utf-8")

    def decrypt_bytes(self, ciphertext: bytes) -> bytes:
        """Fernet 解密 bytes；key 不匹配時回報既有的 mismatch error。"""
        try:
            return self.get_fernet().decrypt(ciphertext)
        except InvalidToken as exc:
            raise MasterKeyMismatchError(
                "master.key 與密文不匹配，請確認 ${CCAS_DATA_LOCATION} 完整備份還原",
                context={"key_path": str(self.master_key_path)},
            ) from exc
