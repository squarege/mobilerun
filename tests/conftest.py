import pytest


@pytest.fixture(autouse=True)
def no_real_phone(monkeypatch):
    """A phone that is plugged in may be in the middle of a real run, so no test may reach one."""

    async def refuse(self):
        raise ConnectionError("tests must not reach a real phone")

    monkeypatch.setattr("async_adbutils._adb.AdbConnection._safe_connect", refuse)
