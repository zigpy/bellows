import io
import logging
import re
import socket
from types import SimpleNamespace

from click.testing import CliRunner
import pytest

from bellows.cli.main import _configure_cli_logging, main


@pytest.mark.parametrize(
    "options,level",
    [
        ([], logging.WARNING),
        (["-v", "debug"], logging.DEBUG),
        (["--verbosity", "INFO"], logging.INFO),
        (["-v", "WARNING"], logging.WARNING),
        (["--verbosity", "ERROR"], logging.ERROR),
        (["-v", "CRITICAL"], logging.CRITICAL),
        (["-v", "WARN"], logging.WARNING),
        (["-v", "NOTSET"], logging.NOTSET),
    ],
)
def test_cli_logging_level(mocker, options, level):
    logger = logging.Logger("bellows_test")
    mocker.patch("bellows.cli.main.ROOT_LOGGER", logger)
    configure_logging = mocker.patch("bellows.cli.main._configure_cli_logging")

    result = CliRunner().invoke(main, [*options, "-d", "test", "info", "--help"])

    assert result.exit_code == 0, result.output
    assert logger.level == level
    configure_logging.assert_called_once_with()


def test_cli_invalid_verbosity(mocker):
    logger = logging.Logger("bellows_test", level=logging.WARNING)
    mocker.patch("bellows.cli.main.ROOT_LOGGER", logger)

    result = CliRunner().invoke(main, ["-v", "invalid", "-d", "test", "info"])

    assert result.exit_code == 2
    assert (
        "Must be CRITICAL, ERROR, WARNING, INFO or DEBUG, not invalid" in result.output
    )
    assert logger.level == logging.WARNING


def test_cli_logging_format_and_handler_reuse(mocker, capsys, monkeypatch):
    monkeypatch.delenv("FORCE_COLOR", raising=False)
    logger = logging.Logger("bellows_test", level=logging.INFO)
    mocker.patch("bellows.cli.main.ROOT_LOGGER", logger)

    _configure_cli_logging()
    handler = logger.handlers[0]
    handler.setLevel(logging.WARNING)
    _configure_cli_logging()
    logger.info("test message")

    assert logger.handlers == [handler]
    output = capsys.readouterr().err
    assert re.fullmatch(
        rf"\d{{4}}-\d{{2}}-\d{{2}} \d{{2}}:\d{{2}}:\d{{2}}\.\d{{3}} "
        rf"{re.escape(socket.gethostname())} bellows_test INFO test message\n",
        output,
    )


def test_cli_logging_colors_debug_level(mocker, monkeypatch):
    monkeypatch.delenv("NO_COLOR", raising=False)
    stream = io.StringIO()
    stream.isatty = lambda: True
    logger = logging.Logger("bellows_test", level=logging.DEBUG)
    logger.addHandler(logging.StreamHandler(stream))
    mocker.patch("bellows.cli.main.ROOT_LOGGER", logger)
    mocker.patch("bellows.cli.main.sys", SimpleNamespace(stderr=stream))

    _configure_cli_logging()
    logger.debug("debug message")

    assert "DEBUG" in stream.getvalue()
    assert "\x1b[" in stream.getvalue()
