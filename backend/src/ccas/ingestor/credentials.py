"""銀行網銀登入憑證解析（P3-7，委派 ``ccas.storage.bank_credentials``）。

優先序（鏡像 ``ccas.decryptor.password.resolve_password``）：

1. ``bank_login_credentials`` DB row（以 ``MasterKeyManager`` Fernet 解密）
2. 環境變數 ``{BANK_CODE}_{KEY}``（legacy fallback）
3. 無 → ``None``

當 DB row 存在但解密失敗時 raise ``IngestError``，明確指出 master.key
與密文不匹配（避免被誤判為憑證錯誤）。

``BANK_LOGIN_CREDENTIAL_KEYS`` 是「哪些 ``{BANK}_{KEY}`` 屬於登入憑證」的
唯一真實來源，定義於 ``ccas.storage.bank_credentials``。
"""

from __future__ import annotations

from ccas.storage.bank_credentials import (
    BANK_LOGIN_CREDENTIAL_KEYS,
    known_credentials,
)
from ccas.storage.bank_credentials import (
    resolve_login_credential as resolve_bank_credential,
)

__all__ = [
    "BANK_LOGIN_CREDENTIAL_KEYS",
    "known_credentials",
    "resolve_bank_credential",
]
