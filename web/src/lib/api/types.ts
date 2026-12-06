import type { components } from "./schema";

type Schemas = components["schemas"];

export type User = Schemas["UserRead"];
export type Instrument = Schemas["MarketDataInstrumentRead"];
export type HistoricalData = Schemas["HistoricalDataResponse"];
export type Candle = Schemas["HistoricalCandleRead"];
export type StrategyType = Schemas["StrategyTypeRead"];
export type Strategy = Schemas["StrategyRead"];
export type StrategyVersion = Schemas["StrategyVersionRead"];
export type BacktestRequest = Schemas["BacktestRequest"];
export type ExperimentSummary = Schemas["ExperimentSummary"];
export type Experiment = Schemas["ExperimentRead"];
export type Portfolio = Schemas["PortfolioRead"];
export type Valuation = Schemas["PortfolioValuationRead"];
export type Position = Schemas["PositionRead"];
export type Order = Schemas["OrderRead"];
export type OrderDetail = Schemas["OrderDetailRead"];
export type Trade = Schemas["TradeRead"];
export type LedgerTransaction = Schemas["LedgerTransactionRead"];
export type LedgerBalances = Schemas["LedgerBalancesRead"];
export type CorporateActionEntry = Schemas["CorporateActionEntryRead"];
export type EquitySnapshot = Schemas["EquitySnapshotRead"];
export type RiskReport = Schemas["RiskReportRead"];
export type RiskReportCreate = Schemas["RiskReportCreate"];

/** The API stores results as JSON; these are the shapes it writes. */

export type BacktestMetrics = {
  bars: number;
  total_return: number | null;
  cagr: number | null;
  annualized_volatility: number | null;
  sharpe_ratio: number | null;
  sortino_ratio: number | null;
  max_drawdown: number | null;
  max_drawdown_duration_bars: number | null;
  calmar_ratio: number | null;
  closed_trades: number;
  win_rate: number | null;
  profit_factor: number | null;
  average_trade_return: number | null;
  exposure: number | null;
  benchmark_buy_and_hold_return: number | null;
  /** Basket runs only. */
  rebalances?: number;
  fills?: number;
};

/** A single-instrument run reports ``position``; a basket run ``positions`` by symbol. */
export type EquityPoint = {
  timestamp: string;
  equity: string;
  position?: string;
  positions?: Record<string, string>;
};

export type BasketFill = {
  timestamp: string;
  symbol: string;
  side: "BUY" | "SELL";
  quantity: string;
  price: string;
  commission: string;
};

export type BacktestTrade = {
  side: string;
  quantity: string;
  entry_time: string;
  entry_price: string;
  exit_time: string | null;
  exit_price: string | null;
  bars_held: number;
  commission: string;
  pnl: string;
  return_pct: number;
  is_open: boolean;
};

export type BacktestResults = {
  metrics: BacktestMetrics;
  final_equity: string;
  total_commission: string;
  total_slippage: string;
  equity_curve: EquityPoint[];
  trades: BacktestTrade[];
  /** Basket runs only: the instruments, and every rebalancing fill. */
  assets?: string[];
  fills?: BasketFill[];
  warnings: string[];
  data: {
    bars: number;
    first_bar: string;
    last_bar: string;
    provider: string;
    currency: string;
    instruments?: { symbol: string; bars: number }[];
  };
};

export type BacktestInstrument = { id: string; symbol: string; currency: string };

export type BacktestConfiguration = {
  request: BacktestRequest;
  strategy: { id: string; type: string; version: number; parameters: Record<string, unknown> };
  /** Single-instrument runs. */
  instrument?: BacktestInstrument;
  /** Basket runs. */
  instruments?: BacktestInstrument[];
  execution: { fill: string; adjustment_mode: string };
};

export type RiskResults = {
  subject: "PORTFOLIO" | "EXPERIMENT";
  method: string;
  confidence_level: number;
  horizon_periods: number;
  observations: number;
  value_at_risk: number;
  expected_shortfall: number;
  value_at_risk_amount: string;
  expected_shortfall_amount: string;
  portfolio_value: string;
  annualized_volatility: number | null;
  mean_period_return: number;
  worst_period_return: number;
  best_period_return: number;
  max_drawdown: number;
  currency?: string;
  as_of: string;
  cash_weight?: number;
  positions?: { instrument_id: string; symbol: string; weight: number; market_value: string }[];
  warnings?: string[];
};

export function backtestResults(experiment: Experiment): BacktestResults | null {
  return (experiment.results as BacktestResults | null | undefined) ?? null;
}

export function backtestConfiguration(
  experiment: Pick<ExperimentSummary, "configuration">,
): BacktestConfiguration {
  return experiment.configuration as unknown as BacktestConfiguration;
}

/** The instrument(s) a backtest ran on: one, or the whole basket. */
export function backtestInstruments(config: BacktestConfiguration): BacktestInstrument[] {
  return config.instruments ?? (config.instrument ? [config.instrument] : []);
}

/** "AAPL", or "AAPL, MSFT, SPY" for a basket (shortened past three). */
export function backtestSubject(config: BacktestConfiguration): string {
  const symbols = backtestInstruments(config).map((instrument) => instrument.symbol);
  if (symbols.length <= 3) return symbols.join(", ");
  return `${symbols.slice(0, 3).join(", ")} +${symbols.length - 3}`;
}

export function riskResults(report: RiskReport): RiskResults {
  return report.results as unknown as RiskResults;
}
