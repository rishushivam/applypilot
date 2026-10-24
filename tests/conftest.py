from collections.abc import Iterator

import pytest
import structlog


@pytest.fixture(autouse=True)
def _reset_structlog() -> Iterator[None]:
    """configure_logging() is global; never let one test's stream leak into the next."""
    structlog.reset_defaults()
    yield
    structlog.reset_defaults()
