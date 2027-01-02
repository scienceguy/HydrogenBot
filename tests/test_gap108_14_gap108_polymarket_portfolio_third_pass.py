#!/usr/bin/env python3
"""Third-pass edge audit for polymarket_portfolio.py (GAP108-14).

DRY only. Pure/mocked fixtures; no live keys, network or services. ASCII only.

Existing coverage (NOT duplicated): tests/test_polymarket_portfolio.py (positions
list/dict/data/result, empty, contracts negative/zero/invalid, avg_price
invalid, current_price negative/invalid, multiple positions, alternative keys)
and tests/test_gap47_07_gap47_polymarket_portfolio_math.py (same normalization,
balances data/result/list, negative/zero/invalid, buying power, market sides/
best bid/ask alternative keys, main return codes, missing module). The gaps
below are the type/None/empty-string/shape edges those suites leave open.

  1. contracts coercion: None/""/"3.7"/"abc" all int() to 0 (ValueError or
     TypeError swallowed); True -> 1 (bool is an int); 3.9 -> 3 (truncation,
     no round/ceil). 0.0/0 stay 0.
  2. avg_price missing or None -> 0.0 (not N/A), while current_price missing
     is "N/A"; "nan"/"inf" pass through float() unguarded and print as
     nan/inf. pnl "" is N/A but pnl 0.0 prints "0.0"; pnl "nan" prints nan.
  3. a position with only "price" sets BOTH avg_price and current_price to
     that price (the same key is the fallback for both), and mid_price
     overrides current_price for display while avg_price stays.
  4. a non-dict entry in the positions list (e.g. "junk") raises AttributeError
     that aborts the WHOLE listing - earlier rows print, the valid rows after
     it never do - and a dict whose "positions" is a non-iterable (5) raises
     TypeError; a bare non-list/non-dict result (5) is silently treated as
     empty ("no open positions").
  5. _print_balances with a list (not a dict) raises AttributeError to stderr
     and prints no rows; a balance {} prints "unknown | available: 0.0";
     currentBalance None -> 0.0; buyingPower "" is omitted entirely, while
     buyingPower "nan" is printed AND concatenated with no separator
     ("1.0buying power: nan" - the two fields run together).
  6. _print_market with a list (not a dict) raises AttributeError to stderr;
     a non-dict side aborts after question/status and before best bid/ask; a
     side with no price prints "unknown"; an empty market prints unknown
     question/status and no side/best lines; best_bid 0 is printed as "0"
     (zero is not treated as missing); missing best bid/ask keys are omitted,
     never N/A.
  7. main(): a fetch exception inside _print_positions/_print_balances/
     _print_market is swallowed by the inner handler, so the command still
     returns 0 and the error goes to stderr (only the polymarket_us_client
     ImportError returns 1). main(argv=(...)) raises TypeError (list + tuple
     concatenation, before the try). main(argv=[]) is FALSY so it falls back
     to sys.argv: with a command in sys.argv it RUNS that command instead of
     showing help (the no-command path needs a clean sys.argv). Missing
     --slug VALUE and an unknown subcommand both SystemExit(2).
  8. the banner contains an em dash (non-ASCII output from an ASCII source
     file) - pinned via the escape so the test file itself stays ASCII.
"""

from __future__ import annotations

import sys

import pytest

import polymarket_portfolio as pp


class FakeClient:
    """Stand-in for the polymarket_us_client module object main() imports."""

    def __init__(
        self,
        positions=None,
        balances=None,
        market=None,
        raise_positions=None,
        raise_balances=None,
        raise_market=None,
        positions_bare=None,
        balances_bare=None,
    ):
        self._positions_bare = positions_bare
        self._balances_bare = balances_bare
        self._positions = {"positions": [] if positions is None else positions}
        self._balances = {"balances": [] if balances is None else balances}
        self._market = {} if market is None else market
        self._raise_positions = raise_positions
        self._raise_balances = raise_balances
        self._raise_market = raise_market

    def get_portfolio_positions(self):
        if self._positions_bare is not None:
            return self._positions_bare
        if self._raise_positions is not None:
            raise self._raise_positions
        return self._positions

    def get_account_balances(self):
        if self._balances_bare is not None:
            return self._balances_bare
        if self._raise_balances is not None:
            raise self._raise_balances
        return self._balances

    def get_market_by_slug(self, slug):
        if self._raise_market is not None:
            raise self._raise_market
        return self._market


def _run_main(monkeypatch, argv, fake, sys_argv=None):
    monkeypatch.setitem(sys.modules, "polymarket_us_client", fake)
    if sys_argv is not None:
        monkeypatch.setattr(sys, "argv", sys_argv)
    return pp.main(argv=argv)


