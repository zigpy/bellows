import asyncio
from asyncio import timeout as asyncio_timeout
import inspect
import threading
import time
from unittest import mock

import pytest

from bellows.thread import EventLoopThread, ThreadsafeProxy


async def test_thread_start(monkeypatch):
    current_loop = asyncio.get_event_loop()
    loopmock = mock.MagicMock()

    monkeypatch.setattr(asyncio, "new_event_loop", lambda: loopmock)
    monkeypatch.setattr(asyncio, "set_event_loop", lambda loop: None)

    def mockrun(task):
        future = asyncio.run_coroutine_threadsafe(task, loop=current_loop)
        return future.result(1)

    loopmock.run_until_complete.side_effect = mockrun
    thread = EventLoopThread()
    thread_complete = await thread.start()
    await thread_complete

    assert loopmock.run_until_complete.call_count == 1
    assert loopmock.run_forever.call_count == 1
    assert loopmock.close.call_count == 1


async def test_thread_clears_loop_before_closing(monkeypatch):
    """`self.loop` is cleared before the loop is closed, so it never names a closed loop."""
    thread = EventLoopThread()
    real_new_event_loop = asyncio.new_event_loop
    loop_at_close = mock.sentinel.close_not_called

    def new_event_loop():
        loop = real_new_event_loop()
        real_close = loop.close

        def close():
            nonlocal loop_at_close
            loop_at_close = thread.loop
            real_close()

        loop.close = close
        return loop

    monkeypatch.setattr(asyncio, "new_event_loop", new_event_loop)

    thread_complete = await thread.start()
    thread.force_stop()
    async with asyncio_timeout(1):
        await thread_complete

    assert loop_at_close is None
    assert thread.loop is None

    [t.join(1) for t in threading.enumerate() if "bellows" in t.name]


class ExceptionCollector:
    def __init__(self):
        self.exceptions = []

    def __call__(self, thread_loop, context):
        exc = context.get("exception") or Exception(context["message"])
        self.exceptions.append(exc)


@pytest.fixture
async def thread():
    thread = EventLoopThread()
    await thread.start()
    thread.loop.call_soon_threadsafe(
        thread.loop.set_exception_handler, ExceptionCollector()
    )
    yield thread
    thread.force_stop()
    if thread.thread_complete is not None:
        async with asyncio_timeout(1):
            await thread.thread_complete
    [t.join(1) for t in threading.enumerate() if "bellows" in t.name]
    threads = [t for t in threading.enumerate() if "bellows" in t.name]
    assert len(threads) == 0


async def yield_other_thread(thread):
    await thread.run_coroutine_threadsafe(asyncio.sleep(0))

    exception_collector = thread.loop.get_exception_handler()
    if exception_collector.exceptions:
        raise exception_collector.exceptions[0]


async def test_thread_loop(thread):
    async def test_coroutine():
        return mock.sentinel.result

    future = asyncio.run_coroutine_threadsafe(test_coroutine(), loop=thread.loop)
    result = await asyncio.wrap_future(future, loop=asyncio.get_event_loop())
    assert result is mock.sentinel.result


async def test_thread_double_start(thread):
    previous_loop = thread.loop
    await thread.start()
    threads = [t for t in threading.enumerate() if "bellows" in t.name]
    assert len(threads) == 1
    assert thread.loop is previous_loop


async def test_thread_already_stopped(thread):
    thread.force_stop()
    thread.force_stop()


async def test_thread_run_coroutine_threadsafe(thread):
    inner_loop = None

    async def test_coroutine():
        nonlocal inner_loop
        inner_loop = asyncio.get_event_loop()
        return mock.sentinel.result

    result = await thread.run_coroutine_threadsafe(test_coroutine())
    assert result is mock.sentinel.result
    assert inner_loop is thread.loop


async def test_proxy_callback(thread):
    obj = mock.MagicMock()
    proxy = ThreadsafeProxy(obj, thread.loop)
    obj.test.return_value = None
    proxy.test()
    await yield_other_thread(thread)
    assert obj.test.call_count == 1


async def test_proxy_async(thread):
    obj = mock.MagicMock()
    proxy = ThreadsafeProxy(obj, thread.loop)
    call_count = 0

    async def magic():
        nonlocal thread, call_count
        assert asyncio.get_event_loop() == thread.loop
        call_count += 1
        return mock.sentinel.result

    obj.test = magic
    result = await proxy.test()

    assert call_count == 1
    assert result == mock.sentinel.result


async def test_proxy_bad_function(thread):
    obj = mock.MagicMock()
    proxy = ThreadsafeProxy(obj, thread.loop)
    obj.test.return_value = mock.sentinel.value

    with pytest.raises(TypeError):
        proxy.test()
        await yield_other_thread(thread)


async def test_proxy_not_function():
    loop = asyncio.get_event_loop()
    obj = mock.MagicMock()
    proxy = ThreadsafeProxy(obj, loop)
    obj.test = mock.sentinel.value
    with pytest.raises(TypeError):
        proxy.test


