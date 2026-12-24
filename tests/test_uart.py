async def test_isolated_gateway_cancelled_request_race():
    """Reply or shutdown arriving on the same tick as cancellation does not crash."""
    loop = asyncio.get_running_loop()
    gw = uart.IsolatedGateway(MagicMock())
    gw._loop = loop
    gw._connected = loop.create_future()
    gw._connected.set_result(None)
    gw._writer = MagicMock()

    # Pre-cancelled futures in _requests for Done, Failed, and worker-exit cleanup
    cancelled_done = loop.create_future()
    cancelled_done.cancel()
    cancelled_failed = loop.create_future()
    cancelled_failed.cancel()
    cancelled_shutdown = loop.create_future()
    cancelled_shutdown.cancel()

    gw._requests[1] = cancelled_done
    gw._requests[2] = cancelled_failed
    gw._requests[3] = cancelled_shutdown

    reader = asyncio.StreamReader()
    for msg in (
        uart.Done(id=1, result=None),
        uart.Failed(id=2, exc=RuntimeError("boom")),
    ):
        payload = pickle.dumps(msg)
        reader.feed_data(struct.pack("<I", len(payload)) + payload)
    reader.feed_eof()

    await gw._read_messages(reader)
    assert gw._requests == {}

    # Cancellation after _read_messages already popped the request ID raises CancelledError, not KeyError
    gw2 = uart.IsolatedGateway(MagicMock())
    gw2._loop = loop
    gw2._writer = MagicMock()
    req_task = asyncio.create_task(gw2.send_data(b"hi"))
    await asyncio.sleep(0)
    gw2._requests.clear()
    req_task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await req_task
