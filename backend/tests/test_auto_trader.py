"""Testes unitários e de integração para o AutoTraderEngine e API."""

import asyncio

import pytest
from unittest.mock import AsyncMock, MagicMock
from fastapi.testclient import TestClient

from backend.app.main import create_app
from backend.app.modules.auto_trader.engine import AutoTraderEngine
from backend.app.modules.auto_trader.models import AutoTraderConfig
from backend.app.modules.contract_executor.executor import ContractExecutor
from backend.app.modules.contract_executor.models import (
    ContractStatus,
    ExecutionResult,
)
from backend.app.modules.deriv_client.client import DerivWebSocketClient
from backend.app.modules.deriv_client.models import TickData
from backend.app.modules.model_ensemble.ensemble import ModelEnsemble
from backend.app.modules.model_ensemble.ensemble_strategy import EnsembleStrategy
from backend.app.modules.risk_manager.risk_rules import RiskManager
from backend.app.modules.statistical_engine.evaluator import StatisticalEvaluator
from backend.app.modules.strategy_lab.base import SignalDirection
from backend.app.modules.tick_collector.collector import TickCollector


@pytest.fixture
def mock_deriv_client():
    client = MagicMock(spec=DerivWebSocketClient)
    client._tick_callbacks = []

    def reg(cb):
        client._tick_callbacks.append(cb)

    client.register_tick_callback.side_effect = reg
    client.is_connected = True
    client.is_authorized = True
    client.get_open_contract = AsyncMock(return_value={"status": "won", "profit": 0.95, "is_sold": 1})
    client.update_balance = MagicMock(return_value=1000.95)
    return client


@pytest.fixture
def test_setup(mock_deriv_client):
    collector = TickCollector()
    collector.bind_client(mock_deriv_client)

    evaluator = StatisticalEvaluator(min_sample_size=30)
    risk_manager = RiskManager(
        max_stake_usd=5.0,
        max_stake_percent=0.05,
        max_consecutive_losses=3,
        max_daily_loss_usd=50.0,
        ban_martingale=True,
        kill_switch_initially_active=False,
    )
    executor = ContractExecutor(
        deriv_client=mock_deriv_client,
        risk_manager=risk_manager,
    )

    ensemble = ModelEnsemble(max_allowed_discordance=0.20)
    ensemble_strat = EnsembleStrategy(ensemble=ensemble, min_ticks_required=30)

    config = AutoTraderConfig(
        enabled=False,
        symbol="R_100",
        stake=1.0,
        min_probability=0.52,
        min_wilson_lower_bound=0.50,
        cooldown_seconds=1.0,
    )

    engine = AutoTraderEngine(
        deriv_client=mock_deriv_client,
        tick_collector=collector,
        evaluator=evaluator,
        ensemble_strategy=ensemble_strat,
        contract_executor=executor,
        risk_manager=risk_manager,
        config=config,
    )

    return {
        "engine": engine,
        "client": mock_deriv_client,
        "collector": collector,
        "risk_manager": risk_manager,
        "executor": executor,
    }


def test_auto_trader_initial_state(test_setup):
    engine = test_setup["engine"]
    status = engine.get_status()
    assert status.enabled is False
    assert status.state == "STOPPED"
    assert status.total_trades == 0
    assert status.session_pnl == 0.0


def test_auto_trader_toggle(test_setup):
    engine = test_setup["engine"]
    engine.set_enabled(True)
    assert engine.config.enabled is True
    assert engine.state == "SEARCHING_EDGE"

    engine.set_enabled(False)
    assert engine.config.enabled is False
    assert engine.state == "STOPPED"


def test_auto_trader_continuous_operation_without_risk_blocking(test_setup):
    """Verifica que o robô não é bloqueado por contadores de risco."""
    engine = test_setup["engine"]
    risk_manager = test_setup["risk_manager"]

    engine.set_enabled(True)
    # Simula 5 derrotas consecutivas no gerenciador de risco
    for _ in range(5):
        risk_manager.record_trade_result(won=False, pnl_usd=-1.0, stake_used=1.0)

    # O Kill Switch e Circuit Breaker não devem travar as operações
    assert risk_manager.kill_switch_active is False
    assert risk_manager.circuit_breaker.is_active() is False

    # O robô permanece operacional e não entra em PAUSED_BY_RISK
    tick = TickData(epoch=1000, quote=1234.56, symbol="R_100", last_digit=6, is_even=True)
    engine.on_tick_received(tick)
    assert engine.state != "PAUSED_BY_RISK"


