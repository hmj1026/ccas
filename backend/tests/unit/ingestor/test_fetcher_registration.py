"""Production registry isolation."""


def test_each_registry_has_its_own_fubon_fetcher() -> None:
    from ccas.ingestor.fetcher import build_fetcher_registry

    first = build_fetcher_registry()
    second = build_fetcher_registry()
    first.clear()
    assert first.get("FUBON") is None
    assert second.get("FUBON") is not None
