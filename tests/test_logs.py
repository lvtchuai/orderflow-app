import json
import logging

import pytest

from orderflow.logs import setup_logging


@pytest.fixture
def restore_logging():
    """setup_logging replaces the root handlers; put them back for other tests."""
    root = logging.getLogger()
    handlers, level = root.handlers[:], root.level
    yield
    root.handlers, root.level = handlers, level


def test_uvicorn_access_log_stays_off(restore_logging):
    # What Uvicorn does at startup when run with --no-access-log.
    access_logger = logging.getLogger("uvicorn.access")
    access_logger.handlers = []
    access_logger.propagate = False

    setup_logging("api", "test", "INFO")

    # Uvicorn writes an access line for every request, probes included, when
    # this is true.
    assert not access_logger.hasHandlers()


def test_uvicorn_access_log_is_switched_off_even_without_the_flag(restore_logging):
    # What Uvicorn does at startup by default: its own handler on the logger.
    access_logger = logging.getLogger("uvicorn.access")
    access_logger.handlers = [logging.StreamHandler()]
    access_logger.propagate = False

    setup_logging("api", "test", "INFO")

    assert not access_logger.hasHandlers()


def test_uvicorn_errors_are_written_as_json(restore_logging, capsys):
    setup_logging("api", "test", "INFO")

    logging.getLogger("uvicorn.error").error("boom")

    entry = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert entry["logger"] == "uvicorn.error"
    assert entry["msg"] == "boom"
    assert entry["service"] == "api"