async def test_proxy_no_thread():
    loop = asyncio.get_event_loop()
    obj = mock.MagicMock()
    proxy = ThreadsafeProxy(obj, loop)
    proxy.test()
    assert obj.test.call_count == 1


async def test_proxy_loop_closed():
    loop = asyncio.new_event_loop()
    obj = mock.MagicMock()
    proxy = ThreadsafeProxy(obj, loop)
    loop.close()
    proxy.test()
    assert obj.test.call_count == 0


async def test_proxy_loop_closed_async():
    """An async call through a proxy to a closed loop raises, it does not succeed."""
    loop = asyncio.new_event_loop()
    obj = mock.MagicMock()
    call_count = 0

    async def magic():
        nonlocal call_count
        call_count += 1

    obj.test = magic
    proxy = ThreadsafeProxy(obj, loop)
    loop.close()

    with pytest.raises(ConnectionResetError):
        await proxy.test()
    assert call_count == 0


@pytest.mark.filterwarnings("error::RuntimeWarning")
async def test_proxy_loop_closed_during_async_dispatch(caplog):
    """The loop closing between the `is_closed()` check and dispatch is handled."""
    loop = asyncio.new_event_loop()
    try:
        obj = mock.MagicMock()

        async def magic():
            pass

        obj.test = magic
        proxy = ThreadsafeProxy(obj, loop)
        loop.call_soon_threadsafe = mock.Mock(
            side_effect=RuntimeError("Event loop is closed")
        )

        with mock.patch(
            "bellows.thread.asyncio.run_coroutine_threadsafe",
            wraps=asyncio.run_coroutine_threadsafe,
        ) as run_mock:
            with pytest.raises(ConnectionResetError):
                await proxy.test()

        # Closed without having run
        coro = run_mock.mock_calls[0].args[0]
        assert inspect.getcoroutinestate(coro) == inspect.CORO_CLOSED
        assert "Attempted to use a closed event loop" in caplog.text
    finally:
        loop.close()


async def test_proxy_loop_closed_during_sync_dispatch(caplog):
    """The loop closing between the `is_closed()` check and dispatch is handled."""
    loop = asyncio.new_event_loop()
    try:
        obj = mock.MagicMock()
        obj.test.return_value = None
        proxy = ThreadsafeProxy(obj, loop)
        loop.call_soon_threadsafe = mock.Mock(
            side_effect=RuntimeError("Event loop is closed")
        )

        proxy.test()

        assert obj.test.call_count == 0
        assert "Attempted to use a closed event loop" in caplog.text
    finally:
        loop.close()


@pytest.mark.filterwarnings("error::RuntimeWarning")
async def test_thread_run_coroutine_threadsafe_loop_not_running():
    """A `RuntimeError` (not `AttributeError`) is raised when the loop is gone."""
    thread = EventLoopThread()
    assert thread.loop is None

    coro = asyncio.sleep(0)
    with pytest.raises(RuntimeError):
        thread.run_coroutine_threadsafe(coro)

    # The coroutine is closed internally: no "never awaited" RuntimeWarning
    assert inspect.getcoroutinestate(coro) == inspect.CORO_CLOSED


@pytest.mark.filterwarnings("error::RuntimeWarning")
async def test_thread_run_coroutine_threadsafe_loop_closed_mid_dispatch():
    """The coroutine is closed when the loop closes between snapshot and dispatch."""
    thread = EventLoopThread()
    thread.loop = asyncio.new_event_loop()
    try:
        thread.loop.call_soon_threadsafe = mock.Mock(
            side_effect=RuntimeError("Event loop is closed")
        )

        coro = asyncio.sleep(0)
        with pytest.raises(RuntimeError):
            thread.run_coroutine_threadsafe(coro)

        assert inspect.getcoroutinestate(coro) == inspect.CORO_CLOSED
    finally:
        thread.loop.close()


async def test_thread_task_cancellation_after_stop(thread):
    loop = asyncio.get_event_loop()
    obj = mock.MagicMock()

    async def wait_forever():
        return await thread.loop.create_future()

    obj.wait_forever = wait_forever

    # Stop the thread while we're waiting
    loop.call_later(0.1, thread.force_stop)

    proxy = ThreadsafeProxy(obj, thread.loop)

    # The cancellation should propagate to the outer event loop
    with pytest.raises(asyncio.CancelledError):
        # This will stall forever without the patch
        async with asyncio_timeout(1):
            await proxy.wait_forever()


@pytest.mark.filterwarnings("error::RuntimeWarning")
async def test_proxy_loop_stopping_async(thread, caplog):
    """An async call dispatched after `force_stop()` raises instead of hanging."""
    obj = mock.MagicMock()
    call_count = 0
    worker_loop = thread.loop

    async def magic():
        nonlocal call_count
        call_count += 1
        # This never finishes by itself: were it accepted, the loop would stop with the
        # task still pending, and closing would drop it
        await worker_loop.create_future()

    obj.test = magic
    proxy = ThreadsafeProxy(obj, worker_loop, thread)

    # Wedge the worker thread so the stop cannot complete while we dispatch: the loop is
    # then reliably in the window this pins, stopping but not yet closed
    worker_loop.call_soon_threadsafe(lambda: time.sleep(0.5))
    thread.force_stop()

    async with asyncio_timeout(1):
        # `run_coroutine_threadsafe()` accepts work for a stopping loop without raising,
        # so without the patch this awaits a future that is never resolved
        with pytest.raises(ConnectionResetError):
            await proxy.test()

    assert call_count == 0
    assert "Attempted to use an event loop that is shutting down" in caplog.text


