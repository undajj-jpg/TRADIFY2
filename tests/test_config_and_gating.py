"""Config validation and the live-mode double-opt-in gate."""

import pytest

from tradify.config import ConfigError, load_config
from tradify.run import resolve_mode


@pytest.fixture
def base_config():
    return load_config("config.yaml")


class TestConfig:
    def test_repo_config_loads(self, base_config):
        cfg = base_config
        assert cfg.exchange.id == "mexc"
        assert cfg.exchange.symbol == "BTC/USDT"
        assert cfg.paper.enabled is True

    def test_missing_file(self):
        with pytest.raises(ConfigError, match="not found"):
            load_config("no-such.yaml")

    def test_futures_symbol_rejected(self, tmp_path):
        text = open("config.yaml").read().replace("symbol: BTC/USDT", "symbol: BTC/USDT:USDT")
        p = tmp_path / "c.yaml"
        p.write_text(text)
        with pytest.raises(ConfigError, match="spot only"):
            load_config(p)

    def test_non_mexc_exchange_rejected(self, tmp_path):
        text = open("config.yaml").read().replace("id: mexc", "id: binance")
        p = tmp_path / "c.yaml"
        p.write_text(text)
        with pytest.raises(ConfigError, match="maker fee"):
            load_config(p)

    def test_vol_band_must_be_ordered(self, tmp_path):
        text = open("config.yaml").read().replace("max_bps: 25.0", "max_bps: 2.0")
        p = tmp_path / "c.yaml"
        p.write_text(text)
        with pytest.raises(ConfigError, match="max_bps"):
            load_config(p)


class TestLiveGating:
    def test_default_is_paper(self, monkeypatch):
        monkeypatch.setenv("TRADIFY_LIVE_CONFIRM", "YES")
        assert resolve_mode(live_flag=False) is False  # env alone never enables

    def test_flag_without_env_refuses(self, monkeypatch):
        monkeypatch.delenv("TRADIFY_LIVE_CONFIRM", raising=False)
        with pytest.raises(SystemExit) as exc:
            resolve_mode(live_flag=True)
        assert exc.value.code == 2

    def test_wrong_env_value_refuses(self, monkeypatch):
        monkeypatch.setenv("TRADIFY_LIVE_CONFIRM", "yes")  # case-sensitive
        with pytest.raises(SystemExit):
            resolve_mode(live_flag=True)

    def test_flag_plus_env_enables(self, monkeypatch):
        monkeypatch.setenv("TRADIFY_LIVE_CONFIRM", "YES")
        assert resolve_mode(live_flag=True) is True