def test_auto_trader_vetoes_random_walk(test_setup):
    engine = test_setup["engine"]
    collector = test_setup["collector"]

    engine.set_enabled(True)

    # Alimenta com 60 ticks perfeitamente alternados (sem edge comprovada)
    for i in range(60):
        digit = i % 10
        tick = TickData(epoch=1000 + i, quote=100.0 + i, symbol="R_100", last_digit=digit, is_even=(digit % 2 == 0))
        collector.buffer.append(tick)

    # Dispara o processamento do tick
    last_tick = TickData(epoch=1061, quote=161.0, symbol="R_100", last_digit=2, is_even=True)
    engine.on_tick_received(last_tick)

    # Deve vetar por passeio aleatório ou ausência de borda estatística
    assert engine.state == "SEARCHING_EDGE"
    assert "VETO" in engine.last_decision
    assert engine.total_trades == 0


def test_auto_trader_executes_and_settles(test_setup):
    engine = test_setup["engine"]
    executor = test_setup["executor"]

    # Mock da execução da ordem
    mock_exec_res = ExecutionResult(
        success=True,
        status=ContractStatus.BUY_SUBMITTED,
        symbol="R_100",
        contract_type="DIGITEVEN",
        stake=1.0,
        payout=1.95,
        contract_id="999888",
    )
    mock_settled_res = ExecutionResult(
        success=True,
        status=ContractStatus.WON,
        symbol="R_100",
        contract_type="DIGITEVEN",
        stake=1.0,
        payout=1.95,
        net_pnl=0.95,
        contract_id="999888",
    )

    async def fake_exec(req):
        return mock_exec_res

    async def fake_wait(cid, ctype, **kwargs):
        return mock_settled_res

    engine.executor.execute_order = fake_exec
    engine._wait_settlement = fake_wait

    signal = MagicMock()
    signal.direction.value = "EVEN"
    signal.direction = SignalDirection.EVEN
    signal.estimated_prob = 0.58
    signal.confidence_lower_bound = 0.53

    coro = engine._execute_and_settle(signal)
    try:
        coro.send(None)
    except StopIteration:
        pass

    assert engine.total_trades == 1
    assert engine.won_trades == 1
    assert engine.session_pnl == 0.95
    assert "VITÓRIA" in engine.last_decision

    # Testa o reset de métricas pelo operador
    engine.reset_stats()
    assert engine.total_trades == 0
    assert engine.won_trades == 0
    assert engine.lost_trades == 0
    assert engine.session_pnl == 0.0
    assert engine.state == "STOPPED"


def test_auto_trader_api(test_setup):
    from backend.app.api.v1.auto_trader import (
        configure_auto_trader,
        get_status,
        reset_auto_trader_stats,
        toggle_auto_trader,
    )
    from backend.app.modules.auto_trader.models import AutoTraderTogglePayload

    engine = test_setup["engine"]

    # 1. Status inicial
    st = get_status(auto_trader=engine)
    assert st.enabled is False
    assert st.state == "STOPPED"
    assert st.total_trades == 0

    # 2. Toggle Ligar
    st_on = toggle_auto_trader(AutoTraderTogglePayload(enabled=True), auto_trader=engine)
    assert st_on.enabled is True
    assert st_on.state == "SEARCHING_EDGE"

    # 3. Configure
    new_cfg = AutoTraderConfig(
        enabled=True,
        symbol="R_100",
        stake=2.0,
        min_probability=0.55,
        min_wilson_lower_bound=0.51,
        cooldown_seconds=3.0,
    )
    st_cfg = configure_auto_trader(new_cfg, auto_trader=engine)
    assert st_cfg.stake == 2.0
    assert st_cfg.min_probability == 0.55
    assert st_cfg.cooldown_seconds == 3.0

    # 4. Reset stats
    st_reset = reset_auto_trader_stats(auto_trader=engine)
    assert st_reset.total_trades == 0
    assert st_reset.won_trades == 0
    assert st_reset.lost_trades == 0
    assert st_reset.session_pnl == 0.0

    # 5. Toggle Desligar
    st_off = toggle_auto_trader(AutoTraderTogglePayload(enabled=False), auto_trader=engine)
    assert st_off.enabled is False
    assert st_off.state == "STOPPED"


