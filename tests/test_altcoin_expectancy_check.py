import json

import pytest

from backend.app.research.check_altcoin_expectancy import (
    DATA,
    HISTORY,
    OUTPUT,
    RULES,
    evaluation_indices,
    load_universe,
)


def test_archived_six_symbol_universe_and_exact_utc_window():
    bars, digest = load_universe(DATA)
    assert list(bars) == ["BNBUSDT", "SOLUSDT", "XRPUSDT", "ADAUSDT", "DOGEUSDT", "LINKUSDT"]
    assert all(len(series) == 92 * 24 for series in bars.values())
    indices = evaluation_indices(bars)
    assert len(indices) == 61 * 24 and indices[0][1] >= HISTORY
    assert digest == json.loads(OUTPUT.read_text(encoding="utf-8"))["data_manifest_sha256"]
    with pytest.raises(ValueError, match="one UTC grid"):
        evaluation_indices({**bars, "DOGEUSDT": bars["DOGEUSDT"][1:]})


def test_altcoin_account_equity_and_costs_reconcile_to_fills_and_residual():
    report = json.loads(OUTPUT.read_text(encoding="utf-8"))
    assert set(report["universe"]) == set(RULES)
    assert report["prospective_evidence"] is False
    for scenario in report["scenarios"].values():
        assert sum(x["online_candidates"] for x in scenario["by_symbol"].values()) == scenario["candidates"]
        for portfolio in scenario["portfolios"].values():
            closed = [f["position_pnl"] for f in portfolio["fills"] if f["position_pnl"] is not None]
            residual = portfolio["open_position"]
            equity = portfolio["ending_cash_usdt"] + (residual["qty"] * residual["mark"] if residual else 0)
            delta = sum(closed) + (residual["unrealized_pnl"] + residual["realized"] if residual else 0)
            assert len(closed) == portfolio["closed_positions"]
            assert sum(portfolio["direct_costs_usdt"].values()) == pytest.approx(portfolio["total_costs_usdt"])
            assert equity == pytest.approx(portfolio["ending_equity_marked_bid_usdt"], abs=1e-8)
            assert delta == pytest.approx(portfolio["net_pnl_vs_cash_usdt"], abs=1e-8)
