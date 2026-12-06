"use client";

import Link from "next/link";
import { useRouter, useSearchParams } from "next/navigation";
import { useState } from "react";

import { Field, FormError, NativeSelect } from "@/components/field";
import { PageHeader } from "@/components/page-header";
import { ParameterList } from "@/components/parameter-form";
import { EmptyState, ErrorState, LoadingRows, Spinner } from "@/components/states";
import { Button, buttonVariants } from "@/components/ui/button";
import { Card, CardContent, CardHeader, CardTitle } from "@/components/ui/card";
import { Input } from "@/components/ui/input";
import {
  useInstruments,
  useRunBacktest,
  useStrategies,
  useStrategyTypes,
  useStrategyVersions,
} from "@/hooks/use-api";
import { errorMessage } from "@/lib/api/client";
import type { Instrument } from "@/lib/api/types";
import { strategyLabel } from "@/lib/format";

const MAX_BASKET = 20;

function isoDate(date: Date): string {
  return date.toISOString().slice(0, 10);
}

function yearsAgo(years: number): string {
  const date = new Date();
  date.setUTCFullYear(date.getUTCFullYear() - years);
  return isoDate(date);
}

function VersionSelect({
  strategyId,
  value,
  onChange,
}: {
  strategyId: string;
  value: string;
  onChange: (id: string) => void;
}) {
  const versions = useStrategyVersions(strategyId);
  const sorted = [...(versions.data ?? [])].sort((a, b) => b.version - a.version);
  const selected = sorted.find((version) => version.id === value) ?? sorted[0];
  return (
    <Field label="Version">
      {(props) => (
        <>
          <NativeSelect
            {...props}
            value={selected?.id ?? ""}
            disabled={versions.isPending}
            onChange={(event) => onChange(event.target.value)}
          >
            {sorted.map((version) => (
              <option key={version.id} value={version.id}>
                Version {version.version}
              </option>
            ))}
          </NativeSelect>
          {selected ? (
            <p className="text-xs text-muted-foreground">
              <ParameterList parameters={selected.parameters} />
            </p>
          ) : null}
        </>
      )}
    </Field>
  );
}

function BasketPicker({
  instruments,
  selected,
  onChange,
}: {
  instruments: Instrument[];
  selected: string[];
  onChange: (ids: string[]) => void;
}) {
  const currency = instruments.find((candidate) => candidate.id === selected[0])?.currency_code;
  return (
    <fieldset className="space-y-2">
      <legend className="text-sm font-medium">Instruments</legend>
      <p className="text-xs text-muted-foreground">
        Pick 2 to {MAX_BASKET} instruments priced in the same currency.
        {currency ? ` This basket is in ${currency}.` : ""}
      </p>
      <div className="grid max-h-64 gap-1 overflow-auto rounded-lg border p-2 sm:grid-cols-2">
        {instruments.map((candidate) => {
          const checked = selected.includes(candidate.id);
          const otherCurrency = Boolean(currency) && candidate.currency_code !== currency;
          return (
            <label
              key={candidate.id}
              className={`flex items-center gap-2 rounded px-1 py-0.5 text-sm ${otherCurrency ? "opacity-50" : ""}`}
            >
              <input
                type="checkbox"
                checked={checked}
                disabled={!checked && (otherCurrency || selected.length >= MAX_BASKET)}
                onChange={(event) =>
                  onChange(
                    event.target.checked
                      ? [...selected, candidate.id]
                      : selected.filter((id) => id !== candidate.id),
                  )
                }
              />
              <span>
                <span className="font-medium">{candidate.symbol}</span>{" "}
                <span className="text-muted-foreground">
                  {candidate.exchange.mic}, {candidate.currency_code}
                </span>
              </span>
            </label>
          );
        })}
      </div>
    </fieldset>
  );
}

export default function NewBacktestPage() {
  const params = useSearchParams();
  // Pages keep their state when revisited (cacheComponents), so start a fresh form
  // whenever the link that opened it asks for a different strategy or instrument.
  return <NewBacktestForm key={params.toString()} params={params} />;
}

