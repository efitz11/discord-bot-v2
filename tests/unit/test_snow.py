from unittest.mock import AsyncMock, MagicMock

import pytest

import cogs.extended as ext


class FakeResp:
    def __init__(self, status=200, json=None, body=b""):
        self.status, self._json, self._body = status, json, body

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False

    async def json(self):
        return self._json

    async def read(self):
        return self._body


class FakeSession:
    """Answers by URL substring; records requested URLs."""
    def __init__(self, routes):
        self.routes, self.urls = routes, []

    def get(self, url, headers=None):
        self.urls.append(url)
        assert headers and headers.get("User-Agent")
        return next(resp for key, resp in self.routes.items() if key in url)


@pytest.fixture
def run_snow():
    async def run(session, location=None):
        bot = MagicMock()
        bot.mlb_client.get_session = AsyncMock(return_value=session)
        cog = ext.ExtendedSlash(bot)
        inter = MagicMock()
        inter.response.defer = AsyncMock()
        inter.followup.send = AsyncMock()
        await cog.snow.callback(cog, inter, location)
        return inter.followup.send.await_args
    return run


def test_short_place_name():
    assert ext.short_place_name("Malone, Franklin County, New York, United States") == "Malone, New York"
    assert ext.short_place_name("Washington, District of Columbia, 20003, United States") == "Washington, District of Columbia"
    assert ext.short_place_name("Denver") == "Denver"


async def test_snow_default_is_dc(run_snow):
    session = FakeSession({"/images/lwx/": FakeResp(body=b"jpg")})
    sent = await run_snow(session)
    assert "LWX" in sent.args[0] and sent.kwargs["file"].fp.getvalue() == b"jpg"
    assert session.urls == [ext.snow_map_url("lwx")]


async def test_snow_location_finds_office(run_snow):
    session = FakeSession({
        "nominatim": FakeResp(json=[{"lat": "44.85", "lon": "-74.29",
                                     "display_name": "Malone, Franklin County, New York, United States"}]),
        "api.weather.gov/points/44.8500,-74.2900": FakeResp(json={"properties": {"gridId": "BTV"}}),
        "/images/btv/": FakeResp(body=b"jpg"),
    })
    sent = await run_snow(session, "malone ny")
    assert "BTV" in sent.args[0] and "Malone, New York" in sent.args[0]
    assert "countrycodes=us" in session.urls[0]


async def test_snow_no_map_or_no_match(run_snow):
    session = FakeSession({
        "nominatim": FakeResp(json=[{"lat": "25.76", "lon": "-80.19", "display_name": "Miami, Florida"}]),
        "api.weather.gov": FakeResp(json={"properties": {"gridId": "MFL"}}),
        "/images/mfl/": FakeResp(status=404),
    })
    sent = await run_snow(session, "miami")
    assert "doesn't have a snow map" in sent.args[0] and "file" not in sent.kwargs

    sent = await run_snow(FakeSession({"nominatim": FakeResp(json=[])}), "zzqq")
    assert "Could not find" in sent.args[0]
