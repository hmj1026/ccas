"""Multi-password fallback decryption tests."""

from io import BytesIO
from pathlib import Path
from unittest.mock import MagicMock, patch

import pikepdf
import pytest

from ccas.decryptor.decrypt import DecryptionError, DecryptResult, decrypt_pdf_multi
from ccas.storage.secrets import MasterKeyManager


@pytest.fixture
def master_key_manager(tmp_path: Path) -> MasterKeyManager:
    return MasterKeyManager(tmp_path / "master.key")


class TestDecryptPdfMultiUnencrypted:
    """Unencrypted PDF passthrough with multi-password API."""

    @patch("ccas.decryptor.decrypt.pikepdf")
    async def test_unencrypted_passthrough(
        self, mock_pikepdf, tmp_path: Path, master_key_manager: MasterKeyManager
    ):
        """Unencrypted PDF passes through regardless of passwords."""
        pdf_path = tmp_path / "bill.pdf"
        pdf_path.write_bytes(b"%PDF-1.7 original")
        mock_pdf = MagicMock()
        mock_pdf.save.side_effect = lambda output: output.write(b"decrypted")
        mock_pikepdf.open.return_value.__enter__ = MagicMock(return_value=mock_pdf)
        mock_pikepdf.open.return_value.__exit__ = MagicMock(return_value=False)

        result = await decrypt_pdf_multi(
            pdf_path,
            ("pw1", "pw2"),
            master_key_manager=master_key_manager,
            timeout=60.0,
        )

        assert result == DecryptResult(needed_decryption=False)
        assert master_key_manager.decrypt_bytes(pdf_path.read_bytes()) == b"decrypted"
        assert not any(tmp_path.glob("*.dec.tmp"))

    async def test_plaintext_staged_pdf_is_not_fully_read_before_pikepdf_open(
        self,
        tmp_path: Path,
        master_key_manager: MasterKeyManager,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        pdf_path = tmp_path / "bill.pdf"
        with pikepdf.new() as pdf:
            pdf.add_blank_page()
            pdf.save(pdf_path)
        master_key_manager.get_fernet()

        def reject_full_read(_path: Path) -> bytes:
            pytest.fail("plain PDF should be opened from its path after prefix peek")

        monkeypatch.setattr(Path, "read_bytes", reject_full_read)

        result = await decrypt_pdf_multi(pdf_path, (), master_key_manager, timeout=60.0)

        assert result == DecryptResult(needed_decryption=False)

    async def test_fernet_pdf_is_read_once_then_opened_from_memory(
        self,
        tmp_path: Path,
        master_key_manager: MasterKeyManager,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        pdf_path = tmp_path / "bill.pdf"
        with pikepdf.new() as pdf:
            pdf.add_blank_page()
            plaintext = BytesIO()
            pdf.save(plaintext)
        master_key_manager.get_fernet()
        pdf_path.write_bytes(master_key_manager.encrypt_bytes(plaintext.getvalue()))
        original_read_bytes = Path.read_bytes
        read_count = 0

        def count_target_reads(path: Path) -> bytes:
            nonlocal read_count
            if path == pdf_path:
                read_count += 1
            return original_read_bytes(path)

        monkeypatch.setattr(Path, "read_bytes", count_target_reads)

        result = await decrypt_pdf_multi(pdf_path, (), master_key_manager, timeout=60.0)

        assert result == DecryptResult(needed_decryption=False)
        assert read_count == 1


class TestDecryptPdfMultiFallback:
    """Multi-password fallback behavior."""

    @pytest.mark.parametrize(
        ("passwords", "succeeds"),
        [(("bank-password",), True), (("wrong-password",), False)],
    )
    async def test_fernet_wrapped_bank_password_pdf_is_decrypted_before_reencrypt(
        self,
        passwords: tuple[str, ...],
        succeeds: bool,
        tmp_path: Path,
        master_key_manager: MasterKeyManager,
    ) -> None:
        bank_pdf = BytesIO()
        with pikepdf.new() as pdf:
            pdf.add_blank_page()
            pdf.save(
                bank_pdf,
                encryption=pikepdf.Encryption(
                    owner="owner-password", user="bank-password"
                ),
            )
        path = tmp_path / "nested.pdf"
        original_ciphertext = master_key_manager.encrypt_bytes(bank_pdf.getvalue())
        path.write_bytes(original_ciphertext)

        if not succeeds:
            with pytest.raises(DecryptionError, match="Invalid password"):
                await decrypt_pdf_multi(
                    path, passwords, master_key_manager, timeout=60.0
                )
            assert path.read_bytes() == original_ciphertext
            return

        result = await decrypt_pdf_multi(
            path, passwords, master_key_manager, timeout=60.0
        )

        assert result == DecryptResult(needed_decryption=True)
        stored_pdf = master_key_manager.decrypt_bytes(path.read_bytes())
        with pikepdf.open(BytesIO(stored_pdf)) as pdf:
            assert len(pdf.pages) == 1
            assert not pdf.is_encrypted

    @patch("ccas.decryptor.decrypt.pikepdf")
    async def test_primary_succeeds_legacy_not_tried(
        self, mock_pikepdf, tmp_path: Path, master_key_manager: MasterKeyManager
    ):
        """Primary password works -> legacy never attempted."""
        mock_pikepdf.PasswordError = type("PasswordError", (Exception,), {})
        pdf_path = tmp_path / "encrypted.pdf"
        pdf_path.write_bytes(b"%PDF-1.7 original")
        call_count = {"n": 0}

        def fake_open(path, password=None, **kwargs):
            call_count["n"] += 1
            if call_count["n"] == 1:
                raise mock_pikepdf.PasswordError("encrypted")
            inner = MagicMock()
            inner.save.side_effect = lambda output: output.write(b"decrypted")
            ctx = MagicMock()
            ctx.__enter__ = MagicMock(return_value=inner)
            ctx.__exit__ = MagicMock(return_value=False)
            return ctx

        mock_pikepdf.open.side_effect = fake_open

        result = await decrypt_pdf_multi(
            pdf_path,
            ("correct-pw", "legacy-pw"),
            master_key_manager=master_key_manager,
            timeout=60.0,
        )

        assert result == DecryptResult(needed_decryption=True)
        assert call_count["n"] == 2  # no-password attempt + primary
        passwords_used = [
            c.kwargs.get("password") for c in mock_pikepdf.open.call_args_list
        ]
        assert "legacy-pw" not in passwords_used

    @patch("ccas.decryptor.decrypt.pikepdf")
    async def test_primary_fails_legacy_succeeds(
        self, mock_pikepdf, tmp_path: Path, master_key_manager: MasterKeyManager
    ):
        """Primary fails, legacy_1 succeeds -> decrypted."""
        mock_pikepdf.PasswordError = type("PasswordError", (Exception,), {})
        pdf_path = tmp_path / "encrypted.pdf"
        pdf_path.write_bytes(b"%PDF-1.7 original")
        call_count = {"n": 0}

        def fake_open(path, password=None, **kwargs):
            call_count["n"] += 1
            if call_count["n"] <= 2:  # no-password + primary both fail
                raise mock_pikepdf.PasswordError("bad")
            inner = MagicMock()
            inner.save.side_effect = lambda output: output.write(b"decrypted")
            ctx = MagicMock()
            ctx.__enter__ = MagicMock(return_value=inner)
            ctx.__exit__ = MagicMock(return_value=False)
            return ctx

        mock_pikepdf.open.side_effect = fake_open

        result = await decrypt_pdf_multi(
            pdf_path,
            ("wrong-pw", "correct-legacy"),
            master_key_manager=master_key_manager,
            timeout=60.0,
        )

        assert result == DecryptResult(needed_decryption=True)
        assert call_count["n"] == 3  # no-password + primary + legacy

    @patch("ccas.decryptor.decrypt.pikepdf")
    async def test_all_candidates_fail(self, mock_pikepdf, tmp_path: Path):
        """All passwords fail -> error with candidate count."""
        mock_pikepdf.PasswordError = type("PasswordError", (Exception,), {})
        pdf_path = tmp_path / "encrypted.pdf"
        pdf_path.write_bytes(b"%PDF-1.7 protected source")

        def fake_open(path, password=None, **kwargs):
            raise mock_pikepdf.PasswordError("bad")

        mock_pikepdf.open.side_effect = fake_open

        with pytest.raises(DecryptionError, match=r"tried 3 candidates"):
            await decrypt_pdf_multi(
                pdf_path,
                ("pw1", "pw2", "pw3"),
                master_key_manager=MasterKeyManager(tmp_path / "master.key"),
                timeout=60.0,
            )

    @patch("ccas.decryptor.decrypt.pikepdf")
    async def test_empty_tuple_no_password(self, mock_pikepdf, tmp_path: Path):
        """Empty password tuple -> 'Password not found in settings'."""
        mock_pikepdf.PasswordError = type("PasswordError", (Exception,), {})
        pdf_path = tmp_path / "encrypted.pdf"
        pdf_path.write_bytes(b"%PDF-1.7 protected source")

        def fake_open(path, password=None, **kwargs):
            raise mock_pikepdf.PasswordError("encrypted")

        mock_pikepdf.open.side_effect = fake_open

        with pytest.raises(DecryptionError, match="Password not found in settings"):
            await decrypt_pdf_multi(
                pdf_path,
                (),
                master_key_manager=MasterKeyManager(tmp_path / "master.key"),
                timeout=60.0,
            )
