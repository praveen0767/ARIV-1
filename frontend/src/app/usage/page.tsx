"use client";

import { useQuery } from "@tanstack/react-query";
import { Badge } from "@/components/ui/badge";
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from "@/components/ui/card";
import { Table, TableBody, TableCell, TableHead, TableHeader, TableRow } from "@/components/ui/table";
import { recoveryApi } from "@/lib/api";
import { Activity, CheckCircle2, CircleDollarSign, FileClock, ShieldCheck } from "lucide-react";

function amountLabel(minor: number, currency: string) {
  if (currency === "USD") {
    return new Intl.NumberFormat("en-US", { style: "currency", currency: "USD" }).format(minor / 100);
  }
  return `${minor.toLocaleString()} minor units ${currency}`;
}

function StateBadge({ value }: { value: string | null }) {
  if (!value) return <Badge variant="outline">No ledger</Badge>;
  const style = value === "ACCEPTED" || value === "COMPLETED" || value === "RECONCILED"
    ? "bg-emerald-50 text-emerald-700 border-emerald-200"
    : value === "FAILED" || value === "DEAD_LETTERED"
      ? "bg-red-50 text-red-700 border-red-200"
      : "bg-amber-50 text-amber-700 border-amber-200";
  return <Badge variant="outline" className={style}>{value}</Badge>;
}

export default function UsageBillingPage() {
  const { data, isLoading, error } = useQuery({
    queryKey: ["usage-billing"],
    queryFn: recoveryApi.getUsageBilling,
    refetchInterval: 5_000,
    refetchIntervalInBackground: false,
  });

  const items = data?.items ?? [];
  const usdMinor = items.filter((item) => item.billable_eligible && item.currency === "USD")
    .reduce((sum, item) => sum + item.recovered_amount_minor, 0);
  const confirmed = items.filter((item) => item.provider_confirmed).length;
  const accepted = items.filter((item) => ["ACCEPTED", "RECONCILED"].includes(item.reporting_status ?? "")).length;

  return (
    <div className="space-y-6 animate-in fade-in duration-300">
      <header>
        <div className="flex items-center gap-2 text-xs font-semibold uppercase tracking-wider text-blue-700">
          <CircleDollarSign className="h-4 w-4" /> Outcome billing
        </div>
        <h1 className="mt-1 text-2xl font-bold text-slate-900">Usage Billing Evidence</h1>
        <p className="mt-1 max-w-4xl text-sm text-slate-600">
          Stripe meters bill eligible, provider-confirmed, action-attributed USD recoveries. Recovery execution remains on the configured Razorpay adapter.
          Meter API acceptance confirms receipt; it does not prove aggregation or invoice inclusion.
        </p>
      </header>

      <div className="grid grid-cols-1 gap-4 md:grid-cols-3">
        <Card>
          <CardHeader className="flex flex-row items-center justify-between pb-2">
            <CardTitle className="text-sm">Eligible USD usage</CardTitle><CircleDollarSign className="h-4 w-4 text-blue-600" />
          </CardHeader>
          <CardContent><div className="text-2xl font-bold">{amountLabel(usdMinor, "USD")}</div><p className="text-xs text-slate-500">Provider-observed amounts only</p></CardContent>
        </Card>
        <Card>
          <CardHeader className="flex flex-row items-center justify-between pb-2">
            <CardTitle className="text-sm">Confirmed outcomes</CardTitle><ShieldCheck className="h-4 w-4 text-emerald-600" />
          </CardHeader>
          <CardContent><div className="text-2xl font-bold">{confirmed}</div><p className="text-xs text-slate-500">Across {data?.total ?? 0} recorded outcomes</p></CardContent>
        </Card>
        <Card>
          <CardHeader className="flex flex-row items-center justify-between pb-2">
            <CardTitle className="text-sm">Stripe accepted</CardTitle><CheckCircle2 className="h-4 w-4 text-emerald-600" />
          </CardHeader>
          <CardContent><div className="text-2xl font-bold">{accepted}</div><p className="text-xs text-slate-500">Not invoice reconciliation</p></CardContent>
        </Card>
      </div>

      <Card>
        <CardHeader>
          <CardTitle>Recovery to billing trail</CardTitle>
          <CardDescription>Observed recovery → attribution → PostgreSQL ledger → durable Stripe outbox → meter event</CardDescription>
        </CardHeader>
        <CardContent>
          {isLoading ? <div className="py-10 text-center text-sm text-slate-500">Loading usage ledger…</div> : null}
          {error ? <div className="flex items-center gap-2 py-8 text-sm text-amber-800"><Activity className="h-4 w-4" />Backend or database is unavailable. The view will refresh automatically.</div> : null}
          {!isLoading && !error && items.length === 0 ? <div className="py-10 text-center text-sm text-slate-500">No recovery outcomes recorded for this account yet.</div> : null}
          {items.length > 0 ? (
            <Table>
              <TableHeader><TableRow>
                <TableHead>Provider recovery</TableHead><TableHead>Attribution</TableHead><TableHead>Baseline</TableHead>
                <TableHead>Eligibility</TableHead><TableHead>Ledger identity</TableHead><TableHead>Outbox / reporting</TableHead><TableHead>Stripe event</TableHead>
              </TableRow></TableHeader>
              <TableBody>{items.map((item) => (
                <TableRow key={item.outcome_id}>
                  <TableCell><div className="font-medium">{amountLabel(item.recovered_amount_minor, item.currency)}</div><div className="text-xs text-slate-500">{item.outcome_status} · {item.provider_confirmed ? "provider confirmed" : "not confirmed"}</div></TableCell>
                  <TableCell><div>{item.attribution_source}</div><div className="text-xs text-slate-500">Action {item.action_id?.slice(0, 8) ?? "—"}</div></TableCell>
                  <TableCell><span className="inline-flex items-center gap-1 text-xs text-slate-600"><FileClock className="h-3.5 w-3.5" />{item.baseline_status}</span></TableCell>
                  <TableCell><Badge variant="outline" className={item.billable_eligible ? "border-emerald-200 bg-emerald-50 text-emerald-700" : "border-slate-200 bg-slate-50 text-slate-600"}>{item.billable_eligible ? "Eligible" : "Not billable"}</Badge></TableCell>
                  <TableCell><div className="font-mono text-xs">{item.ledger_id?.slice(0, 12) ?? "—"}</div><div className="font-mono text-[10px] text-slate-500">{item.meter_event_identifier?.slice(0, 20) ?? "No ledger"}</div></TableCell>
                  <TableCell><StateBadge value={item.outbox_status} /><div className="mt-1 text-xs text-slate-500">{item.reporting_status ?? "—"}{item.outbox_attempt_count ? ` · ${item.outbox_attempt_count} attempts` : ""}</div></TableCell>
                  <TableCell><div className="font-mono text-xs">{item.stripe_meter_event_id ?? "—"}</div></TableCell>
                </TableRow>
              ))}</TableBody>
            </Table>
          ) : null}
        </CardContent>
      </Card>
      <p className="text-xs text-slate-500">Estimated or counterfactual incremental recovery is excluded from billable usage. Baseline status remains “Not experimentally validated” until a valid experiment proves otherwise.</p>
    </div>
  );
}
