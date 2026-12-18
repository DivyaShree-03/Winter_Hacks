export type DataMode = "TEST" | "LIVE" | "REPLAY";

export type RiskBand =
  | "MINIMAL"
  | "LOW"
  | "WATCH"
  | "ELEVATED"
  | "UNCERTAIN"
  | "UNAVAILABLE"
  | "STALE";

export type CardStateLabel = RiskBand | "PENDING";

export interface HealthResponse {
  status: string;
  service: string;
  timestamp: string;
  local_demo?: boolean;
  environment?: string;
  demo_label?: string;
}

export interface LocationInfo {
  id: string;
  label: string;
  district: string;
  state: string;
  coordinate_source?: string;
}

export interface LocationsResponse {
  status: string;
  locations: LocationInfo[];
  local_demo?: boolean;
  environment?: string;
  demo_label?: string;
}

export interface IndividualModelResult {
  model_id: string;
  status: "available" | "unavailable" | string;
  score: number | null;
  risk_band: RiskBand | string;
  min_temp_c: number | null;
  min_temp_at: string | null;
  dew_point_at_min_temp_c: number | null;
  mean_cloud_cover_pct: number | null;
  wind_speed_at_min_temp_kmh: number | null;
  unavailable_reason?: string | null;
}

export interface ColdestModelSummary {
  model_id: string;
  min_temp_c: number;
  min_temp_at: string | null;
  score: number;
  risk_band: string;
}

export interface DecisionCard {
  location_id: string;
  location_label: string;
  night_date: string;
  data_mode: DataMode;
  decision_status: "OK" | "UNCERTAIN" | "UNAVAILABLE" | "STALE" | string;
  risk_band: RiskBand | string;
  score: number | null;
  candidate_score: number | null;
  min_model_temp_c: number | null;
  max_model_temp_c: number | null;
  model_spread_c: number | null;
  coldest_model: ColdestModelSummary | null;
  available_models: string[];
  missing_models: Record<string, string>;
  individual_models: Record<string, IndividualModelResult>;
  reasons: string[];
  advisory: string;
  fetched_at: string | null;
  evaluated_at: string | null;
  forecast_age_seconds: number | null;
  scoring_config_version: string | null;
  source: string;
  source_provenance?: "actual_open_meteo" | "synthetic_fixture" | "unknown" | string;
  model_run_initialized_at?: string;
  forecast_availability_basis?: string;
  simulated_decision_at?: string;
  retrieved_at?: string;
  source_url?: string;
}

export interface DecisionsResponse {
  night_date: string;
  mode: DataMode;
  generated_at: string;
  status: "ok" | "pending" | "stale" | "error" | string;
  decisions: DecisionCard[];
  local_demo?: boolean;
  environment?: string;
  demo_label?: string;
}

export interface SingleLocationResponse {
  night_date: string;
  mode: DataMode;
  generated_at: string;
  status: "ok" | "pending" | "stale" | "error" | string;
  decision: DecisionCard | null;
  local_demo?: boolean;
  environment?: string;
  demo_label?: string;
}
