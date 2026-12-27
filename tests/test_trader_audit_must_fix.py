"""Focused regressions for two must-fix audit defects in trader.py.

Defect 1: FAIL-CLOSED SIZING EXCEPTION (trader.py ~477-528).
  _pre_trade_check must return False when sizing.calculate_sizing raises,
  instead of falling through to risk.check at the original dollar_risk.

Defect 2: SETTLEMENT REPLAY ATOMICITY (trader.py ~1670-1745).
  apply_settlement_pnl_atomic must be credited only after the DB write succeeds;
  a failed state write must leave no partial credits and re-queue the entry;
  a duplicate retry must not double-credit. The two-call (ledger insert then
  bot_state write) design is replaced by a single atomic method call.
"""
import sys
import json
from unittest.mock import MagicMock, patch

sys.argv = ["trader.py"]

import config
import trader
from trader import BotState


def _make_sig_market():
    """Build a minimal signal + market for _pre_trade_check."""
    sig = MagicMock()
    sig.dollar_risk = 5.0
    sig.entry_price = 50
    sig.side = "yes"
    sig.market = MagicMock()
    sig.market.ticker = "KXBTC15M-TEST"
    sig.market.yes_bid = 48
    sig.market.yes_ask = 52
    sig.market.yes_liquidity = 100
    sig.market.no_bid = 48
    sig.market.no_ask = 52
    sig.market.no_liquidity = 100
    sig.win_prob = 0.6
    return sig


def _build_entry():
    return {"order_id": "oid1", "payload": {
        "action": "settlement", "order_id": "oid1", "status": "resolved",
        "fill_price_cents": 100, "outcome_won": True, "pnl_dollars": 5.0,
        "ticker": "KXBTC15M-TEST", "side": "yes", "contracts": 10, "entry_price": 60,
    }}


def test_pre_trade_check_sizing_exception_returns_false():
    """Sizing.calculate_sizing raising must make _pre_trade_check return False."""
    state = BotState()
    client = MagicMock()
    client.get_balance.return_value = 100.0
    client.get_positions.return_value = []
    client.get_market.return_value = {"expiration_value": 1.0}

    sig = _make_sig_market()
    state.window["budget"] = 100.0
    state.window["used"] = 0.0

    with patch.object(trader.sizing, "calculate_sizing", side_effect=RuntimeError("boom")):
        allowed = state._pre_trade_check(
            sig, sig.market, cash=100.0, exposure=0.0, total_value=100.0, client=client
        )
    assert allowed is False


def test_replay_atomicity_state_write_failure_no_partial_credit(monkeypatch, tmp_path):
    """State write failure (method returns None) must leave paper/risk uncredited
    and re-queue entry; session_pnl unchanged."""
    T = trader
    qfile = tmp_path / "q.json"
    qfile.write_text(json.dumps([_build_entry()]))

    monkeypatch.setattr(T, "SETTLEMENT_QUEUE_FILE", qfile)

    ldb = MagicMock()
    ldb.apply_settlement_pnl_atomic.return_value = None  # DB error, txn rolled back
    monkeypatch.setattr(T, "get_local_db", lambda: ldb)

    monkeypatch.setattr(T, "get_n8n_client", lambda: MagicMock())

    paper_add = MagicMock()
    monkeypatch.setattr(T.paper_mode, "add_pnl", paper_add)

    risk = MagicMock()
    monkeypatch.setattr(T.state, "risk", risk)
    monkeypatch.setattr(T.state, "session_pnl", 0.0)

    client = MagicMock()
    client.get_market.return_value = {"expiration_value": 1.0}

    T._replay_settlement_queue(client)

    # State write failed -> no paper/risk credit, entry re-queued, session_pnl unchanged
    paper_add.assert_not_called()
    risk.update_daily_pnl.assert_not_called()
    assert T.state.session_pnl == 0.0  # unchanged
    assert len(json.loads(qfile.read_text())) == 1  # entry re-queued


