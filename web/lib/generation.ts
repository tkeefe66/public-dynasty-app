export type GenerationFeature = "trade_story" | "gm_rating_blurb" | "franchise_blurb" | "analyst" | "recap_video";
export interface FeatureSettings {
  mode: "disabled" | "manual" | "automatic";
  paused: boolean;
  model: string;
  review_model: string;
  max_calls: number;
  max_tokens: number;
  max_prompt_chars: number;
}
export interface GenerationPolicy {
  paused: boolean;
  recap_text_reconciliation?: boolean;
  max_concurrency: number;
  series_concurrency: number;
  breaker_failures: number;
  refresh_interval_seconds: number;
  features: Record<GenerationFeature, FeatureSettings>;
}
export interface EffectivePolicy {
  policy: GenerationPolicy;
  sources: Record<string, string>;
  revisions: Record<string, number>;
  blocked_by: string[];
}
export interface PolicyView {
  scope: string;
  revision: number;
  value: Record<string, unknown>;
  effective: EffectivePolicy;
}
export interface ControlState {
  revision: number;
  hold: string;
  epoch: string;
  provider_hold: string;
  breakers_json: string;
}
export interface ProviderControl {
  provider: string; account_key: string; hold: string; cooldown_until: number; revision: number; max_concurrency: number;
}
export interface ReconnectLeague { league_id: string; name: string | null; members: { name: string; reason: string }[]; waiting_jobs: number }

export interface GenerationOverview {
  providers?: ProviderControl[];
  control: ControlState;
  effective: EffectivePolicy;
  jobs: Record<string, number>;
  self_repair?: { repaired?: number; cleared?: number; waiting?: number; owner?: number; reconnect?: number; checked_at?: number };
  reconnect?: ReconnectLeague[];
  known_cost_microusd: number;
  unknown_cost_attempts: number;
  execution_epoch_configured: boolean;
  emergency_paused: boolean;
}
export interface GenerationSeries {
  id: string; name: string; profile: string; lifecycle: string; revision: number; hold: string;
  members: number;
  seasons: { league_id: string; season: number; verified_at: number; capabilities_json: string;
    format_confirmation_available?: boolean; format_verification_source?: "provider" | "owner" | null }[];
  effective: EffectivePolicy;
}
export interface GenerationRecord {
  id?: string; key?: string; label?: string; league_id?: string; league_name?: string; series_id?: string;
  state?: string; feature?: GenerationFeature; subject?: string; event?: string; reason?: string;
  hold?: string; availability?: string; review_reason?: string; reviewable?: boolean; blocked_by?: string[];
  generation?: number; calls?: number; max_calls?: number; model?: string;
  cost_microusd?: number | null; usage_state?: string; action?: string; actor_id?: string;
  target?: string; error?: string; created_at?: number; observed_at?: number;
  kind?: string; delivered?: boolean;
  before_json?: string; after_json?: string; review_group?: string;
}
export interface JobResolution {
  action: 'none' | 'support' | 'retry_refresh' | 'episode' | 'retry_publication' | 'wait' | 'saved' | 'related' | 'budget' | 'settings' | 'replacement' | 'resume';
  title: string; explanation: string; cost: string; report: string;
  related_jobs: { id: string; state: string; reason: string; created_at: number }[];
  outbox_id?: string; expected_error?: string;
}
export type RecapCapKey = "video_episode_microusd" | "video_month_microusd" | "combined_episode_microusd" | "combined_month_microusd";
export type RecapCaps = Record<RecapCapKey, number>;
export interface RecapBalance {
  known_microusd: number; reserved_microusd: number; carry_forward_microusd: number;
  uncertain_microusd: number; unknown_count: number; unbounded_unknown_count: number;
  remaining_microusd: number | null; overcommitted: boolean;
}
export interface RecapBudgetView {
  series_id: string; revision: number; caps: RecapCaps; episode_id: string | null; month_key: string;
  balances: Record<RecapCapKey, RecapBalance | null>;
  app_limit: { month_microusd: number | null; balance: RecapBalance };
  enforcement_state: { active: boolean; reason: string }; media_automation_enabled: boolean;
}
export interface RecapBudgetOvercommit {
  code: "recap_budget_overcommitted"; acknowledgment_required: true;
  affected: (RecapBalance & { scope: string; episode_id?: string | null })[];
}
export interface GenerationPage<T> { records: T[]; next_offset: number | null }
export interface CampaignPreview {
  prior_cost_microusd?: number;
  maximum_additional_microusd?: number;
  cost_scope?: string;
  skipped?: Record<string, number>;
  id: string; digest: string; max_calls: number; expires_at: number;
  items: { key: string; label: string; league_id: string; feature: GenerationFeature; event: string;
    max_calls: number; max_tokens_per_call: number; model: string; hold: string; blocked_by: string[] }[];
}
export const FEATURE_LABELS: Record<GenerationFeature, string> = {
  trade_story: "Trade stories", gm_rating_blurb: "GM profiles",
  franchise_blurb: "Franchise outlooks", analyst: "Weekly Analyst", recap_video: "Weekly recap script",
};
export interface RecapEpisodeSummary { episode_id: string; season: number; week: number; round?: number | null; lifecycle: string; hold: string }
export interface RecapEpisodeStage { id: string; kind: string; state: string; generation: number; reason: string; result_json: string; evidence_json?: string }
export interface RecapEpisodeView {
  script_operation_id?: string | null;
  script_operation?: { id: string; state: string; generation: number; reason: string } | null;
  configured_worker_id?: string;
  recovery_requests?: { id:string; attempt_id:string; state:string; error:string; worker_id:string }[];
  speech_entities?: { kind: string; id: string; name: string }[];
  needed_microusd?: number; budget?: RecapBudgetView;
  episode: RecapEpisodeSummary; revision: string; authority_revision: number; media_id: string | null;
  stage: RecapEpisodeStage | null; stages: RecapEpisodeStage[];
  attempts: { id: string; state: string; worker_id: string; identity: unknown; cost_microusd: number | null }[];
  qualification: { passed: number; required: number; automatic: boolean; reason: string };
  reason: string; actions: string[];
}
