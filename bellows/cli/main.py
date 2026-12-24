import logging
import socket
import sys

import click
import colorlog

from . import opts


ROOT_LOGGER = logging.getLogger()


def _configure_cli_logging() -> None:
    """Configure a colored console handler without duplicating it."""
    handler = next(
        (
            handler
            for handler in ROOT_LOGGER.handlers
            if isinstance(handler, logging.StreamHandler)
            and handler.stream is sys.stderr
        ),
        None,
    )
    if handler is None:
        handler = logging.StreamHandler()
        ROOT_LOGGER.addHandler(handler)

    handler.setLevel(logging.NOTSET)
    handler.setFormatter(
        colorlog.ColoredFormatter(
            fmt=(
                "%(green)s%(asctime)s.%(msecs)03d%(reset)s"
                " %(green)s%(hostname)s%(reset)s"
                " %(blue)s%(name)s%(reset)s"
                " %(log_color)s%(levelname)s%(reset)s %(message)s"
            ),
            datefmt="%Y-%m-%d %H:%M:%S",
            defaults={"hostname": socket.gethostname()},
            log_colors={
                "TRACE": "thin_green",
                "DEBUG": "green",
                "INFO": "",
                "WARNING": "yellow",
                "ERROR": "red",
                "CRITICAL": "bold_red",
            },
            stream=handler.stream,
        )
    )


def _set_log_level(ctx, param, value):
    level = getattr(logging, value.upper(), None)
    if not isinstance(level, int):
        raise click.BadParameter(
            f"Must be CRITICAL, ERROR, WARNING, INFO or DEBUG, not {value}"
        )
    ROOT_LOGGER.setLevel(level)


@click.group()
@click.option(
    "--verbosity",
    "-v",
    default="WARNING",
    metavar="LVL",
    expose_value=False,
    help="Either CRITICAL, ERROR, WARNING, INFO or DEBUG",
    is_eager=True,
    callback=_set_log_level,
)
@opts.device
@opts.baudrate
@opts.flow_control
@click.pass_context
def main(ctx, device, baudrate, flow_control):
    ctx.obj = {
        "device": device,
        "baudrate": baudrate,
        "flow_control": flow_control if flow_control != "none" else None,
    }
    _configure_cli_logging()


if __name__ == "__main__":
    main()