class TestPositionsTypeEdges:
    @pytest.mark.parametrize(
        "contracts", [None, "", "3.7", "abc", [], {}]
    )
    def test_unconvertible_contracts_become_zero(self, contracts, capsys):
        pp._print_positions(
            FakeClient(positions=[{"market_slug": "m", "side": "yes",
                                   "contracts": contracts}])
        )
        out = capsys.readouterr().out
        assert " | 0 | 0.0 | N/A | N/A" in out

    def test_bool_and_float_contracts_are_truncated_not_rounded(self, capsys):
        pp._print_positions(
            FakeClient(positions=[{"market_slug": "m", "side": "yes",
                                   "contracts": True}])
        )
        assert " | 1 |" in capsys.readouterr().out
        pp._print_positions(
            FakeClient(positions=[{"market_slug": "m", "side": "yes",
                                   "contracts": 3.9}])
        )
        assert " | 3 |" in capsys.readouterr().out

    @pytest.mark.parametrize("avg", [None, 0, 0.0])
    def test_missing_or_none_avg_price_is_zero_not_na(self, avg, capsys):
        pos = {"market_slug": "m", "side": "yes", "contracts": 1}
        if avg is not None or "avg_price" in pos:
            pos["avg_price"] = avg
        pp._print_positions(FakeClient(positions=[pos]))
        assert " | 0.0 | N/A | N/A" in capsys.readouterr().out

    @pytest.mark.parametrize("raw", ["nan", "inf", "-inf"])
    def test_non_finite_avg_price_passes_through(self, raw, capsys):
        pp._print_positions(
            FakeClient(positions=[{"market_slug": "m", "side": "yes",
                                   "contracts": 1, "avg_price": raw}])
        )
        assert f" | {raw} | N/A | N/A" in capsys.readouterr().out

    def test_price_key_fills_both_avg_and_current(self, capsys):
        pp._print_positions(
            FakeClient(positions=[{"market_slug": "m", "side": "yes",
                                   "contracts": 1, "price": 0.5}])
        )
        assert " | 0.5 | 0.5 | N/A" in capsys.readouterr().out

    def test_mid_price_overrides_current_but_not_avg(self, capsys):
        pp._print_positions(
            FakeClient(positions=[{"market_slug": "m", "side": "yes",
                                   "contracts": 1, "avg_price": 0.5,
                                   "mid_price": 0.7}])
        )
        assert " | 0.5 | 0.7 | N/A" in capsys.readouterr().out

    @pytest.mark.parametrize(
        "pnl,expected",
        [("", "N/A"), (0.0, "0.0"), ("nan", "nan"), (-1.5, "-1.5")],
    )
    def test_pnl_empty_vs_zero_vs_non_finite(self, pnl, expected, capsys):
        pp._print_positions(
            FakeClient(positions=[{"market_slug": "m", "side": "yes",
                                   "contracts": 1, "avg_price": 0.5,
                                   "pnl": pnl}])
        )
        out = capsys.readouterr().out
        assert expected in out
        assert out.rstrip().endswith(expected)

    def test_non_dict_entry_aborts_remaining_positions(self, capsys):
        pp._print_positions(
            FakeClient(
                positions=[
                    "junk",
                    {"market_slug": "ok", "side": "yes", "contracts": 2},
                ]
            )
        )
        captured = capsys.readouterr()
        assert captured.out == ""
        assert "Error fetching positions" in captured.err
        assert "ok" not in captured.out

    def test_non_iterable_positions_value_aborts(self, capsys):
        pp._print_positions(FakeClient(positions={"positions": 5}))
        captured = capsys.readouterr()
        assert captured.out == ""
        assert "Error fetching positions" in captured.err

    def test_scalar_non_list_result_is_silently_empty(self, capsys):
        pp._print_positions(FakeClient(positions_bare=5))
        assert capsys.readouterr().out.strip() == "no open positions"


class TestBalancesTypeEdges:
    def test_list_balance_result_raises_to_stderr(self, capsys):
        pp._print_balances(FakeClient(balances_bare=[{"currency": "USD",
                                                    "currentBalance": 100.0}]))
        captured = capsys.readouterr()
        assert captured.out == ""
        assert "Error fetching balances" in captured.err

    def test_empty_balance_entry_defaults(self, capsys):
        pp._print_balances(FakeClient(balances=[{}]))
        assert capsys.readouterr().out.strip() == "unknown | available: 0.0"

    def test_none_current_balance_is_zero(self, capsys):
        pp._print_balances(
            FakeClient(balances=[{"currency": "USD", "currentBalance": None}])
        )
        assert "available: 0.0" in capsys.readouterr().out

    def test_empty_buying_power_is_omitted(self, capsys):
        pp._print_balances(
            FakeClient(
                balances=[{"currency": "USD", "currentBalance": 0.0,
                           "buyingPower": ""}]
            )
        )
        out = capsys.readouterr().out
        assert "available: 0.0" in out
        assert "buying power" not in out

    def test_non_finite_buying_power_printed_without_separator(self, capsys):
        pp._print_balances(
            FakeClient(
                balances=[{"currency": "USD", "currentBalance": 1.0,
                           "buyingPower": "nan"}]
            )
        )
        out = capsys.readouterr().out
        # pinned formatting bug: the two fields are concatenated, no space
        assert "1.0buying power: nan" in out

    @pytest.mark.parametrize("raw", ["inf", "-inf"])
    def test_non_finite_current_balance_passes_through(self, raw, capsys):
        pp._print_balances(
            FakeClient(balances=[{"currency": "USD",
                                 "currentBalance": raw}])
        )
        assert f"available: {raw}" in capsys.readouterr().out


