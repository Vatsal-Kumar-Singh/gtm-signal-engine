import pytest

from classifier import config


@pytest.fixture(autouse=True)
def example_profile():
    """Every test starts from the example profile; a test may switch or edit it freely."""
    yield config.use_profile()
    config.use_profile()
