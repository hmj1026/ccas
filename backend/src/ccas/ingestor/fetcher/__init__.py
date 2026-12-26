"""BankFetcher 框架與正式環境的 fetcher 組裝。"""

from ccas.ingestor.fetcher.banks.fubon import FubonFetcher
from ccas.ingestor.fetcher.registry import _FetcherRegistry


def build_fetcher_registry() -> _FetcherRegistry:
    """Create an independent registry for one ingestion run."""
    registry = _FetcherRegistry()
    registry.register(FubonFetcher())
    return registry
