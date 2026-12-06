import { describe, expect, it } from "vitest";

import { type BacktestConfiguration, backtestInstruments, backtestSubject } from "./types";

const base = {
  request: {} as BacktestConfiguration["request"],
  strategy: { id: "s", type: "EQUAL_WEIGHT", version: 1, parameters: {} },
  execution: { fill: "next bar open", adjustment_mode: "SPLIT_AND_DIVIDEND" },
};
const instrument = (symbol: string) => ({ id: symbol.toLowerCase(), symbol, currency: "USD" });

describe("backtest subjects", () => {
  it("handles a single instrument", () => {
    const config = { ...base, instrument: instrument("AAPL") };
    expect(backtestInstruments(config)).toEqual([instrument("AAPL")]);
    expect(backtestSubject(config)).toBe("AAPL");
  });

  it("lists a small basket and shortens a large one", () => {
    const small = { ...base, instruments: ["AAPL", "MSFT"].map(instrument) };
    expect(backtestSubject(small)).toBe("AAPL, MSFT");
    const large = { ...base, instruments: ["AAPL", "MSFT", "SPY", "QQQ", "IWM"].map(instrument) };
    expect(backtestSubject(large)).toBe("AAPL, MSFT, SPY +2");
    expect(backtestInstruments(large)).toHaveLength(5);
  });
});
