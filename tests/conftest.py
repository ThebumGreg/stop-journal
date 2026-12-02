import pytest


@pytest.fixture(autouse=True)
def _fresh_overpass_mirrors():
    """A failed mirror is skipped for 10 minutes (module state): no test sees another test's failures."""
    from app.places import osm
    osm._down_until.clear()
    yield
    osm._down_until.clear()


@pytest.fixture
def jlog(caplog):
    """caplog for the `jobhub` loggers (they don't propagate to the root logger once logs.setup ran)."""
    import logging
    lg = logging.getLogger("jobhub")
    lg.addHandler(caplog.handler)
    caplog.set_level("INFO", logger="jobhub")
    yield caplog
    lg.removeHandler(caplog.handler)
