// Response shapes of GET /api/schedule/overview (operator_api/schedule_routes.py).

export type BlockerCategoryKey =
  | "qc_hold"
  | "late_order"
  | "material_po"
  | "waiting_on_people"
  | "overdue_task";

export type BlockerSeverityKey = "critical" | "high" | "medium";
export type AreaKindKey = "department" | "planner_plan" | "mc_project";
export type BlockerGroupKey = "active" | "stale";

export interface ScheduleTaskThroughput {
  closed_7d: number | null;
  closed_prior_7d: number | null;
  opened_7d: number | null;
  opened_prior_7d: number | null;
  mc_closed_7d: number | null;
  mc_closed_prior_7d: number | null;
  mc_opened_7d: number | null;
  mc_opened_prior_7d: number | null;
  planner_closed_7d: number | null;
  planner_closed_prior_7d: number | null;
  planner_opened_7d: number | null;
  planner_opened_prior_7d: number | null;
  note?: string | null;
}

export interface ScheduleSalesOrderThroughput {
  closed_7d: number | null;
  closed_prior_7d: number | null;
  opened_7d: number | null;
  opened_prior_7d: number | null;
  note?: string | null;
}

export interface ScheduleProductionSnapshot {
  open_batches: number | null;
  active_holds: number | null;
  by_status: Record<string, number>;
  note?: string | null;
  stale_unmade_batches?: number | null;
  older_holds?: number | null;
}

export interface ScheduleProductionProgress {
  batches_made_7d: number | null;
  batches_made_prior_7d: number | null;
  runs_done_7d: number | null;
  runs_done_prior_7d: number | null;
  orders_shipped_7d: number | null;
  orders_shipped_prior_7d: number | null;
  shipments_7d: number | null;
  shipments_prior_7d: number | null;
  receipts_7d: number | null;
  receipts_prior_7d: number | null;
  note?: string | null;
}

export interface ScheduleThroughput {
  window_days: number;
  tasks: ScheduleTaskThroughput;
  sales_orders: ScheduleSalesOrderThroughput;
  production: ScheduleProductionSnapshot;
  progress?: ScheduleProductionProgress | null;
}

export interface ScheduleOpenBacklog {
  open_orders_count: number;
  live_orders_count: number;
  stale_orders_count: number;
  nothing_outstanding_count: number;
  past_required_date_count: number;
  missing_required_date_count: number;
  usd_amount: string | null;
  usd_order_count: number;
  cad_amount: string | null;
  cad_order_count: number;
  other_currency_order_count: number;
  missing_value_or_currency_count: number;
  functional_currency: string;
  functional_cad_amount: string | null;
  applied_usd_to_cad_rate: string | null;
  fx_rate_as_of: string | null;
  fx_rate_source: string | null;
  missing_fx_rate_order_count: number;
  note?: string | null;
  to_ship_count?: number;
  active_count?: number;
  /** the catalogue measure late_orders (null: not read now) */
  late_active_count?: number | null;
  late_left_out?: { parameter: string; says: string; n?: number | null }[];
  late_definition?: string | null;
  due_soon_count?: number;
  undated_active_count?: number;
  undated_reason?: string | null;
}

export interface ScheduleBlockerItem {
  blocker_id: string;
  category: BlockerCategoryKey;
  severity: BlockerSeverityKey;
  title: string;
  record_label: string;
  handle?: string | null;
  open_url: string;
  external_url?: string | null;
  external_label?: string | null;
  system: string;
  age_days: number | null;
  due_date?: string | null;
  owner_name?: string | null;
  owner_department?: string | null;
  area?: string | null;
  kind?: string | null;
  state?: string | null;
  why: string;
  value?: string | null;
  currency?: string | null;
  last_activity?: string | null;
  stale?: boolean;
  production?: boolean;
  impact?: string | null;
}

export interface ScheduleBlockerSummary {
  total_blockers: number;
  by_category: Record<string, number>;
  oldest_blocker_days: number | null;
  median_wait_days: number | null;
  matters_measured: boolean;
  matters_note?: string | null;
  stale_blockers?: number;
  stale_by_category?: Record<string, number>;
  production_blockers?: number;
  stale_after_days?: number;
  production_departments?: string[];
}