@pytest.mark.parametrize("through_proxy", [True, False])
async def test_force_stop_during_dispatch(thread, through_proxy):
    """A stop requested while a call is being dispatched does not strand the call."""
    worker_loop = thread.loop
    main_thread = threading.current_thread()
    call_soon_threadsafe = worker_loop.call_soon_threadsafe
    stopper = threading.Thread(target=thread.force_stop)

    async def magic():
        return mock.sentinel.result

    def stop_before_dispatch(*args, **kwargs):
        if threading.current_thread() is main_thread:
            # We were let through but have not handed over our work yet. The stop has to
            # wait for us: without the lock, the loop would be gone after this.
            stopper.start()
            stopper.join(0.2)
            assert not thread.stopping

        return call_soon_threadsafe(*args, **kwargs)

    obj = mock.MagicMock()
    obj.test = magic
    proxy = ThreadsafeProxy(obj, worker_loop, thread)

    with mock.patch.object(worker_loop, "call_soon_threadsafe", stop_before_dispatch):
        if through_proxy:
            future = proxy.test()
        else:
            future = thread.run_coroutine_threadsafe(magic())

    async with asyncio_timeout(1):
        assert await future is mock.sentinel.result
        await thread.thread_complete

    stopper.join(1)
    assert thread.stopping


async def test_proxy_loop_stopping_sync(caplog):
    """A sync call dispatched to a stopping loop is dropped, not silently queued."""
    loop = asyncio.new_event_loop()
    try:
        thread = EventLoopThread()
        thread.loop = loop
        thread.stopping = True

        obj = mock.MagicMock()
        obj.test.return_value = None
        proxy = ThreadsafeProxy(obj, loop, thread)

        proxy.test()

        assert obj.test.call_count == 0
        assert "Attempted to use an event loop that is shutting down" in caplog.text
    finally:
        loop.close()


async def test_proxy_loop_replaced():
    """A proxy to a thread's previous loop is refused, even once the thread restarted."""
    loop = asyncio.new_event_loop()
    try:
        # The thread let go of the loop but did not close it yet, and `start()` already
        # cleared `stopping`
        thread = EventLoopThread()
        assert thread.loop is None
        assert not thread.stopping

        obj = mock.MagicMock()
        obj.test = mock.AsyncMock()
        proxy = ThreadsafeProxy(obj, loop, thread)

        async with asyncio_timeout(1):
            with pytest.raises(ConnectionResetError):
                await proxy.test()

        assert obj.test.call_count == 0
    finally:
        loop.close()


async def test_proxy_stopping_ignored_without_thread(thread):
    """A proxy with no `EventLoopThread` behaves exactly as before."""
    obj = mock.MagicMock()
    obj.test.return_value = None
    proxy = ThreadsafeProxy(obj, thread.loop)

    # A proxy that was not given the thread has no way to see this, and must not guess
    thread.stopping = True
    proxy.test()
    thread.stopping = False

    await yield_other_thread(thread)

    assert obj.test.call_count == 1


@pytest.mark.filterwarnings("error::RuntimeWarning")
async def test_thread_run_coroutine_threadsafe_stopping():
    """Handing a coroutine to a stopping loop raises instead of hanging."""
    thread = EventLoopThread()
    thread.loop = asyncio.new_event_loop()
    try:
        thread.force_stop()
        assert thread.stopping
        assert not thread.loop.is_closed()

        coro = asyncio.sleep(0)
        with pytest.raises(RuntimeError):
            thread.run_coroutine_threadsafe(coro)

        # The coroutine is closed internally: no "never awaited" RuntimeWarning
        assert inspect.getcoroutinestate(coro) == inspect.CORO_CLOSED
    finally:
        thread.loop.close()


async def test_thread_start_clears_stopping():
    """A restarted thread is usable again: `start()` clears the stopping flag."""
    thread = EventLoopThread()
    thread_complete = await thread.start()
    thread.force_stop()
    assert thread.stopping

    async with asyncio_timeout(1):
        await thread_complete

    await thread.start()
    try:
        assert not thread.stopping
        result = await thread.run_coroutine_threadsafe(
            asyncio.sleep(0, mock.sentinel.result)
        )
        assert result is mock.sentinel.result
    finally:
        thread.force_stop()

    async with asyncio_timeout(1):
        await thread.thread_complete
    [t.join(1) for t in threading.enumerate() if "bellows" in t.name]
    assert [t for t in threading.enumerate() if "bellows" in t.name] == []
