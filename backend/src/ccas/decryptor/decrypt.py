"""PDF decrypt core with master.key encryption at rest.

The decrypted PDF exists only in memory; the staged file is atomically replaced
with Fernet ciphertext before the decrypt stage returns.
"""

import asyncio
from dataclasses import dataclass
from io import BytesIO
from pathlib import Path

import pikepdf

from ccas.errors import DecryptError
from ccas.shared.isolated import run_isolated
from ccas.storage.secrets import MasterKeyManager
from ccas.storage.statement_pdfs import (
    is_statement_pdf_ciphertext_file,
    read_statement_pdf_bytes,
    write_statement_pdf,
)


class DecryptionError(DecryptError):
    """PDF 解密失敗時拋出的例外。"""

    def __init__(self, reason: str = "", **ctx: object) -> None:
        super().__init__("PDF 解密失敗", reason=reason, **ctx)


def _load_pdf_source(
    pdf_path: Path, master_key_manager: MasterKeyManager
) -> tuple[Path | bytes, bool]:
    """Peek at the file prefix; unwrap Fernet files once, otherwise keep the path."""
    if is_statement_pdf_ciphertext_file(pdf_path):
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


def _unlock(
    pdf_source: Path | bytes, passwords: tuple[str, ...], *, already_stored: bool
) -> tuple[DecryptResult, bytes | None] | None:
    """Return the result and the bytes to store, or None if no password fits.

    There are no bytes to store when an ``already_stored`` PDF needs no password.
    Runs in a child process: it gets no master key and writes no file, so it can
    be killed at any point.
    """
    for password in (None, *passwords):
        try:
            with _open_pdf(pdf_source, password) as pdf:
                result = DecryptResult(needed_decryption=password is not None)
                if already_stored and not result.needed_decryption:
                    return result, None
                plaintext = BytesIO()
                pdf.save(plaintext)
                return result, plaintext.getvalue()
        except pikepdf.PasswordError:
            continue
    return None


async def decrypt_pdf_multi(
    pdf_path: Path,
    passwords: tuple[str, ...],
    master_key_manager: MasterKeyManager,
    *,
    timeout: float,
) -> DecryptResult:
    """嘗試以多組候選密碼解密 PDF 檔案。

    流程：
    1. 嘗試無密碼開啟 -- 成功表示未加密，直接透通
    2. 依序嘗試 passwords tuple 中每個密碼
    3. 任一成功即以 master.key 加密並原子覆寫原始檔案
    4. 全失敗或無候選密碼則拋出 DecryptionError

    步驟 1、2 在子行程執行；逾時會終止子行程，原始檔案保持不變。

    Args:
        pdf_path: PDF 檔案路徑。
        passwords: 候選密碼 tuple（主密碼優先）。
        master_key_manager: 讀寫 staging 密文所用的 master.key。
        timeout: 開啟與解密這份 PDF 的時間上限（秒）。

    Returns:
        DecryptResult 描述解密結果。

    Raises:
        DecryptionError: 密碼缺漏、全部錯誤，或逾時。
        FileNotFoundError: PDF 檔案不存在。
    """
    pdf_source, was_ciphertext = await asyncio.to_thread(
        _load_pdf_source, pdf_path, master_key_manager
    )
    try:
        unlocked = await asyncio.wait_for(
            run_isolated(_unlock, pdf_source, passwords, already_stored=was_ciphertext),
            timeout=timeout,
        )
    except TimeoutError:
        raise DecryptionError(f"解密逾時（{timeout:g} 秒）") from None
    if unlocked is None:
        if not passwords:
            raise DecryptionError("Password not found in settings")
        raise DecryptionError(f"Invalid password (tried {len(passwords)} candidates)")
    result, plaintext = unlocked
    if plaintext is not None:
        await asyncio.to_thread(
            write_statement_pdf, pdf_path, plaintext, master_key_manager
        )
    return result