export interface ScheduleAreaSummary {
  area_id: string;
  area_name: string;
  area_kind: AreaKindKey;
  closed_7d: number | null;
  opened_7d: number | null;
  open_blockers: number;
  oldest_blocker_days: number | null;
  median_wait_days: number | null;
  open_url?: string | null;
  note?: string | null;
}

export type RunCheckState = "ok" | "wait" | "blocked" | "unknown";
export type RunVerdict = "done" | "ready" | "waiting" | "blocked" | "unchecked";
export type RunWeek = "behind" | "this" | "next";

export interface ScheduleRunCheck {
  key: "bulk" | "qc" | "materials";
  state: RunCheckState;
  label: string;
}

export interface ScheduleRun {
  run_id: string;
  kind: "fill_pack" | "bulk";
  code: string;
  product?: string | null;
  item_code?: string | null;
  scheduled_date: string;
  week: RunWeek;
  status: string;
  made: boolean;
  made_date?: string | null;
  verdict: RunVerdict;
  verdict_label: string;
  checks: ScheduleRunCheck[];
  batch_code?: string | null;
  handle?: string | null;
  open_url: string;
  days_behind?: number | null;
  waiting_runs?: string[];
  order_ref?: string | null;
}

export interface ScheduleRunSummary {
  week_start: string;
  week_end: string;
  next_week_end: string;
  this_week: number;
  this_week_done: number;
  this_week_ready: number;
  this_week_waiting: number;
  this_week_blocked: number;
  this_week_unchecked: number;
  next_week: number;
  behind: number;
  materials_recorded: number;
  materials_runs: number;
  note?: string | null;
  replanned?: number;
  older_unmade?: number;
}

export interface ScheduleQcHold {
  batch_code: string;
  product?: string | null;
  made_date?: string | null;
  days_waiting?: number | null;
  stale: boolean;
  waiting_runs: string[];
  order_ref?: string | null;
  handle?: string | null;
  open_url: string;
  blocked_orders?: string[];
  checked_by?: string | null;
  tested_by?: string | null;
}

export interface ScheduleOrderAtRisk {
  order_number: string;
  customer: string;
  risk: "late" | "due_soon" | "undated";
  required_date?: string | null;
  order_date?: string | null;
  days?: number | null;
  last_activity?: string | null;
  stale: boolean;
  value?: string | null;
  currency?: string | null;
  salesperson?: string | null;
  why: string;
  handle?: string | null;
  open_url: string;
  external_url?: string | null;
}

export interface ScheduleInboundPo {
  po_number: string;
  supplier: string;
  order_date?: string | null;
  expected_date?: string | null;
  expected_basis?: string | null;
  days_to_expected?: number | null;
  late: boolean;
  stale: boolean;
  value?: string | null;
  currency?: string | null;
  purchaser?: string | null;
  handle?: string | null;
  open_url: string;
}

export interface ScheduleInboundReceipt {
  receipt_number: string;
  received_date?: string | null;
  supplier?: string | null;
  po_number?: string | null;
  system: string;
  handle?: string | null;
  open_url: string;
}

export interface ScheduleInbound {
  open_pos: number;
  late: number;
  due_in_window: number;
  no_date: number;
  no_date_active: number;
  received_7d: number;
  pos: ScheduleInboundPo[];
  receipts: ScheduleInboundReceipt[];
  note?: string | null;
}

export interface ScheduleOverviewResponse {
  as_of: string;
  mc_goals_url: string;
  throughput: ScheduleThroughput;
  open_backlog: ScheduleOpenBacklog;
  blocker_summary: ScheduleBlockerSummary;
  blockers: ScheduleBlockerItem[];
  areas: ScheduleAreaSummary[];
  data_notes: string[];
  total: number;
  limit: number;
  offset: number;
  has_more: boolean;
  group?: BlockerGroupKey;
  runs?: ScheduleRun[];
  run_summary?: ScheduleRunSummary | null;
  qc_holds?: ScheduleQcHold[];
  orders?: ScheduleOrderAtRisk[];
  orders_total?: number;
  inbound?: ScheduleInbound | null;
}
