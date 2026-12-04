"""Local handlers used by the worker CLI integration test."""

import asyncio


async def test_echo(payload):
    return {"echo": payload}


async def test_fail_once(payload):
    return 1 / 0  # always raises -> retries -> exhausted


HANDLERS = {
    "test.echo": test_echo,
    "test.fail_once": test_fail_once,
}
