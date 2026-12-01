"""Stage 4: every risk limit, every exit rule, paper and live executors (APIs mocked)."""

import base64

import pytest
from solders.hash import Hash
from solders.instruction import AccountMeta, Instruction
from solders.keypair import Keypair
from solders.message import MessageV0, to_bytes_versioned
from solders.pubkey import Pubkey
from solders.signature import Signature
from solders.transaction import VersionedTransaction

from memebot.clients.jupiter import ExecuteResult, Quote
from memebot.config import LIVE_CONFIRM_PHRASE, SOL_MINT, Config, LiveGateError, TakeProfitStep, config_from_dict
from memebot.db import Database
from memebot.executor import LiveExecutor, PaperExecutor, TradeFailed
from memebot.exits import PositionView, Snapshot, decide_exit
from memebot.http import HttpError
from memebot.risk import RiskManager
from memebot.wallet import RpcError

from fakes import NOW, FakeClock, FakeJupiter, new_mint

SOL = 1_000_000_000


# =========================================================================== risk limits

def setup_risk(mode="paper", **limits):
    cfg = config_from_dict({"limits": limits} if limits else {})
    db = Database(":memory:")
    clock = FakeClock()
    return cfg, db, clock, RiskManager(db, cfg, mode, clock)


def add_position(db, cost=int(0.1 * SOL), value=None, mode="paper", ts=NOW):
    pid = db.open_position(mode=mode, mint=new_mint(), symbol="X", opened_at=ts, entry_sol_lamports=cost,
                           entry_fee_lamports=0, tokens=1000, stop_pct=-25, entry_liquidity_usd=1e5,
                           entry_social=70, entry_market=70, entry_combined=70)
    db.record_trade(position_id=pid, mode=mode, mint="m", side="buy", ts=ts, sol_lamports=cost, token_amount=1000)
    if value is not None:
        db.update_position(pid, last_value_lamports=value)
    return pid


def test_size_scales_with_conviction():
    _, _, _, risk = setup_risk()
    assert risk.size_for_conviction(68, 68) == int(0.02 * SOL)
    assert risk.size_for_conviction(100, 68) == int(0.1 * SOL)
    assert risk.size_for_conviction(84, 68) == int(0.06 * SOL)
    assert risk.size_for_conviction(50, 68) == int(0.02 * SOL)


def test_buy_clamped_to_max_trade():
    _, db, _, risk = setup_risk()
    d = risk.evaluate_buy(int(5 * SOL), 10 * SOL, [])
    assert d.allowed and d.size_lamports == int(0.1 * SOL)


def test_daily_spend_limit():
    _, db, _, risk = setup_risk()
    for _ in range(4):
        add_position(db)  # 0.4 SOL spent today
    for p in db.open_positions("paper"):
        db.update_position(p.id, status="closed")
    d = risk.evaluate_buy(int(0.1 * SOL), 10 * SOL, [])
    assert d.allowed and d.size_lamports == int(0.1 * SOL) - risk.fee_estimate  # never crosses 0.5 incl. fee
    add_position(db, cost=int(0.09 * SOL))  # 0.49 spent
    d = risk.evaluate_buy(int(0.1 * SOL), 10 * SOL, [])
    assert not d.allowed and "max_daily_spend_sol" in d.reasons[0]


def test_daily_spend_resets_next_utc_day():
    _, db, clock, risk = setup_risk()
    add_position(db, cost=int(0.5 * SOL))
    db.update_position(1, status="closed")
    assert not risk.evaluate_buy(int(0.1 * SOL), 10 * SOL, []).allowed
    clock.advance(86400)
    assert risk.evaluate_buy(int(0.1 * SOL), 10 * SOL, []).allowed


def test_max_open_positions():
    _, db, _, risk = setup_risk(max_total_exposure_sol=1.0, max_daily_spend_sol=1.0)
    for _ in range(3):
        add_position(db, cost=int(0.02 * SOL))
    d = risk.evaluate_buy(int(0.05 * SOL), 10 * SOL, db.open_positions("paper"))
    assert not d.allowed and "max open positions" in d.reasons[0]


def test_total_exposure_limit():
    _, db, _, risk = setup_risk()
    add_position(db, cost=int(0.25 * SOL))
    d = risk.evaluate_buy(int(0.1 * SOL), 10 * SOL, db.open_positions("paper"))
    assert d.allowed and d.size_lamports == int(0.05 * SOL) - risk.fee_estimate
    add_position(db, cost=int(0.04 * SOL))
    d = risk.evaluate_buy(int(0.1 * SOL), 10 * SOL, db.open_positions("paper"))
    assert not d.allowed and "max_total_exposure_sol" in d.reasons[0]


