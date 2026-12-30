import asyncio
import contextlib
import logging
import time

import click

from . import util
from .main import main

LOGGER = logging.getLogger(__name__)


@main.command()
@click.option(
    "-c", "--channel", type=click.IntRange(11, 26), metavar="CHANNEL", required=True
)
@click.option(
    "-p", "--power", type=click.IntRange(-100, 20), metavar="POWER", required=True
)
@click.pass_context
def stream(ctx, channel, power):
    """Transmit random stream of characters on CHANNEL with POWER (in dBm)."""
    with contextlib.suppress(KeyboardInterrupt):
        asyncio.run(_stream(ctx, channel, power))


async def _stream(ctx, channel, power):
    s = await util.setup(ctx.obj["device"], ctx.obj["baudrate"])
    try:
        v = await s.mfglibStart(False)
        util.check(v[0], "Unable to start mfglib")

        v = await s.mfglibSetChannel(channel)
        util.check(v[0], "Unable to set channel")

        v = await s.mfglibSetPower(0, power)
        util.check(v[0], "Unable to set power")

        v = await s.mfglibStartStream()
        util.check(v[0], "Unable to start stream")
        click.echo("Started transmitting random stream of characters", err=True)
        start_time = time.time()
        try:
            while True:
                await asyncio.sleep(3600)
        except asyncio.CancelledError:
            # Ctrl-C: report the duration before the cleanup below, which takes time and
            # may fail
            duration = time.time() - start_time
            click.echo(
                "\nStreamed on channel %d for %0.2fs" % (channel, duration), err=True
            )
            raise
    finally:
        # Under `asyncio.run`, Ctrl-C cancels this task, so the cleanup runs here, in
        # the loop, before `asyncio.run` re-raises `KeyboardInterrupt`. Each step runs
        # even if an earlier one fails: until `disconnect()`, the serial worker thread
        # keeps the process from exiting
        try:
            try:
                await s.mfglibStopStream()
            finally:
                await s.mfglibEnd()
        finally:
            await s.disconnect()