class TestMarketTypeEdges:
    def test_list_market_raises_to_stderr(self, capsys):
        pp._print_market(FakeClient(market=["x"]), "s")
        captured = capsys.readouterr()
        assert captured.out == ""
        assert "Error fetching market s" in captured.err

    def test_non_dict_side_aborts_before_best_bids(self, capsys):
        pp._print_market(
            FakeClient(
                market={
                    "market_sides": ["junk"],
                    "best_bid": 0.5,
                    "best_ask": 0.6,
                }
            ),
            "s",
        )
        captured = capsys.readouterr()
        assert "question: unknown" in captured.out
        assert "status: unknown" in captured.out
        assert "best bid" not in captured.out
        assert "Error fetching market s" in captured.err

    def test_side_missing_price_prints_unknown(self, capsys):
        pp._print_market(
            FakeClient(market={"market_sides": [{"outcome": "Yes"}]}), "s"
        )
        assert "Yes: unknown" in capsys.readouterr().out

    def test_empty_market_prints_unknown_and_nothing_else(self, capsys):
        pp._print_market(FakeClient(market={}), "s")
        out = capsys.readouterr().out
        assert "question: unknown" in out
        assert "status: unknown" in out
        assert "best bid" not in out
        assert "best ask" not in out

    def test_zero_best_bid_is_printed(self, capsys):
        pp._print_market(
            FakeClient(market={"best_bid": 0, "best_ask": 0.6}), "s"
        )
        out = capsys.readouterr().out
        assert "best bid: 0" in out
        assert "best ask: 0.6" in out

    def test_missing_best_bid_ask_keys_are_omitted(self, capsys):
        pp._print_market(
            FakeClient(market={"market_sides": [{"outcome": "Yes",
                                                "price": 0.5}]}), "s"
        )
        out = capsys.readouterr().out
        assert "Yes: 0.5" in out
        assert "best bid" not in out
        assert "best ask" not in out


class TestMainErrorPaths:
    def test_fetch_error_returns_zero_and_streams_to_stderr(self, monkeypatch, capsys):
        rc = _run_main(
            monkeypatch,
            ["positions"],
            FakeClient(raise_positions=RuntimeError("boom")),
        )
        captured = capsys.readouterr()
        assert rc == 0
        assert "Error fetching positions: boom" in captured.err

    def test_balances_fetch_error_returns_zero(self, monkeypatch, capsys):
        rc = _run_main(
            monkeypatch,
            ["balances"],
            FakeClient(raise_balances=RuntimeError("boom")),
        )
        captured = capsys.readouterr()
        assert rc == 0
        assert "Error fetching balances: boom" in captured.err

    def test_market_fetch_error_returns_zero(self, monkeypatch, capsys):
        rc = _run_main(
            monkeypatch,
            ["market", "--slug", "s"],
            FakeClient(raise_market=RuntimeError("boom")),
        )
        captured = capsys.readouterr()
        assert rc == 0
        assert "Error fetching market s: boom" in captured.err

    def test_tuple_argv_raises_type_error(self, monkeypatch):
        monkeypatch.setitem(sys.modules, "polymarket_us_client", FakeClient())
        with pytest.raises(TypeError):
            pp.main(argv=("positions",))

    def test_argv_empty_runs_sysargv_command_instead_of_help(
        self, monkeypatch, capsys
    ):
        # pinned bug: argv=[] is falsy so full_argv falls back to sys.argv;
        # a command there is executed instead of printing help
        rc = _run_main(
            monkeypatch,
            [],
            FakeClient(positions=[{"market_slug": "m", "side": "yes",
                                   "contracts": 2}]),
            sys_argv=["prog", "positions"],
        )
        out = capsys.readouterr().out
        assert rc == 0
        assert "m | yes | 2" in out

    def test_argv_empty_with_clean_sysargv_shows_help(self, monkeypatch, capsys):
        rc = _run_main(monkeypatch, [], FakeClient(), sys_argv=["prog"])
        captured = capsys.readouterr()
        assert rc == 1
        assert "usage:" in captured.out

    def test_missing_slug_value_exits_2(self, monkeypatch):
        monkeypatch.setitem(sys.modules, "polymarket_us_client", FakeClient())
        with pytest.raises(SystemExit) as exc:
            pp.main(argv=["market", "--slug"])
        assert exc.value.code == 2

    def test_unknown_subcommand_exits_2(self, monkeypatch):
        monkeypatch.setitem(sys.modules, "polymarket_us_client", FakeClient())
        with pytest.raises(SystemExit) as exc:
            pp.main(argv=["bogus"])
        assert exc.value.code == 2


class TestBannerAsciiEscape:
    def test_banner_contains_em_dash(self, capsys):
        pp._print_banner()
        out = capsys.readouterr().out
        assert "READ-ONLY" in out
        assert "no orders are placed" in out
        assert "\u2014" in out