def test_wallet_reserve_checked():
    _, _, _, risk = setup_risk()
    d = risk.evaluate_buy(int(0.1 * SOL), int(0.05 * SOL), [])  # 0.05 - 0.03 reserve - fee < 0.02
    assert not d.allowed and "min_sol_reserve" in d.reasons[0]
    d = risk.evaluate_buy(int(0.1 * SOL), int(0.08 * SOL), [])
    assert d.allowed and d.size_lamports == int(0.05 * SOL) - risk.fee_estimate


def test_daily_loss_limit_counts_realized_today_and_open_losses():
    _, db, clock, risk = setup_risk()
    db.record_trade(position_id=1, mode="paper", mint="m", side="sell", ts=NOW, sol_lamports=0, token_amount=1,
                    pnl_lamports=-int(0.15 * SOL))
    assert risk.evaluate_buy(int(0.05 * SOL), 10 * SOL, []).allowed
    add_position(db, cost=int(0.1 * SOL), value=int(0.04 * SOL))  # open loss -0.06 -> daily -0.21
    d = risk.evaluate_buy(int(0.05 * SOL), 10 * SOL, db.open_positions("paper"))
    assert not d.allowed and any("daily loss limit" in r for r in d.reasons)
    clock.advance(86400)
    db.update_position(1, last_value_lamports=int(0.1 * SOL))
    assert risk.evaluate_buy(int(0.05 * SOL), 10 * SOL, db.open_positions("paper")).allowed


def test_yesterdays_loss_does_not_trip_daily_limit():
    _, db, _, risk = setup_risk()
    db.record_trade(position_id=1, mode="paper", mint="m", side="sell", ts=NOW - 86400, sol_lamports=0,
                    token_amount=1, pnl_lamports=-int(0.3 * SOL))
    assert not risk.daily_loss_hit([])


def test_total_loss_trips_persistent_kill_switch_per_mode():
    cfg, db, clock, risk = setup_risk()
    db.record_trade(position_id=1, mode="paper", mint="m", side="sell", ts=NOW - 5 * 86400, sol_lamports=0,
                    token_amount=1, pnl_lamports=-int(0.45 * SOL))
    assert risk.check_loss_limits([]) is None
    add_position(db, cost=int(0.1 * SOL), value=int(0.04 * SOL))  # open loss pushes total to -0.51
    assert "total loss" in risk.check_loss_limits(db.open_positions("paper"))
    # persists: a brand-new manager (restart) still sees it, and recovery doesn't clear it
    risk2 = RiskManager(db, cfg, "paper", clock)
    db.update_position(1, last_value_lamports=int(0.5 * SOL))
    d = risk2.evaluate_buy(int(0.05 * SOL), 10 * SOL, [])
    assert not d.allowed and "kill switch" in d.reasons[0]
    assert RiskManager(db, cfg, "live", clock).kill_switch() is None  # paper losses don't block live
    assert risk2.reset_kill_switch() and risk2.kill_switch() is None


def test_x_cap_blocks_buys():
    _, _, _, risk = setup_risk()
    d = risk.evaluate_buy(int(0.05 * SOL), 10 * SOL, [], x_cap_hit=True)
    assert not d.allowed and "X daily spend cap" in d.reasons[0]


def test_live_fee_estimate_used_in_live_mode():
    _, _, _, risk = setup_risk(mode="live")
    assert risk.fee_estimate == int(0.003 * SOL)


# =========================================================================== exit rules

EC = Config().exit


def pos(**kw):
    base = dict(opened_at=NOW - 600, stop_pct=-25.0, tp_steps_done=0, peak_gain_pct=0.0, entry_liquidity_usd=100_000.0)
    base.update(kw)
    return PositionView(**base)


def snap(gain, **kw):
    base = dict(gain_pct=gain, liquidity_usd=100_000.0, buys_m5=50, sells_m5=40, change_m5=1.0)
    base.update(kw)
    return Snapshot(**base)


def test_hold_in_normal_conditions():
    assert not decide_exit(pos(), snap(10), EC, NOW).sell


def test_stop_loss():
    d = decide_exit(pos(), snap(-25.1), EC, NOW)
    assert d.full and "stop-loss" in d.reason and not d.emergency
    assert not decide_exit(pos(), snap(-24.9), EC, NOW).sell


