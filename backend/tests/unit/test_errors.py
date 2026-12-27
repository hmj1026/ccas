"""CcasError 例外階層的單元測試。"""

from __future__ import annotations

import pytest

from ccas.errors import (
    CcasError,
    ClassifyError,
    DecryptError,
    IngestError,
    NotifyError,
    ParseError,
)

_SUBCLASSES = (
    (IngestError, "Ingest"),
    (DecryptError, "Decrypt"),
    (ParseError, "Parse"),
    (ClassifyError, "Classify"),
    (NotifyError, "Notify"),
)


def test_ccas_error_base_fields_and_context() -> None:
    assert issubclass(CcasError, Exception)

    default_err = CcasError()
    assert default_err.message == ""
    assert default_err.context == {}

    msg_err = CcasError("something broke")
    assert msg_err.message == "something broke"
    assert str(msg_err) == "something broke"
    assert msg_err.context == {}
    assert isinstance(msg_err.context, dict)

    ctx = {"file": "test.pdf", "bank": "CTBC"}
    ctx_err = CcasError("fail", context=ctx)
    assert ctx_err.context == ctx


def test_subclasses_inherit_and_are_catchable() -> None:
    for cls, _module_name in _SUBCLASSES:
        assert issubclass(cls, CcasError), cls.__name__
        with pytest.raises(CcasError):
            raise cls("desc", reason="reason")
        with pytest.raises(cls):
            raise cls("desc", reason="reason")


def test_message_format_and_context_kwargs() -> None:
    for cls, module_name in _SUBCLASSES:
        err_with_reason = cls("操作失敗", reason="檔案不存在")
        expected_with_reason = f"[{module_name}] 操作失敗: 檔案不存在"
        assert err_with_reason.message == expected_with_reason, cls.__name__
        assert str(err_with_reason) == expected_with_reason, cls.__name__

        err_without_reason = cls("操作失敗")
        expected_without_reason = f"[{module_name}] 操作失敗"
        assert err_without_reason.message == expected_without_reason, cls.__name__

    err = DecryptError("解密失敗", reason="密碼錯誤", file="a.pdf", bank="CTBC")
    assert err.context == {"file": "a.pdf", "bank": "CTBC"}
