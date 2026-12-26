"""PDF 密碼解析模組（委派 ``ccas.storage.bank_credentials``）。

優先序（oauth-onboarding-ui §5.6）：

1. ``bank_secrets`` 主 DB row（以 ``MasterKeyManager`` Fernet 解密）
2. ``bank_secret_candidates`` 備用 DB 候選密碼
   （依 ``id ASC``，``resolve_passwords`` 使用）
3. 環境變數 ``PDF_PASSWORD_{BANK_CODE}``（以及 legacy 一律走 env）
4. 無

當 DB row 存在但解密失敗時 raise ``DecryptError``，明確指出 master.key
與密文不匹配（避免被誤判為 PDF 密碼錯）。
"""

from __future__ import annotations

from ccas.storage.bank_credentials import (
    resolve_pdf_password as resolve_password,
)
from ccas.storage.bank_credentials import (
    resolve_pdf_passwords as resolve_passwords,
)

__all__ = ["resolve_password", "resolve_passwords"]