function NewBacktestForm({ params }: { params: URLSearchParams }) {
  const router = useRouter();
  const strategies = useStrategies();
  const strategyTypes = useStrategyTypes();
  const instruments = useInstruments();
  const run = useRunBacktest();

  const [strategyId, setStrategyId] = useState(params.get("strategy") ?? "");
  const [versionId, setVersionId] = useState(params.get("version") ?? "");
  const [instrumentId, setInstrumentId] = useState(params.get("instrument") ?? "");
  const [basketIds, setBasketIds] = useState<string[]>(
    () => params.get("instruments")?.split(",").filter(Boolean) ?? [],
  );
  const [start, setStart] = useState(() => yearsAgo(3));
  const [end, setEnd] = useState(() => isoDate(new Date()));
  const [interval, setInterval] = useState<"1d" | "1wk" | "1mo">("1d");
  const [capital, setCapital] = useState("100000");
  const [commission, setCommission] = useState("5");
  const [slippage, setSlippage] = useState("2");
  const [positionSize, setPositionSize] = useState("100");
  const [allowShort, setAllowShort] = useState(false);
  const [fractional, setFractional] = useState(false);

  if (strategies.isPending || instruments.isPending || strategyTypes.isPending) {
    return <LoadingRows rows={6} />;
  }
  if (strategies.isError) {
    return <ErrorState error={strategies.error} onRetry={() => strategies.refetch()} />;
  }
  if (instruments.isError) {
    return <ErrorState error={instruments.error} onRetry={() => instruments.refetch()} />;
  }
  if (strategyTypes.isError) {
    return <ErrorState error={strategyTypes.error} onRetry={() => strategyTypes.refetch()} />;
  }
  if (strategies.data.items.length === 0) {
    return (
      <>
        <PageHeader back={{ href: "/backtests", label: "Backtests" }} title="New backtest" />
        <EmptyState
          title="Create a strategy first"
          description="A backtest runs one version of a strategy on one instrument, or on a basket."
          action={
            <Link href="/strategies" className={buttonVariants()}>
              Go to strategies
            </Link>
          }
        />
      </>
    );
  }

  const strategy =
    strategies.data.items.find((candidate) => candidate.id === strategyId) ??
    strategies.data.items[0];
  const instrument =
    instruments.data.items.find((candidate) => candidate.id === instrumentId) ??
    instruments.data.items[0];
  const resolvedVersion = versionId || strategy.latest_version?.id || "";
  const datesValid = start < end;
  const isBasket =
    strategyTypes.data.find((type) => type.type === strategy.strategy_type)?.universe === "BASKET";
  const basket = instruments.data.items.filter((candidate) => basketIds.includes(candidate.id));
  const currency = isBasket ? basket[0]?.currency_code : instrument?.currency_code;
  const subjectReady = isBasket ? basket.length >= 2 : Boolean(instrument);

  function submit(event: React.FormEvent) {
    event.preventDefault();
    if (!subjectReady || !resolvedVersion || !datesValid) return;
    run.mutate(
      {
        strategy_version_id: resolvedVersion,
        ...(isBasket
          ? { instrument_ids: basket.map((candidate) => candidate.id) }
          : { instrument_id: instrument?.id }),
        start,
        end,
        interval,
        initial_capital: capital,
        commission_bps: commission,
        slippage_bps: slippage,
        position_size: String(Number(positionSize) / 100),
        allow_short: allowShort && !isBasket,
        fractional_shares: fractional,
      },
      { onSuccess: (experiment) => router.push(`/backtests/${experiment.id}`) },
    );
  }

  return (
    <>
      <PageHeader
        back={{ href: "/backtests", label: "Backtests" }}
        title="New backtest"
        description="Signals use prices up to each bar and fill at the next bar's open."
      />
      <form onSubmit={submit} className="grid gap-6 lg:grid-cols-2">
        <Card>
          <CardHeader>
            <CardTitle>What to test</CardTitle>
          </CardHeader>
          <CardContent className="space-y-4">
            <Field label="Strategy">
              {(props) => (
                <NativeSelect
                  {...props}
                  value={strategy.id}
                  onChange={(event) => {
                    setStrategyId(event.target.value);
                    setVersionId("");
                  }}
                >
                  {strategies.data.items.map((candidate) => (
                    <option key={candidate.id} value={candidate.id}>
                      {candidate.name} ({strategyLabel(candidate.strategy_type)})
                    </option>
                  ))}
                </NativeSelect>
              )}
            </Field>
            <VersionSelect
              key={strategy.id}
              strategyId={strategy.id}
              value={resolvedVersion}
              onChange={setVersionId}
            />
            {isBasket ? (
              <BasketPicker
                instruments={instruments.data.items}
                selected={basket.map((candidate) => candidate.id)}
                onChange={setBasketIds}
              />
            ) : (
              <Field label="Instrument">
                {(props) => (
                  <NativeSelect
                    {...props}
                    value={instrument?.id ?? ""}
                    onChange={(event) => setInstrumentId(event.target.value)}
                  >
                    {instruments.data.items.map((candidate) => (
                      <option key={candidate.id} value={candidate.id}>
                        {candidate.symbol} · {candidate.name} ({candidate.exchange.mic},{" "}
                        {candidate.currency_code})
                      </option>
                    ))}
                  </NativeSelect>
                )}
              </Field>
            )}
            <div className="grid grid-cols-2 gap-4">
              <Field label="From">
                {(props) => (
                  <Input
                    {...props}
                    type="date"
                    required
                    value={start}
                    onChange={(event) => setStart(event.target.value)}
                  />
                )}
              </Field>
              <Field label="To" error={datesValid ? null : "Must be after the start date."}>
                {(props) => (
                  <Input
                    {...props}
                    type="date"
                    required
                    value={end}
                    onChange={(event) => setEnd(event.target.value)}
                  />
                )}
              </Field>
            </div>
            <Field label="Bars">
              {(props) => (
                <NativeSelect
                  {...props}
                  value={interval}
                  onChange={(event) => setInterval(event.target.value as typeof interval)}
                >
                  <option value="1d">Daily</option>
                  <option value="1wk">Weekly</option>
                  <option value="1mo">Monthly</option>
                </NativeSelect>
              )}
            </Field>
          </CardContent>
        </Card>

        <Card>
          <CardHeader>
            <CardTitle>Execution</CardTitle>
          </CardHeader>
          <CardContent className="space-y-4">
            <Field label={`Starting capital${currency ? ` (${currency})` : ""}`}>
              {(props) => (
                <Input
                  {...props}
                  type="number"
                  min="1"
                  step="any"
                  required
                  value={capital}
                  onChange={(event) => setCapital(event.target.value)}
                />
              )}
            </Field>
            <div className="grid grid-cols-2 gap-4">
              <Field label="Commission (bps)" hint="1 bp = 0.01% of the traded value.">
                {(props) => (
                  <Input
                    {...props}
                    type="number"
                    min="0"
                    max="1000"
                    step="any"
                    required
                    value={commission}
                    onChange={(event) => setCommission(event.target.value)}
                  />
                )}
              </Field>
              <Field label="Slippage (bps)" hint="How much worse than the open each fill is.">
                {(props) => (
                  <Input
                    {...props}
                    type="number"
                    min="0"
                    max="1000"
                    step="any"
                    required
                    value={slippage}
                    onChange={(event) => setSlippage(event.target.value)}
                  />
                )}
              </Field>
            </div>
            <Field
              label="Position size (% of equity)"
              hint={isBasket ? "Invested at each rebalance; the rest stays in cash." : undefined}
            >
              {(props) => (
                <Input
                  {...props}
                  type="number"
                  min="1"
                  max="100"
                  step="any"
                  required
                  value={positionSize}
                  onChange={(event) => setPositionSize(event.target.value)}
                />
              )}
            </Field>
            {isBasket ? (
              <p className="text-xs text-muted-foreground">
                Basket strategies are long-only.
              </p>
            ) : (
              <label className="flex items-start gap-2 text-sm">
                <input
                  type="checkbox"
                  className="mt-1"
                  checked={allowShort}
                  onChange={(event) => setAllowShort(event.target.checked)}
                />
                <span>
                  Allow short selling
                  <span className="block text-xs text-muted-foreground">
                    Sell signals open a short position instead of going to cash. No borrow cost is
                    charged.
                  </span>
                </span>
              </label>
            )}
            <label className="flex items-start gap-2 text-sm">
              <input
                type="checkbox"
                className="mt-1"
                checked={fractional}
                onChange={(event) => setFractional(event.target.checked)}
              />
              <span>
                Fractional shares
                <span className="block text-xs text-muted-foreground">
                  Otherwise quantities are rounded down to whole shares.
                </span>
              </span>
            </label>
          </CardContent>
        </Card>

        <div className="space-y-4 lg:col-span-2">
          <FormError message={run.error ? errorMessage(run.error) : null} />
          <Button
            type="submit"
            disabled={run.isPending || !datesValid || !resolvedVersion || !subjectReady}
          >
            {run.isPending ? <Spinner /> : null}
            Run backtest
          </Button>
        </div>
      </form>
    </>
  );
}
