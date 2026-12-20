"""Radio and news tools: station choice and feed parsing, without network."""

import sys
import types

import pytest


@pytest.fixture
def plugins(monkeypatch):
    class _Logger:
        def bind(self, **kwargs):
            return self

        def __getattr__(self, name):
            return lambda *a, **k: None

    monkeypatch.setitem(sys.modules, "config.logger", types.SimpleNamespace(setup_logging=lambda *a, **k: _Logger()))
    from plugins_func.functions import get_news, play_radio

    return play_radio, get_news


def test_radio_prefers_the_exact_name(plugins):
    play_radio, _ = plugins
    stations = [{"name": "RTL 102.5 Best"}, {"name": "RTL 102.5 "}, {"name": "Radio Zeta"}]
    assert play_radio.pick_station("rtl 102.5", stations)["name"] == "RTL 102.5 "
    assert play_radio.pick_station("radio z", stations)["name"] == "Radio Zeta"
    assert play_radio.pick_station("deejay", stations)["name"] == "RTL 102.5 Best"  # most voted
    assert play_radio.pick_station("deejay", []) is None


def test_news_headlines(plugins):
    _, get_news = plugins
    rss = """<?xml version="1.0"?><rss><channel>
      <item><title>Primo</title><description>&lt;p&gt;Il riassunto&lt;/p&gt;</description></item>
      <item><title>Secondo</title></item></channel></rss>""".encode()
    assert get_news.headlines(rss) == ["- Primo: Il riassunto", "- Secondo"]
