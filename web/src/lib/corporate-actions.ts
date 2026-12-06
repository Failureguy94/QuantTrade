import type { CorporateActionEntry } from "@/lib/api/types";
import { formatMoney } from "@/lib/format";

type Described = Pick<CorporateActionEntry, "kind" | "value" | "currency_code">;

/** What a dividend or split was, in words: "$0.27 a share" or "4-for-1 split". */
export function describeCorporateAction(entry: Described): string {
  const value = Number(entry.value);
  if (entry.kind !== "SPLIT") return `${formatMoney(entry.value, entry.currency_code)} a share`;
  if (value >= 1) return `${value}-for-1 split`;
  return `1-for-${Number((1 / value).toFixed(4))} reverse split`;
}