def test_take_profit_steps_sell_share_of_remaining_and_move_stop():
    d = decide_exit(pos(), snap(55), EC, NOW)
    assert d.sell_fraction == pytest.approx(0.40) and d.new_tp_steps_done == 1 and d.new_stop_pct == 0
    d = decide_exit(pos(tp_steps_done=1, stop_pct=0, peak_gain_pct=60), snap(125), EC, NOW)
    assert d.sell_fraction == pytest.approx(0.40) and d.new_tp_steps_done == 2
    d = decide_exit(pos(tp_steps_done=2, stop_pct=0, peak_gain_pct=130), snap(310), EC, NOW)
    assert d.sell_fraction == pytest.approx(0.50) and d.new_tp_steps_done == 3
    assert not decide_exit(pos(tp_steps_done=3, stop_pct=0, peak_gain_pct=310), snap(305), EC, NOW).sell


def test_gap_through_several_steps_combines_them():
    d = decide_exit(pos(), snap(130), EC, NOW)  # +50% and +120% in one jump
    assert d.new_tp_steps_done == 2 and d.sell_fraction == pytest.approx(1 - 0.6 * 0.6)


def test_breakeven_stop_after_first_take_profit():
    d = decide_exit(pos(tp_steps_done=1, stop_pct=0.0, peak_gain_pct=25), snap(-0.5), EC, NOW)
    assert d.full and "break-even stop" in d.reason
    cfg = Config().exit
    cfg.breakeven_after_first_tp = False
    assert decide_exit(pos(), snap(55), cfg, NOW).new_stop_pct is None


def test_trailing_stop():
    # peak +100% -> floor = 2.0 * 0.78 = 1.56 -> sell at +56% or below
    d = decide_exit(pos(tp_steps_done=1, stop_pct=0, peak_gain_pct=100), snap(55), EC, NOW)
    assert d.full and "trailing stop" in d.reason
    assert not decide_exit(pos(tp_steps_done=1, stop_pct=0, peak_gain_pct=100), snap(57), EC, NOW).sell
    # not active until the peak reaches +30%
    assert not decide_exit(pos(peak_gain_pct=29), snap(1), EC, NOW).sell
    d = decide_exit(pos(peak_gain_pct=35), snap(5), EC, NOW)  # floor 1.35*0.78 = 1.053
    assert d.full and "trailing" in d.reason


def test_protective_exits_are_urgent_and_crashes_through_them_are_emergencies():
    d = decide_exit(pos(), snap(-30), EC, NOW)  # a few points past the stop: ordinary stop-loss
    assert d.full and d.urgent and not d.emergency
    d = decide_exit(pos(), snap(-67.7), EC, NOW)  # crashed straight through it between two checks
    assert "stop-loss" in d.reason and d.urgent and d.emergency
    d = decide_exit(pos(peak_gain_pct=35), snap(5), EC, NOW)  # trailing floor is +5.3%
    assert "trailing" in d.reason and d.urgent and not d.emergency
    d = decide_exit(pos(peak_gain_pct=35), snap(-20), EC, NOW)  # 25 points under that floor
    assert "trailing" in d.reason and d.emergency
    assert not decide_exit(pos(), snap(55), EC, NOW).urgent  # taking profit is never a rush
    assert not decide_exit(pos(opened_at=NOW - 46 * 60), snap(2), EC, NOW).urgent


def test_stale_exit_and_max_hold():
    old = NOW - 46 * 60
    d = decide_exit(pos(opened_at=old), snap(7.9), EC, NOW)
    assert d.full and "stale" in d.reason
    assert not decide_exit(pos(opened_at=old), snap(8.5), EC, NOW).sell
    assert not decide_exit(pos(opened_at=NOW - 44 * 60), snap(1), EC, NOW).sell
    d = decide_exit(pos(opened_at=NOW - 24 * 3600, tp_steps_done=3, stop_pct=0, peak_gain_pct=500), snap(450), EC, NOW)
    assert d.full and "max hold" in d.reason


@pytest.mark.parametrize("s, expected", [
    (Snapshot(gain_pct=None, sell_route_ok=False), "sell route disappeared"),
    (snap(20, safety_failed=True, safety_reasons=["mint authority NOT revoked"]), "safety re-check failed"),
    (snap(20, liquidity_usd=64_000.0), "liquidity down 36%"),
    (snap(20, buys_m5=10, sells_m5=30, change_m5=-4.0), "5m sells 30 vs buys 10"),
])
def test_emergency_exits_use_emergency_flag(s, expected):
    d = decide_exit(pos(), s, EC, NOW)
    assert d.full and d.emergency and expected in d.reason


