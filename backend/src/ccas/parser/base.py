"""Bank parser 抽象介面。

定義所有 bank parser 必須實作的 can_parse() 與 parse() 方法。
"""

from abc import ABC, abstractmethod
from io import BytesIO
from pathlib import Path

from ccas.errors import ParseError as _CcasParseError
from ccas.parser.pages import StatementPages
from ccas.parser.result import ParseResult, QualityFinding


class InMemoryPdf(BytesIO):
    """PDF byte stream that retains its staged filename for parser diagnostics."""

    name: str

    def __init__(self, content: bytes, name: str) -> None:
        super().__init__(content)
        self.name = name

    def __repr__(self) -> str:
        return self.name

    def __str__(self) -> str:
        return self.name


type PdfInput = Path | InMemoryPdf


class BankParser(ABC):
    """所有 bank parser 的抽象基底類別。

    Attributes:
        bank_code: 此 parser 對應的銀行代碼（如 "CTBC"、"CATHAY"）。
        version: parser 版本號（如 "v1"、"v2"）。
    """

    bank_code: str
    version: str

    @abstractmethod
    def can_parse(self, pages: StatementPages) -> bool:
        """判斷此 parser 是否能辨識並處理指定的 PDF 檔案。

        僅負責格式辨識，不執行完整解析或資料持久化。

        Args:
            pages: 已解密 PDF 的帳單頁面。

        Returns:
            True 表示此 parser 支援該格式。
        """

    @abstractmethod
    def parse(self, pages: StatementPages) -> ParseResult:
        """解析 PDF 並產出結構化帳單與交易資料。

        Args:
            pages: 已解密 PDF 的帳單頁面。

        Returns:
            包含帳單摘要與交易明細的 ParseResult。

        Raises:
            ParseError: 解析過程發生不可恢復的錯誤。
        """

    def quality_checks(self, result: ParseResult) -> tuple[QualityFinding, ...]:
        """Return bank-specific quality findings for a parsed candidate."""
        return ()


class ParseError(_CcasParseError):
    """Parser 解析過程中的錯誤。"""


class DueDateNotFoundError(ParseError):
    """帳單讀不到繳費截止日，且沒有「無需繳款」的完整證據。

    銀行 parser 以型別捕捉此錯誤做後續判斷（例如零結帳單），不比對訊息文字。
    """

    def __init__(self) -> None:
        super().__init__("帳單摘要缺失", reason="找不到繳費截止日")
