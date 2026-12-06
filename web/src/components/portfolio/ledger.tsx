"use client";

import { CheckCircle2, RefreshCw, XCircle } from "lucide-react";
import { toast } from "sonner";

import { EmptyState, ErrorState, LoadingRows } from "@/components/states";
import { Button } from "@/components/ui/button";
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from "@/components/ui/card";
import {
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableHeader,
  TableRow,
} from "@/components/ui/table";
import {
  useApplyCorporateActions,
  useCorporateActions,
  useInstruments,
  useLedger,
  useLedgerBalances,
  useTrades,
} from "@/hooks/use-api";
import { errorMessage } from "@/lib/api/client";
import type { Portfolio } from "@/lib/api/types";
import { describeCorporateAction } from "@/lib/corporate-actions";
import {
  formatDate,
  formatDateTime,
  formatMoney,
  formatNumber,
  humanize,
  toNumber,
} from "@/lib/format";

function Check({ ok, children }: { ok: boolean; children: React.ReactNode }) {
  const Icon = ok ? CheckCircle2 : XCircle;
  return (
    <p className="flex items-center gap-2 text-sm">
      <Icon className={`size-4 ${ok ? "text-emerald-600" : "text-destructive"}`} aria-hidden />
      {children}
    </p>
  );
}

export function PortfolioTrades({ portfolio }: { portfolio: Portfolio }) {
  const trades = useTrades(portfolio.id);
  const instruments = useInstruments();
  const currency = portfolio.base_currency;
  const symbols = new Map(
    (instruments.data?.items ?? []).map((instrument) => [instrument.id, instrument.symbol]),
  );

  if (trades.isPending) return <LoadingRows />;
  if (trades.isError) return <ErrorState error={trades.error} onRetry={() => trades.refetch()} />;
  if (trades.data.items.length === 0) {
    return <EmptyState title="No fills yet" description="Fills appear here when orders execute." />;
  }
  return (
    <div className="overflow-x-auto rounded-lg border">
      <Table>
        <TableHeader>
          <TableRow>
            <TableHead>Executed</TableHead>
            <TableHead>Trade</TableHead>
            <TableHead className="text-right">Quantity</TableHead>
            <TableHead className="text-right">Price</TableHead>
            <TableHead className="text-right">Value</TableHead>
            <TableHead className="text-right">Commission</TableHead>
          </TableRow>
        </TableHeader>
        <TableBody>
          {trades.data.items.map((trade) => (
            <TableRow key={trade.id}>
              <TableCell className="whitespace-nowrap">{formatDateTime(trade.executed_at)}</TableCell>
              <TableCell className="font-medium">
                {humanize(trade.side)} {symbols.get(trade.instrument_id) ?? "…"}
              </TableCell>
              <TableCell className="text-right tabular-nums">
                {formatNumber(trade.quantity, 4)}
              </TableCell>
              <TableCell className="text-right tabular-nums">
                {formatMoney(trade.fill_price, trade.currency_code)}
              </TableCell>
              <TableCell className="text-right tabular-nums">
                {formatMoney(
                  (toNumber(trade.quantity) ?? 0) *
                    (toNumber(trade.fill_price) ?? 0) *
                    (toNumber(trade.fx_rate) ?? 1),
                  currency,
                )}
                {trade.currency_code !== currency ? (
                  <span className="block text-xs text-muted-foreground">
                    at {Number(trade.fx_rate)} {currency}/{trade.currency_code}
                  </span>
                ) : null}
              </TableCell>
              <TableCell className="text-right tabular-nums">
                {formatMoney(trade.commission, trade.currency_code)}
              </TableCell>
            </TableRow>
          ))}
        </TableBody>
      </Table>
    </div>
  );
}

export function PortfolioCorporateActions({ portfolio }: { portfolio: Portfolio }) {
  const actions = useCorporateActions(portfolio.id);
  const apply = useApplyCorporateActions(portfolio.id);
  const currency = portfolio.base_currency;

  return (
    <Card>
      <CardHeader className="flex flex-row items-start justify-between gap-4">
        <div className="space-y-1.5">
          <CardTitle>Dividends and splits</CardTitle>
          <CardDescription>
            Applied to the shares held at the start of each ex-date. A short position pays the
            dividend. Checked every few hours.
          </CardDescription>
        </div>
        <Button
          variant="outline"
          size="sm"
          disabled={apply.isPending}
          onClick={() =>
            apply.mutate(undefined, {
              onSuccess: () => toast.success("Dividends and splits are up to date"),
              onError: (error) => toast.error(errorMessage(error)),
            })
          }
        >
          <RefreshCw className={`size-4 ${apply.isPending ? "animate-spin" : ""}`} aria-hidden />
          Check now
        </Button>
      </CardHeader>
      <CardContent>
        {actions.isPending ? (
          <LoadingRows rows={2} />
        ) : actions.isError ? (
          <ErrorState error={actions.error} onRetry={() => actions.refetch()} />
        ) : actions.data.length === 0 ? (
          <EmptyState
            title="No dividends or splits yet"
            description="They appear here once an instrument you held goes ex-dividend or splits."
          />
        ) : (
          <div className="overflow-x-auto rounded-lg border">
            <Table aria-label="Dividends and splits">
              <TableHeader>
                <TableRow>
                  <TableHead>Ex-date</TableHead>
                  <TableHead>Action</TableHead>
                  <TableHead className="text-right">Shares held</TableHead>
                  <TableHead className="text-right">Cash</TableHead>
                </TableRow>
              </TableHeader>
              <TableBody>
                {actions.data.map((entry) => {
                  const amount = toNumber(entry.amount) ?? 0;
                  return (
                    <TableRow key={entry.id}>
                      <TableCell className="whitespace-nowrap">{formatDate(entry.ex_date)}</TableCell>
                      <TableCell>
                        <span className="font-medium">
                          {entry.symbol} {humanize(entry.kind).toLowerCase()}
                        </span>
                        <span className="block text-xs text-muted-foreground">
                          {describeCorporateAction(entry)}
                        </span>
                      </TableCell>
                      <TableCell className="text-right tabular-nums">
                        {formatNumber(entry.quantity, 4)}
                      </TableCell>
                      <TableCell
                        className={`text-right tabular-nums ${amount < 0 ? "text-destructive" : ""}`}
                      >
                        {entry.kind === "SPLIT" ? "—" : formatMoney(amount, currency)}
                        {entry.kind === "DIVIDEND" && entry.currency_code !== currency ? (
                          <span className="block text-xs text-muted-foreground">
                            at {Number(entry.fx_rate)} {currency}/{entry.currency_code}
                          </span>
                        ) : null}
                      </TableCell>
                    </TableRow>
                  );
                })}
              </TableBody>
            </Table>
          </div>
        )}
      </CardContent>
    </Card>
  );
}

