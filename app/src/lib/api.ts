// The one client for operator_api (operator_api/openapi.json). Same-origin
// /api/* (Caddy in production, a Next rewrite in development).
// Split into pure domain modules for bundler tree-shaking; every symbol and type
// continues to be re-exported from "@/lib/api" with zero breaking changes.
export {
  afterPageReads,
  apiJson,
  beginAuthCheck,
  BUNDLE_KEPT_MS,
  decodeCompactWire,
  devLogin,
  EARLY_MOST_MS,
  fetchApiFile,
  getAuthConfig,
  getHome,
  getHomeNeeds,
  getMe,
  getRead,
  getSidebar,
  getViewAsPeople,
  IDLE_STALL_MS,
  isSsrHydratingInBrowser,
  logout,
  markShellHydrated,
  markViewAs,
  onHomeBundleFresh,
  onPageReadsChange,
  onUnauthorized,
  ownerStreamHeaders,
  pageReadsOpen,
  PANE_REUSE_MS,
  peekFresh,
  peekPane,
  peekSessionFresh,
  READING_MOST_MS,
  READING_POLL_MS,
  readingDelay,
  readPath,
  setBatchTransportEnabled,
  setBundlePrincipal,
  setHomeItemState,
  sendWithIdentity,
  setTokenProvider,
  settleAuth,
  shouldSkipPrefetch,
  startHomeBundle,
  usesBearerToken,
  type HomeItemStateResult,
  type HomeItemStateValue,
} from "./api-core";
// Cold Home / Shell lightweight reads explicitly bound to small modules so Turbopack
// tree-shakes heavy domain modules (api-admin, api-records, api-insights, api-autopilot,
// api-assist, api-ask) completely out of Cold Home's JS chunks.
export {
  decideAssistPiece,
  decideAutopilotItem,
  getActionStates,
  getAssistJobs,
  getAssistWorkflows,
  getAutopilotDrafts,
  getCurrencyAudit,
  getOpsAlarms,
  getPrepared,
  getSuggestions,
  getUpcomingMeetings,
  invalidateAssistCaches,
  logSaved,
  prepareAssistChange,
  preparedStep,
  requestAssistJob,
  requestDraft,
} from "./api-home-reads";
export {
  askPanel,
  bizPagePath,
  cancelPrefetchRecords,
  exploreReadPath,
  getLateList,
  getSource,
  historyReadPath,
  impactWhyPath,
  isObjectType,
  prefetchFriendlyRecord,
  prefetchRecord,
  recordListPath,
  sourceReadPath,
  suggest,
  type RecordListRead,
} from "./api-records-core";
export {
  getInsight,
  getInsightNews,
  getInsights,
  INSIGHT_FILL_WINDOW_MS,
  insightFillDelay,
  putAwayInsightNews,
  readInsightsNotServed,
  type InsightStoredHandler,
} from "./api-insights-core";
export * from "./api-admin";
export * from "./api-records";
export * from "./api-autopilot";
export * from "./api-assist";
export * from "./api-ask";
export * from "./api-insights";
export * from "./api-templates";
export * from "./api-docs";
export * from "./api-prefetch";
