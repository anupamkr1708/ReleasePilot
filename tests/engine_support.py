import asyncio

from releasepilot.engine.service import Service
from targets.harness import target

from .fake_browser import FakeBrowser


def service(tmp_path, running, app, **kw):
    browser = FakeBrowser(app, **kw)
    return Service(tmp_path / "engine-state", browser=browser, environ=running.environ), browser


def run(coroutine):
    return asyncio.run(coroutine)


__all__ = ["run", "service", "target"]