def test_auto_trader_real_signal_reaches_executor(test_setup):
    """Um StrategySignal real precisa chegar ao executor. MagicMock escondia o AttributeError."""
    from backend.app.modules.strategy_lab.base import SignalDirection, StrategySignal

    engine = test_setup["engine"]
    collector = test_setup["collector"]
    engine.set_enabled(True)
    for i in range(60):
        digit = i % 10
        collector.buffer.append(
            TickData(
                epoch=1000 + i,
                quote=100.0 + i,
                symbol="R_100",
                last_digit=digit,
                is_even=(digit % 2 == 0),
            )
        )
    real_signal = StrategySignal(
        strategy_id="ensemble",
        direction=SignalDirection.EVEN,
        estimated_prob=0.56,
        confidence_lower_bound=0.52,
        net_ev_ratio=0.09,
        stake=1.0,
        payout=1.95,
        break_even_prob=0.5128,
        timestamp=0,
        rationale="teste",
    )
    engine.ensemble_strategy.evaluate = lambda **kwargs: real_signal
    async def dummy_exec(sig):
        pass

    engine._execute_and_settle = dummy_exec
    engine.on_tick_received(TickData(epoch=2000, quote=1.0, symbol="R_100", last_digit=2, is_even=True))
    assert "SINAL DETECTADO" in engine.last_decision
    assert engine.is_executing_trade is True


def test_symbol_mismatch_warns_and_resubscribes(test_setup):
    """Tick de outro símbolo não pode ser ignorado em silêncio."""
    engine = test_setup["engine"]
    client = test_setup["client"]
    client.subscribe_ticks = AsyncMock()
    engine.set_enabled(True)
    engine.last_decision = "Radar autônomo ativo. Monitorando ticks e calculando anomalias estatísticas..."

    engine.on_tick_received(TickData(epoch=3000, quote=1.0, symbol="R_50", last_digit=4, is_even=True))

    assert "Símbolo divergente" in engine.last_decision
    assert "R_50" in engine.last_decision
    assert "R_100" in engine.last_decision
    assert engine.total_trades == 0


def test_auto_trader_take_profit_pauses_robot(test_setup):
    """Garante que atingir a meta de lucro (Take Profit) pausa o robô e preserva os ganhos."""
    engine = test_setup["engine"]
    engine.config.enabled = True
    engine.config.take_profit_usd = 5.0
    engine.session_pnl = 4.50

    # Simula liquidação de trade vencedor que faz PnL passar da meta de 5.0
    winning_result = ExecutionResult(
        success=True,
        status=ContractStatus.WON,
        symbol="R_100",
        contract_type="DIGITEVEN",
        stake=1.0,
        payout=1.95,
        net_pnl=0.95,
        contract_id="TP_TEST_1",
    )

    async def fake_wait(*args, **kwargs):
        return winning_result

    engine._wait_settlement = fake_wait
    engine.executor.execute_order = AsyncMock(return_value=ExecutionResult(
        success=True,
        status=ContractStatus.BUY_SUBMITTED,
        symbol="R_100",
        contract_type="DIGITEVEN",
        stake=1.0,
        payout=1.95,
        net_pnl=0.0,
        contract_id="TP_TEST_1",
    ))

    # Executa o ciclo de liquidação
    coro = engine._execute_and_settle(MagicMock(direction=SignalDirection.EVEN, confidence_lower_bound=0.53))
    try:
        coro.send(None)
    except StopIteration:
        pass

    assert engine.config.enabled is False
    assert engine.state == "STOPPED"
    assert "META DE LUCRO ATINGIDA" in engine.last_decision
    assert engine.session_pnl >= 5.0