def test_sell_pressure_needs_falling_price():
    assert not decide_exit(pos(), snap(20, buys_m5=10, sells_m5=30, change_m5=2.0), EC, NOW).sell
    assert not decide_exit(pos(), snap(20, liquidity_usd=66_000.0), EC, NOW).sell  # -34% is within tolerance


def test_social_fade_exit_optional():
    cfg = Config().exit
    assert not decide_exit(pos(), snap(10, social_score=10), cfg, NOW).sell  # disabled by default
    cfg.social_fade_exit = True
    d = decide_exit(pos(), snap(10, social_score=10), cfg, NOW)
    assert d.full and "social fade" in d.reason
    assert not decide_exit(pos(), snap(-5, social_score=10), cfg, NOW).sell  # only while in profit


# =========================================================================== paper executor

async def test_paper_buy_and_sell_use_real_quotes_with_fees_and_haircut():
    cfg = Config()
    db = Database(":memory:")
    jup = FakeJupiter()
    mint = new_mint()
    jup.prices[mint] = 100.0  # 100 lamports per atomic token
    ex = PaperExecutor(db, jup, cfg)
    assert await ex.sol_balance() == SOL
    f = await ex.buy(mint, int(0.1 * SOL), 300, 3.0)
    assert f.token_amount == 1_000_000 * 9950 // 10000 and f.fee_lamports == 100_000
    assert await ex.sol_balance() == SOL - int(0.1 * SOL) - 100_000
    jup.prices[mint] = 200.0
    s = await ex.sell(mint, f.token_amount, 500)
    assert s.sol_lamports == int(f.token_amount * 200) * 9950 // 10000
    assert await ex.sol_balance() == SOL - int(0.1 * SOL) - 100_000 + s.sol_lamports - 100_000


async def test_paper_buy_refuses_high_impact_low_balance_and_no_route():
    cfg = Config()
    db = Database(":memory:")
    jup = FakeJupiter()
    mint = new_mint()
    jup.prices[mint] = 100.0
    jup.impact[mint] = 4.0
    ex = PaperExecutor(db, jup, cfg)
    with pytest.raises(TradeFailed, match="price impact"):
        await ex.buy(mint, int(0.05 * SOL), 300, 3.0)
    with pytest.raises(TradeFailed, match="balance"):
        await ex.buy(mint, 2 * SOL, 300, None)
    with pytest.raises(TradeFailed, match="no buy route"):
        await ex.buy(new_mint(), int(0.05 * SOL), 300, None)
    assert await ex.sol_balance() == SOL


# =========================================================================== live executor (mocked chain)

RENT = 2_039_280  # rent-exempt minimum of an SPL token account


class FakeRpc:
    def __init__(self):
        self.sol = 2 * SOL
        self.tokens: dict[str, int] = {}
        self.rent: dict[str, int] = {}
        self.closed: list[str] = []
        self.rent_lookup_fails = False

    async def get_balance(self, pk):
        return self.sol

    async def get_token_balance(self, owner, mint):
        return self.tokens.get(mint, 0)

    async def token_account_lamports(self, owner, mint):
        if self.rent_lookup_fails:
            raise RpcError("getTokenAccountsByOwner: timeout")
        return self.rent.get(mint, 0)

    async def close_empty_token_accounts(self, kp, mint):
        self.closed.append(mint)
        self.sol += self.rent.pop(mint, 0)
        return 1