export function PortfolioLedger({ portfolio }: { portfolio: Portfolio }) {
  const balances = useLedgerBalances(portfolio.id);
  const journal = useLedger(portfolio.id);
  const currency = portfolio.base_currency;

  return (
    <div className="space-y-6">
      <Card>
        <CardHeader>
          <CardTitle>Balances</CardTitle>
          <CardDescription>
            Every cash movement and fill is posted as a balanced double entry. Debits are positive,
            credits negative.
          </CardDescription>
        </CardHeader>
        <CardContent>
          {balances.isPending ? (
            <LoadingRows rows={3} />
          ) : balances.isError ? (
            <ErrorState error={balances.error} onRetry={() => balances.refetch()} />
          ) : (
            <div className="grid gap-6 md:grid-cols-2">
              <dl className="text-sm">
                {Object.entries(balances.data.balances as Record<string, string>).map(
                  ([account, amount]) => (
                    <div key={account} className="flex justify-between border-b py-2 last:border-b-0">
                      <dt className="text-muted-foreground">{humanize(account)}</dt>
                      <dd className="tabular-nums">{formatMoney(amount, currency)}</dd>
                    </div>
                  ),
                )}
              </dl>
              <div className="space-y-2">
                <Check ok={balances.data.is_balanced}>
                  {balances.data.is_balanced
                    ? "Debits and credits sum to zero"
                    : "Debits and credits do not sum to zero"}
                </Check>
                <Check ok={balances.data.is_reconciled}>
                  {balances.data.is_reconciled
                    ? "Ledger matches the portfolio's cash and positions"
                    : `Ledger differs from the portfolio: cash by ${formatMoney(balances.data.cash_difference, currency)}, positions by ${formatMoney(balances.data.securities_difference, currency)}`}
                </Check>
              </div>
            </div>
          )}
        </CardContent>
      </Card>

      <Card>
        <CardHeader>
          <CardTitle>Journal</CardTitle>
          <CardDescription>Newest first.</CardDescription>
        </CardHeader>
        <CardContent>
          {journal.isPending ? (
            <LoadingRows />
          ) : journal.isError ? (
            <ErrorState error={journal.error} onRetry={() => journal.refetch()} />
          ) : journal.data.items.length === 0 ? (
            <EmptyState title="No ledger entries yet" />
          ) : (
            <div className="overflow-x-auto rounded-lg border">
              <Table>
                <TableHeader>
                  <TableRow>
                    <TableHead>#</TableHead>
                    <TableHead>When</TableHead>
                    <TableHead>Transaction</TableHead>
                    <TableHead>Account</TableHead>
                    <TableHead className="text-right">Debit</TableHead>
                    <TableHead className="text-right">Credit</TableHead>
                  </TableRow>
                </TableHeader>
                <TableBody>
                  {journal.data.items.flatMap((transaction) =>
                    transaction.entries.map((entry, index) => {
                      const amount = toNumber(entry.amount) ?? 0;
                      return (
                        <TableRow key={`${transaction.id}-${entry.line_number}`}>
                          <TableCell className="text-muted-foreground">
                            {index === 0 ? transaction.sequence : ""}
                          </TableCell>
                          <TableCell className="whitespace-nowrap">
                            {index === 0 ? formatDateTime(transaction.occurred_at) : ""}
                          </TableCell>
                          <TableCell>
                            {index === 0 ? (
                              <>
                                <span className="font-medium">{humanize(transaction.kind)}</span>
                                {transaction.description ? (
                                  <span className="block text-xs text-muted-foreground">
                                    {transaction.description}
                                  </span>
                                ) : null}
                              </>
                            ) : null}
                          </TableCell>
                          <TableCell>{humanize(entry.account)}</TableCell>
                          <TableCell className="text-right tabular-nums">
                            {amount > 0 ? formatMoney(amount, currency) : ""}
                          </TableCell>
                          <TableCell className="text-right tabular-nums">
                            {amount < 0 ? formatMoney(-amount, currency) : ""}
                          </TableCell>
                        </TableRow>
                      );
                    }),
                  )}
                </TableBody>
              </Table>
            </div>
          )}
        </CardContent>
      </Card>
    </div>
  );
}
