"""PDF decrypt core with master.key encryption at rest.

The decrypted PDF exists only in memory; the staged file is atomically replaced
with Fernet ciphertext before the decrypt stage returns.
"""

from dataclasses import dataclass
from io import BytesIO
from pathlib import Path

import pikepdf

from ccas.errors import DecryptError
from ccas.storage.atomic import atomic_write_bytes
from ccas.storage.secrets import MasterKeyManager
from ccas.storage.statement_pdfs import (
    is_statement_pdf_ciphertext,
    read_statement_pdf_bytes,
)


class DecryptionError(DecryptError):
    """PDF 解密失敗時拋出的例外。"""

    def __init__(self, reason: str = "", **ctx: object) -> None:
        super().__init__("PDF 解密失敗", reason=reason, **ctx)


def _save_decrypted(
    pdf_path: Path,
    pdf_source: Path | bytes,
    password: str | None,
    master_key_manager: MasterKeyManager,
) -> None:
    """Decrypt PDF bytes to memory, then atomically replace staging with ciphertext."""
    source = BytesIO(pdf_source) if isinstance(pdf_source, bytes) else pdf_source
    with pikepdf.open(source, password=password or "") as pdf:
        plaintext = BytesIO()
        pdf.save(plaintext)
    atomic_write_bytes(
        pdf_path,
        master_key_manager.encrypt_bytes(plaintext.getvalue()),
        mode=0o600,
    )


def _load_pdf_source(
    pdf_path: Path, master_key_manager: MasterKeyManager
) -> tuple[Path | bytes, bool]:
    """Peek at the file prefix; unwrap Fernet files once, otherwise keep the path."""
    with pdf_path.open("rb") as staged_pdf:
        prefix = staged_pdf.read(5)
    if is_statement_pdf_ciphertext(prefix):
        pdf_bytes, was_ciphertext = read_statement_pdf_bytes(
            pdf_path, master_key_manager
        )
        return pdf_bytes, was_ciphertext
    return pdf_path, False


def _open_pdf(pdf_source: Path | bytes, password: str | None):
    source = BytesIO(pdf_source) if isinstance(pdf_source, bytes) else pdf_source
    return pikepdf.open(source, password=password or "")


@dataclass(frozen=True)
class DecryptResult:
    """PDF 解密結果。

    Attributes:
        needed_decryption: True 表示 PDF 原本有銀行密碼並已解開；False 表示
                           PDF 未加密透通，或已是 master.key 密文（重試時略過）。
    """

    needed_decryption: bool


def decrypt_pdf_multi(
    pdf_path: Path,
    passwords: tuple[str, ...],
    master_key_manager: MasterKeyManager,
) -> DecryptResult:
    """嘗試以多組候選密碼解密 PDF 檔案。

    流程：
    1. 嘗試無密碼開啟 -- 成功表示未加密，直接透通
    2. 依序嘗試 passwords tuple 中每個密碼
    3. 任一成功即以 master.key 加密並原子覆寫原始檔案
    4. 全失敗或無候選密碼則拋出 DecryptionError

    Args:
        pdf_path: PDF 檔案路徑。
        passwords: 候選密碼 tuple（主密碼優先）。

    Returns:
        DecryptResult 描述解密結果。

    Raises:
        DecryptionError: 密碼缺漏或全部錯誤導致無法解密。
        FileNotFoundError: PDF 檔案不存在。
    """
    pdf_source, was_ciphertext = _load_pdf_source(pdf_path, master_key_manager)

    try:
        with _open_pdf(pdf_source, password=None) as pdf:
            if was_ciphertext:
                return DecryptResult(needed_decryption=False)
            plaintext = BytesIO()
            pdf.save(plaintext)
        atomic_write_bytes(
            pdf_path,
            master_key_manager.encrypt_bytes(plaintext.getvalue()),
            mode=0o600,
        )
        return DecryptResult(needed_decryption=False)
    except pikepdf.PasswordError:
        pass

    if not passwords:
        raise DecryptionError("Password not found in settings")

    for pw in passwords:
        try:
            _save_decrypted(pdf_path, pdf_source, pw, master_key_manager)
            return DecryptResult(needed_decryption=True)
        except pikepdf.PasswordError:
            continue

    raise DecryptionError(f"Invalid password (tried {len(passwords)} candidates)")


def decrypt_pdf(
    pdf_path: Path,
    password: str | None,
    master_key_manager: MasterKeyManager,
) -> DecryptResult:
    """嘗試解密 PDF 檔案並以 master.key 密文覆寫原始路徑。

    流程：
    1. 嘗試無密碼開啟 -- 成功表示未加密，直接透通
    2. 若拋出 PasswordError 且無密碼可用 -- 拋出 DecryptionError
    3. 以密碼開啟 -- 成功則覆寫原始檔案；仍失敗則拋出 DecryptionError

    Args:
        pdf_path: PDF 檔案路徑。
        password: 解密密碼；若為 None 且 PDF 加密則會失敗。

    Returns:
        DecryptResult 描述解密結果。

    Raises:
        DecryptionError: 密碼缺漏或錯誤導致無法解密。
        FileNotFoundError: PDF 檔案不存在。
    """
    pdf_source, was_ciphertext = _load_pdf_source(pdf_path, master_key_manager)
    try:
        with _open_pdf(pdf_source, password=None) as pdf:
            if was_ciphertext:
                return DecryptResult(needed_decryption=False)
            plaintext = BytesIO()
            pdf.save(plaintext)
        atomic_write_bytes(
            pdf_path,
            master_key_manager.encrypt_bytes(plaintext.getvalue()),
            mode=0o600,
        )
        return DecryptResult(needed_decryption=False)
    except pikepdf.PasswordError:
        pass

    if password is None:
        raise DecryptionError("Password not found in settings")

    try:
        _save_decrypted(pdf_path, pdf_source, password, master_key_manager)
        return DecryptResult(needed_decryption=True)
    except pikepdf.PasswordError as exc:
        raise DecryptionError("Invalid password") from exc
