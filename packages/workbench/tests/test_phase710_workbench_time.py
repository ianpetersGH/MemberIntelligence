import pytest

from mip_contracts.config import AppConfig
from mip_contracts.testing import InMemoryStore
from mip_workbench import WorkbenchSettings, create_app


class Service:
    store = object()
    config = AppConfig()


def test_workbench_cursor_rejects_naive_datetimes_with_400() -> None:
    app = create_app(
        service=Service(),
        reader=InMemoryStore(),
        settings=WorkbenchSettings(auth_token="test-token"),
    )
    with pytest.raises(ValueError, match="timezone-aware"):
        app._history_data({"cursor": ["2026-08-04T12:00:00|run-naive"]})