def test_replay_atomicity_retry_after_failure(monkeypatch, tmp_path):
    """First attempt fails (None), second succeeds (True): first re-queues no credit,
    second removes entry, session_pnl=5.0, risk.update_daily_pnl called once with 5.0,
    paper.add called once. Method args on second call must include session_pnl 5.0."""
    T = trader
    qfile = tmp_path / "q.json"
    qfile.write_text(json.dumps([_build_entry()]))

    monkeypatch.setattr(T, "SETTLEMENT_QUEUE_FILE", qfile)

    ldb = MagicMock()
    # First call returns None (error), second returns True (success)
    ldb.apply_settlement_pnl_atomic.side_effect = [None, True]
    monkeypatch.setattr(T, "get_local_db", lambda: ldb)

    monkeypatch.setattr(T, "get_n8n_client", lambda: MagicMock())

    paper_add = MagicMock()
    monkeypatch.setattr(T.paper_mode, "add_pnl", paper_add)

    risk = MagicMock()
    monkeypatch.setattr(T.state, "risk", risk)
    monkeypatch.setattr(T.state, "session_pnl", 0.0)

    client = MagicMock()
    client.get_market.return_value = {"expiration_value": 1.0}

    # First attempt: failure -> re-queue, no credits
    T._replay_settlement_queue(client)
    assert T.state.session_pnl == 0.0  # unchanged
    assert len(json.loads(qfile.read_text())) == 1  # still queued
    paper_add.assert_not_called()
    risk.update_daily_pnl.assert_not_called()

    # Second attempt: success -> credit, entry removed
    T._replay_settlement_queue(client)
    assert T.state.session_pnl == 5.0
    assert json.loads(qfile.read_text()) == []  # entry removed after second success
    assert paper_add.call_count == 1
    assert risk.update_daily_pnl.call_count == 1
    args, _ = risk.update_daily_pnl.call_args
    assert args[0] == 5.0  # the pnl credited

    # Verify atomic method was called with session_pnl_value=5.0 on both attempts
    # (session_pnl_value is the 4th positional arg, not a kwarg)
    assert ldb.apply_settlement_pnl_atomic.call_count == 2
    args, _ = ldb.apply_settlement_pnl_atomic.call_args
    assert args[3] == 5.0  # 0+5 on both attempts (first requeued, state reset)


def test_replay_atomicity_genuine_duplicate(monkeypatch, tmp_path):
    """Genuine duplicate (method returns False, idempotency key already exists)
    must not double-credit; no paper/risk call, entry removed, state stays 5.0."""
    T = trader
    qfile = tmp_path / "q.json"
    qfile.write_text(json.dumps([_build_entry()]))

    monkeypatch.setattr(T, "SETTLEMENT_QUEUE_FILE", qfile)

    ldb = MagicMock()
    ldb.apply_settlement_pnl_atomic.return_value = False  # duplicate
    monkeypatch.setattr(T, "get_local_db", lambda: ldb)

    monkeypatch.setattr(T, "get_n8n_client", lambda: MagicMock())

    paper_add = MagicMock()
    monkeypatch.setattr(T.paper_mode, "add_pnl", paper_add)

    risk = MagicMock()
    monkeypatch.setattr(T.state, "risk", risk)
    monkeypatch.setattr(T.state, "session_pnl", 5.0)  # already credited in memory

    client = MagicMock()
    client.get_market.return_value = {"expiration_value": 1.0}

    T._replay_settlement_queue(client)

    # No double credit
    paper_add.assert_not_called()
    risk.update_daily_pnl.assert_not_called()
    assert T.state.session_pnl == 5.0  # unchanged
    assert json.loads(qfile.read_text()) == []  # entry removed


