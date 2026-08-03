"""Config loading and validation.

The YAML file holds tunables only. Hard risk limits are clamped in
:mod:`tradify.risk` regardless of what the file says.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, Optional

import yaml


class ConfigError(Exception):
    pass


@dataclass(frozen=True)
class ExchangeConfig:
    id: str
    symbol: str
    tick_size: Optional[float]
    expected_taker_fee: float
    use_websocket: bool
    rest_poll_interval_s: float


@dataclass(frozen=True)
class SizingConfig:
    position_notional_usd: float
    min_target_ticks: int


@dataclass(frozen=True)
class StrategyConfig:
    vwap_window_s: float
    entry_offset_ticks: int
    requote_threshold_ticks: float
    target_usd: float
    stop_multiple: float
    breakeven_trigger_frac: float
    breakeven_covers_fees: bool
    entry_order_ttl_s: float
    max_spread_ticks: float
    direction: str = "both"  # "long" | "short" | "both"


@dataclass(frozen=True)
class VolatilityConfig:
    sample_interval_s: float
    window_s: float
    min_bps: float
    max_bps: float


@dataclass(frozen=True)
class PaperConfig:
    enabled: bool
    starting_equity_usd: float
    taker_slippage_ticks: int
    require_trade_through: bool


@dataclass(frozen=True)
class RiskConfigInput:
    """Raw values from config.yaml; clamped by tradify.risk.RiskLimits."""

    max_daily_loss_usd: float
    consecutive_stops_pause: int
    cooldown_minutes: float


@dataclass(frozen=True)
class StorageConfig:
    db_path: str
    log_dir: str


@dataclass(frozen=True)
class RuntimeConfig:
    loop_interval_s: float
    max_consecutive_api_errors: int
    max_order_requests_per_second: float


@dataclass(frozen=True)
class Config:
    exchange: ExchangeConfig
    sizing: SizingConfig
    strategy: StrategyConfig
    volatility: VolatilityConfig
    paper: PaperConfig
    risk: RiskConfigInput
    storage: StorageConfig
    runtime: RuntimeConfig


def _require(section: Dict[str, Any], key: str, path: str) -> Any:
    if key not in section:
        raise ConfigError(f"missing config key: {path}.{key}")
    return section[key]


def _positive(value: float, path: str) -> float:
    if not isinstance(value, (int, float)) or value <= 0:
        raise ConfigError(f"{path} must be a positive number, got {value!r}")
    return float(value)


def _one_of(value: str, allowed: tuple, path: str) -> str:
    if value not in allowed:
        raise ConfigError(f"{path} must be one of {allowed}, got {value!r}")
    return value


def load_config(path: str | Path = "config.yaml") -> Config:
    path = Path(path)
    if not path.exists():
        raise ConfigError(f"config file not found: {path}")
    with open(path, "r", encoding="utf-8") as f:
        raw = yaml.safe_load(f) or {}

    def section(name: str) -> Dict[str, Any]:
        sec = raw.get(name)
        if not isinstance(sec, dict):
            raise ConfigError(f"missing or invalid config section: {name}")
        return sec

    ex = section("exchange")
    sz = section("sizing")
    st = section("strategy")
    vol = section("volatility")
    pp = section("paper")
    rk = section("risk")
    sg = section("storage")
    rt = section("runtime")

    cfg = Config(
        exchange=ExchangeConfig(
            id=str(_require(ex, "id", "exchange")),
            symbol=str(_require(ex, "symbol", "exchange")),
            tick_size=(None if ex.get("tick_size") in (None, "null") else _positive(ex["tick_size"], "exchange.tick_size")),
            expected_taker_fee=float(_require(ex, "expected_taker_fee", "exchange")),
            use_websocket=bool(ex.get("use_websocket", True)),
            rest_poll_interval_s=_positive(ex.get("rest_poll_interval_s", 0.25), "exchange.rest_poll_interval_s"),
        ),
        sizing=SizingConfig(
            position_notional_usd=_positive(_require(sz, "position_notional_usd", "sizing"), "sizing.position_notional_usd"),
            min_target_ticks=int(_require(sz, "min_target_ticks", "sizing")),
        ),
        strategy=StrategyConfig(
            vwap_window_s=_positive(_require(st, "vwap_window_s", "strategy"), "strategy.vwap_window_s"),
            entry_offset_ticks=int(_require(st, "entry_offset_ticks", "strategy")),
            requote_threshold_ticks=_positive(_require(st, "requote_threshold_ticks", "strategy"), "strategy.requote_threshold_ticks"),
            target_usd=_positive(_require(st, "target_usd", "strategy"), "strategy.target_usd"),
            stop_multiple=_positive(_require(st, "stop_multiple", "strategy"), "strategy.stop_multiple"),
            breakeven_trigger_frac=_positive(_require(st, "breakeven_trigger_frac", "strategy"), "strategy.breakeven_trigger_frac"),
            breakeven_covers_fees=bool(st.get("breakeven_covers_fees", True)),
            entry_order_ttl_s=_positive(st.get("entry_order_ttl_s", 30.0), "strategy.entry_order_ttl_s"),
            max_spread_ticks=_positive(_require(st, "max_spread_ticks", "strategy"), "strategy.max_spread_ticks"),
            direction=_one_of(str(st.get("direction", "both")).lower(), ("long", "short", "both"), "strategy.direction"),
        ),
        volatility=VolatilityConfig(
            sample_interval_s=_positive(vol.get("sample_interval_s", 1.0), "volatility.sample_interval_s"),
            window_s=_positive(vol.get("window_s", 60.0), "volatility.window_s"),
            min_bps=float(_require(vol, "min_bps", "volatility")),
            max_bps=_positive(_require(vol, "max_bps", "volatility"), "volatility.max_bps"),
        ),
        paper=PaperConfig(
            enabled=bool(pp.get("enabled", True)),
            starting_equity_usd=_positive(pp.get("starting_equity_usd", 10000.0), "paper.starting_equity_usd"),
            taker_slippage_ticks=int(pp.get("taker_slippage_ticks", 1)),
            require_trade_through=bool(pp.get("require_trade_through", True)),
        ),
        risk=RiskConfigInput(
            max_daily_loss_usd=_positive(_require(rk, "max_daily_loss_usd", "risk"), "risk.max_daily_loss_usd"),
            consecutive_stops_pause=int(_require(rk, "consecutive_stops_pause", "risk")),
            cooldown_minutes=float(_require(rk, "cooldown_minutes", "risk")),
        ),
        storage=StorageConfig(
            db_path=str(sg.get("db_path", "data/tradify.db")),
            log_dir=str(sg.get("log_dir", "logs")),
        ),
        runtime=RuntimeConfig(
            loop_interval_s=_positive(rt.get("loop_interval_s", 0.1), "runtime.loop_interval_s"),
            max_consecutive_api_errors=int(rt.get("max_consecutive_api_errors", 5)),
            max_order_requests_per_second=_positive(rt.get("max_order_requests_per_second", 20), "runtime.max_order_requests_per_second"),
        ),
    )

    if cfg.volatility.min_bps < 0:
        raise ConfigError("volatility.min_bps must be >= 0")
    if cfg.volatility.max_bps <= cfg.volatility.min_bps:
        raise ConfigError("volatility.max_bps must be > volatility.min_bps")
    if not (0 < cfg.strategy.breakeven_trigger_frac < 1):
        raise ConfigError("strategy.breakeven_trigger_frac must be in (0, 1)")
    if cfg.strategy.stop_multiple < 1.0:
        raise ConfigError("strategy.stop_multiple must be >= 1.0")
    if cfg.exchange.id != "mexc":
        raise ConfigError(
            f"exchange.id must be 'mexc' (spot); got {cfg.exchange.id!r}. "
            "The strategy's economics depend on MEXC's 0% spot maker fee."
        )
    if "/" not in cfg.exchange.symbol:
        raise ConfigError("exchange.symbol must be a spot symbol like BTC/USDT")
    if ":" in cfg.exchange.symbol:
        raise ConfigError(
            "exchange.symbol looks like a swap/futures symbol; spot only. "
            "MEXC futures fees kill this strategy."
        )
    return cfg


def api_credentials() -> tuple[Optional[str], Optional[str]]:
    """API creds come from the environment only, never from config.yaml."""
    return os.environ.get("MEXC_API_KEY"), os.environ.get("MEXC_API_SECRET")