class FakeLiveJup:
    """Builds real two-signer transactions and checks our signature on execute."""

    def __init__(self, kp, rpc, price):
        self.kp, self.rpc, self.price = kp, rpc, price
        self.pending = {}
        self.mode = "ok"  # ok | fail | network_error | network_error_no_effect
        self.n = 0

    async def order(self, inp, out, amount, taker, slippage_bps):
        assert taker == str(self.kp.pubkey())
        fee_payer = Keypair()
        ix = Instruction(Pubkey.from_string("MemoSq4gqABAXKb96qnH8TysNcWxMyWCqXgDLGmfcHr"), b"swap",
                         [AccountMeta(fee_payer.pubkey(), True, True), AccountMeta(self.kp.pubkey(), True, True)])
        msg = MessageV0.try_compile(fee_payer.pubkey(), [ix], [], Hash.default())
        tx = VersionedTransaction.populate(msg, [Signature.default(), Signature.default()])
        out_amt = int(amount / self.price) if inp == SOL_MINT else int(amount * self.price)
        self.n += 1
        rid = f"r{self.n}"
        self.pending[rid] = (inp, out, amount, out_amt)
        return Quote(inp, out, amount, out_amt, None, 0.5, slippage_bps, rid,
                     base64.b64encode(bytes(tx)).decode(), "metis", True, {})

    async def execute(self, signed, rid):
        tx = VersionedTransaction.from_bytes(base64.b64decode(signed))
        idx = list(tx.message.account_keys).index(self.kp.pubkey())
        assert tx.signatures[idx].verify(self.kp.pubkey(), to_bytes_versioned(tx.message))
        if self.mode == "fail":
            return ExecuteResult("Failed", "sig", -1000, "failed to land", None, None)
        if self.mode == "network_error_no_effect":
            raise HttpError("jupiter execute", None)
        inp, out, amount, out_amt = self.pending.pop(rid)
        if inp == SOL_MINT:
            if out not in self.rpc.rent:  # first buy of this coin opens a token account
                self.rpc.rent[out] = RENT
                self.rpc.sol -= RENT
            self.rpc.sol -= amount + 5_000
            self.rpc.tokens[out] = self.rpc.tokens.get(out, 0) + out_amt
        else:
            self.rpc.tokens[inp] -= amount
            self.rpc.sol += out_amt - 5_000
        if self.mode == "network_error":
            raise HttpError("jupiter execute", None)  # it landed, but we never got the response
        return ExecuteResult("Success", "sig123", 0, None, amount, out_amt)


async def _nosleep(_):
    return None


def live_setup(price=100.0):
    cfg = config_from_dict({"mode": "live"})
    kp = Keypair()
    rpc = FakeRpc()
    jup = FakeLiveJup(kp, rpc, price)
    ex = LiveExecutor(cfg, jup, rpc, kp, LIVE_CONFIRM_PHRASE, sleep=_nosleep, settle_polls=2)
    return ex, jup, rpc


def test_live_executor_refuses_without_unlocks():
    kp = Keypair()
    with pytest.raises(LiveGateError):
        LiveExecutor(config_from_dict({"mode": "paper"}), None, None, kp, LIVE_CONFIRM_PHRASE)
    with pytest.raises(LiveGateError):
        LiveExecutor(config_from_dict({"mode": "live"}), None, None, kp, "yes")


async def test_live_buy_and_sell_sign_execute_and_measure_fees():
    ex, jup, rpc = live_setup()
    mint = new_mint()
    f = await ex.buy(mint, int(0.1 * SOL), 300, 3.0)
    assert f.token_amount == 1_000_000 and f.sol_lamports == int(0.1 * SOL) and f.fee_lamports == 5_000
    assert f.signature == "sig123"
    s = await ex.sell(mint, 1_000_000, 500)
    assert s.token_amount == 1_000_000 and s.sol_lamports == 100_000_000 and s.fee_lamports == 5_000
    await ex.after_full_exit(mint)
    assert rpc.closed == [mint]
    # the token-account rent came back, so the wallet is down by exactly the two recorded fees
    assert rpc.sol == 2 * SOL - f.fee_lamports - s.fee_lamports


async def test_live_buy_counts_rent_as_fee_when_it_cannot_be_measured():
    ex, jup, rpc = live_setup()
    rpc.rent_lookup_fails = True
    f = await ex.buy(new_mint(), int(0.1 * SOL), 300, 3.0)
    assert f.fee_lamports == 5_000 + RENT  # pessimistic: never under-reports cost


async def test_live_failed_swap_raises():
    ex, jup, rpc = live_setup()
    jup.mode = "fail"
    with pytest.raises(TradeFailed, match="failed to land"):
        await ex.buy(new_mint(), int(0.05 * SOL), 300, 3.0)


async def test_live_unknown_outcome_reconciled_from_chain():
    ex, jup, rpc = live_setup()
    mint = new_mint()
    jup.mode = "network_error"  # swap landed but the response was lost
    f = await ex.buy(mint, int(0.05 * SOL), 300, 3.0)
    assert f.token_amount == 500_000
    jup.mode = "network_error_no_effect"
    with pytest.raises(TradeFailed, match="no tokens arrived"):
        await ex.buy(new_mint(), int(0.05 * SOL), 300, 3.0)
    with pytest.raises(TradeFailed, match="tokens still in wallet"):
        await ex.sell(mint, 500_000, 500)


async def test_live_sell_never_sells_more_than_wallet_holds():
    ex, jup, rpc = live_setup()
    mint = new_mint()
    await ex.buy(mint, int(0.05 * SOL), 300, 3.0)
    s = await ex.sell(mint, 10**12, 500)
    assert s.token_amount == 500_000
    with pytest.raises(TradeFailed, match="no tokens"):
        await ex.sell(mint, 1, 500)
