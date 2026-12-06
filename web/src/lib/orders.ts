import type { Order } from "@/lib/api/types";

/** Orders that can still fill: the server keeps working them and they can be cancelled. */
export function isWorking(order: Pick<Order, "status">): boolean {
  return order.status === "OPEN" || order.status === "PARTIALLY_FILLED";
}
