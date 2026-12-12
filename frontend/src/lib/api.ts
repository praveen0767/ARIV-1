import type { DashboardData, FullCaseDetail, RecentCase, SimilarCase, OperationalActivityItem, UsageBillingItem } from "./types";

export class ApiRequestError extends Error {
  constructor(public readonly status: number) {
    super(`API request failed with HTTP ${status}.`);
    this.name = "ApiRequestError";
  }
}

export class ApiResponseError extends Error {
  constructor(message = "API returned an invalid response.") {
    super(message);
    this.name = "ApiResponseError";
  }
}

/**
 * Frontend API client.
 * Note: All requests go through the Next.js proxy route (/api/proxy/v1/...)
 * which attaches the HMAC signature server-side securely.
 */

export const fetchProxy = async <T>(endpoint: string, init?: RequestInit): Promise<T> => {
  // endpoint should start with /v1/...
  const url = `/api/proxy${endpoint}`;
  const response = await fetch(url, {
    ...init,
    headers: {
      "Content-Type": "application/json",
      ...init?.headers,
    },
  });

  if (!response.ok) throw new ApiRequestError(response.status);

  try {
    return await response.json() as T;
  } catch {
    throw new ApiResponseError("API returned invalid JSON.");
  }
};

const isRecord = (value: unknown): value is Record<string, unknown> =>
  typeof value === "object" && value !== null && !Array.isArray(value);

const isFiniteNumber = (value: unknown): value is number =>
  typeof value === "number" && Number.isFinite(value);

const hasFiniteNumbers = (value: Record<string, unknown>, fields: string[]) =>
  fields.every((field) => isFiniteNumber(value[field]));

function validateDashboardData(value: unknown): DashboardData {
  const valid = isRecord(value)
    && typeof value.tenant_id === "string"
    && isRecord(value.kpis)
    && hasFiniteNumbers(value.kpis, [
      "revenue_at_risk",
      "eligible_recovery",
      "attempted_recovery",
      "recovered_revenue",
      "estimated_incremental_recovery",
      "recovery_rate_pct",
    ])
    && typeof value.kpis.is_estimate === "boolean"
    && typeof value.kpis.label === "string"
    && (value.kpis.observed_treatment_recovery === undefined || isFiniteNumber(value.kpis.observed_treatment_recovery))
    && (value.kpis.observed_control_recovery === undefined || isFiniteNumber(value.kpis.observed_control_recovery))
    && Array.isArray(value.funnel)
    && value.funnel.every((entry) => isRecord(entry)
      && typeof entry.stage === "string"
      && isFiniteNumber(entry.amount)
      && isFiniteNumber(entry.count)
      && typeof entry.badge === "string")
    && Array.isArray(value.action_performance)
    && value.action_performance.every((entry) => isRecord(entry)
      && typeof entry.action_type === "string"
      && hasFiniteNumbers(entry, [
        "cases", "attempts", "successes", "failures", "recovered_amount",
        "estimated_incremental_value", "failure_rate_pct",
      ]))
    && Array.isArray(value.recent_cases)
    && value.recent_cases.every((entry) => isRecord(entry)
      && typeof entry.case_id === "string"
      && typeof entry.domain === "string"
      && typeof entry.case_type === "string"
      && typeof entry.status === "string"
      && typeof entry.outcome_status === "string"
      && typeof entry.recovery_source === "string"
      && hasFiniteNumbers(entry, ["amount_minor", "recovered_amount_minor"])
      && (entry.created_at === null || (typeof entry.created_at === "string" && Number.isFinite(Date.parse(entry.created_at)))))
    && (value.recent_activity === undefined || (Array.isArray(value.recent_activity)
      && value.recent_activity.every((entry) => isRecord(entry)
        && typeof entry.id === "string"
        && typeof entry.timestamp === "string"
        && Number.isFinite(Date.parse(entry.timestamp))
        && typeof entry.event_type === "string"
        && typeof entry.icon === "string"
        && typeof entry.human_readable_message === "string"
        && typeof entry.status === "string"
        && ["info", "success", "warning", "error"].includes(String(entry.severity))
        && (entry.case_id === undefined || entry.case_id === null || typeof entry.case_id === "string")
        && (entry.action_id === undefined || entry.action_id === null || typeof entry.action_id === "string")
        && (entry.metadata === undefined || (isRecord(entry.metadata)
          && (entry.metadata.provider_resource_id === undefined
            || entry.metadata.provider_resource_id === null
            || typeof entry.metadata.provider_resource_id === "string"))))));

  if (!valid) {
    throw new ApiResponseError("Dashboard API returned data in an unexpected format.");
  }
  return value as unknown as DashboardData;
}

export const recoveryApi = {
  getDashboard: async () => validateDashboardData(await fetchProxy<unknown>("/v1/recovery/dashboard")),
  getCases: (params?: { limit?: number; offset?: number; status?: string }) => {
    const search = new URLSearchParams();
    if (params?.limit) search.set("limit", String(params.limit));
    if (params?.offset) search.set("offset", String(params.offset));
    if (params?.status) search.set("status", params.status);
    const qs = search.toString();
    return fetchProxy<RecentCase[]>(`/v1/recovery/cases${qs ? `?${qs}` : ""}`);
  },
  getCaseDetail: (caseId: string) => fetchProxy<FullCaseDetail>(`/v1/recovery/cases/${caseId}/full`),
  getSimilarCases: (caseId: string) => fetchProxy<SimilarCase[]>(`/v1/recovery/cases/${caseId}/similar`),
  getActivity: (params?: { limit?: number; caseId?: string }) => {
    const search = new URLSearchParams();
    if (params?.limit) search.set("limit", String(params.limit));
    if (params?.caseId) search.set("case_id", params.caseId);
    const qs = search.toString();
    return fetchProxy<OperationalActivityItem[]>(`/v1/recovery/activity${qs ? `?${qs}` : ""}`);
  },
  seedDemo: () => fetchProxy<{ status: string; seeded_count: number; case_ids?: string[] }>("/v1/recovery/demo/seed", { method: "POST" }),
  getSystemHealth: () => fetchProxy<Record<string, unknown>>("/v1/health/dependencies"),
  getRouteHealth: () => fetchProxy<{
    status: string;
    corridors: Array<{
      corridor: string;
      status: string;
      failure_rate: number;
      degradation_score: number;
      recommended_mitigation: string;
    }>;
  }>("/v1/routes/health"),
  getUsageBilling: () => fetchProxy<{ items: UsageBillingItem[]; total: number }>("/v1/usage-billing/ledger"),
};
