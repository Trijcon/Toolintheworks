"""Tests for the tool registry and per-tool concurrency."""

import asyncio

import pytest

from fleet.jobs import JobSpec
from fleet.tools import Tool, ToolRegistry, load_tools
from fleet.worker import WorkerPool


@pytest.fixture
def store(tmp_path):
    from fleet.store import JobStore

    s = JobStore(str(tmp_path / "fleet.db"))
    yield s
    s.close()


def make_store(store):
    return store


def test_tool_requires_name_and_callable_handler():
    with pytest.raises(ValueError):
        Tool(name="", handler=lambda p: None)
    with pytest.raises(ValueError):
        Tool(name="x", handler="not-callable")


def test_tool_registry_register_get_duplicate():
    registry = ToolRegistry()
    registry.register(Tool(name="a", handler=lambda p: 1))
    assert registry.get("a").handler.__call__ is not None
    with pytest.raises(ValueError):
        registry.register(Tool(name="a", handler=lambda p: 2))
    assert registry.names() == ["a"]


def test_registry_handlers_dict_compatible_with_pool():
    registry = ToolRegistry()
    registry.register(Tool(name="a", handler=lambda p: "ok"))
    assert registry.handlers() == {"a": registry.get("a").handler}


def test_load_tools_from_registry_spec(monkeypatch):
    import sys

    registry = ToolRegistry()
    registry.register(Tool(name="t", handler=lambda p: p))
    monkeypatch.setitem(sys.modules, "fake_tools_mod", type(sys)("fake_tools_mod"))
    setattr(sys.modules["fake_tools_mod"], "TOOLS", registry)
    handlers, got = load_tools("fake_tools_mod:TOOLS")
    assert "t" in handlers and got is registry


def test_load_tools_from_plain_dict_spec(monkeypatch):
    import sys

    module = type(sys)("fake_dict_mod")
    module.HANDLERS = {"d": lambda p: 1}
    monkeypatch.setitem(sys.modules, "fake_dict_mod", module)
    handlers, registry = load_tools("fake_dict_mod:HANDLERS")
    assert registry is None and "d" in handlers


def test_validate_payload_returns_error_string():
    tool = Tool(name="x", handler=lambda p: p, validate=lambda p: None if p.get("a") else "missing 'a'")
    assert tool.validate_payload({"a": 1}) is None
    assert tool.validate_payload({}) == "missing 'a'"


def test_validate_exception_becomes_error_string():
    def bad_validate(p):
        raise ValueError("no good")

    tool = Tool(name="x", handler=lambda p: p, validate=bad_validate)
    assert tool.validate_payload({}) == "no good"


# -- per-tool concurrency through the pool ----------------------------------


def test_pool_enforces_per_tool_concurrency(store):
    current = {"n": 0, "max": 0}

    async def tracked(payload):
        current["n"] += 1
        current["max"] = max(current["max"], current["n"])
        await asyncio.sleep(0.05)
        current["n"] -= 1
        return "done"

    tool = Tool(name="limited", handler=tracked, max_concurrency=2)
    registry = ToolRegistry()
    registry.register(tool)

    for n in range(8):
        store.enqueue(JobSpec(kind="limited", payload={"n": n}))
    pool = WorkerPool(store, registry=registry, concurrency=8, backoff_base_s=0)
    counts = asyncio.run(pool.run_until_idle())
    assert counts["done"] == 8
    assert current["max"] <= 2  # never more than 2 concurrent


def test_pool_validates_payload_before_running(store):
    def validate(p):
        return "missing url" if not p.get("url") else None

    registry = ToolRegistry()
    registry.register(Tool(name="v", handler=lambda p: "ran", validate=validate))
    store.enqueue(JobSpec(kind="v", payload={}))  # invalid: no url
    pool = WorkerPool(store, registry=registry, concurrency=1, backoff_base_s=0)
    counts = asyncio.run(pool.run_until_idle())
    assert counts["failed"] == 1
    assert "missing url" in store.get_job(1)["last_error"]


def test_pool_accepts_registry_in_constructor(store):
    registry = ToolRegistry()
    registry.register(Tool(name="a", handler=lambda p: "ok"))
    store.enqueue(JobSpec(kind="a"))
    pool = WorkerPool(store, registry=registry, concurrency=1)
    counts = asyncio.run(pool.run_until_idle())
    assert counts["done"] == 1