def test_replay_atomicity_single_webhook_per_entry(monkeypatch, tmp_path):
    """Exactly one execute_webhook call per processed entry (no duplicate webhook block)."""
    T = trader
    qfile = tmp_path / "q.json"
    qfile.write_text(json.dumps([_build_entry()]))

    monkeypatch.setattr(T, "SETTLEMENT_QUEUE_FILE", qfile)

    ldb = MagicMock()
    ldb.apply_settlement_pnl_atomic.return_value = True  # new credit
    monkeypatch.setattr(T, "get_local_db", lambda: ldb)

    # Capture execute_webhook calls
    webhook_calls = []
    fake_client = MagicMock()
    fake_client.execute_webhook.side_effect = lambda *a, **k: webhook_calls.append((a, k))
    monkeypatch.setattr(T, "get_n8n_client", lambda: fake_client)

    paper_add = MagicMock()
    monkeypatch.setattr(T.paper_mode, "add_pnl", paper_add)

    risk = MagicMock()
    monkeypatch.setattr(T.state, "risk", risk)
    monkeypatch.setattr(T.state, "session_pnl", 0.0)

    client = MagicMock()
    client.get_market.return_value = {"expiration_value": 1.0}

    T._replay_settlement_queue(client)

    # Exactly one webhook call for the single processed entry
    assert len(webhook_calls) == 1, f"Expected 1 webhook call, got {len(webhook_calls)}"
    args, kwargs = webhook_calls[0]
    assert args[0] == "superbot-trade"
    assert kwargs.get("max_retries") == 1
    # already_recorded is inside the dict payload (2nd positional arg), not in kwargs
    assert args[1]["already_recorded"] is False  # new credit -> not already recorded
    assert json.loads(qfile.read_text()) == []  # entry removed


def test_replay_atomicity_pnl_none_skips_ledger(monkeypatch, tmp_path):
    """When pnl is None, skip ledger/credit entirely and proceed to webhook
    with already_recorded=True.

    The pnl=None branch is defensive: normal routing sends pnl_dollars=None
    entries to pending_entries where they get market-resolved. To reach this
    branch we mock _resolve_exit_payload to return a resolved dict without
    a pnl_dollars key, so payload.get("pnl_dollars") is None at line 1642.
    """
    T = trader
    entry = {"order_id": "oid1", "payload": {
        "action": "exit", "order_id": "oid1", "status": "resolved",
        "fill_price_cents": 100, "ticker": "KXBTC15M-TEST", "side": "yes",
        "contracts": 10, "entry_price": 60,
        # no pnl_dollars key
    }}
    qfile = tmp_path / "q.json"
    qfile.write_text(json.dumps([entry]))

    monkeypatch.setattr(T, "SETTLEMENT_QUEUE_FILE", qfile)

    # Resolved dict WITHOUT pnl_dollars -> pnl is None at processing time
    resolved_no_pnl = {
        "status": "settled", "order_id": "oid1", "ticker": "KXBTC15M-TEST",
        "side": "yes", "contracts": 10, "entry_price": 60,
        "fill_price_cents": 100, "outcome_won": True,
    }
    monkeypatch.setattr(T, "_resolve_exit_payload", lambda payload: resolved_no_pnl)

    ldb = MagicMock()
    monkeypatch.setattr(T, "get_local_db", lambda: ldb)

    webhook_calls = []
    fake_client = MagicMock()
    fake_client.execute_webhook.side_effect = lambda *a, **k: webhook_calls.append((a, k))
    monkeypatch.setattr(T, "get_n8n_client", lambda: fake_client)

    paper_add = MagicMock()
    monkeypatch.setattr(T.paper_mode, "add_pnl", paper_add)

    risk = MagicMock()
    monkeypatch.setattr(T.state, "risk", risk)
    monkeypatch.setattr(T.state, "session_pnl", 0.0)

    client = MagicMock()
    client.get_market.return_value = {"expiration_value": 1.0}

    T._replay_settlement_queue(client)

    # No ledger/credit calls when pnl is None
    ldb.apply_settlement_pnl_atomic.assert_not_called()
    paper_add.assert_not_called()
    risk.update_daily_pnl.assert_not_called()
    # Exactly one webhook call with already_recorded=True
    assert len(webhook_calls) == 1, f"Expected 1 webhook call, got {len(webhook_calls)}"
    args, kwargs = webhook_calls[0]
    assert args[0] == "superbot-trade"
    assert kwargs.get("max_retries") == 1
    # already_recorded is inside the dict payload (2nd positional arg), not in kwargs
    assert args[1]["already_recorded"] is True  # pnl None -> already recorded
    assert json.loads(qfile.read_text()) == []  # entry removed
