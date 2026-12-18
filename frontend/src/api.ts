import type {
  DataMode,
  DecisionCard,
  DecisionsResponse,
  HealthResponse,
  LocationInfo,
  LocationsResponse,
  SingleLocationResponse,
} from "./types";

export const STALE_MAX_SECONDS = 6 * 3600;
export const VERIFIED_REPLAY_DATES = ["2026-12-15", "2026-12-16", "2026-12-17"] as const;

export const MODEL_DISPLAY_NAMES: Record<string, string> = {
  jma_seamless: "JMA Seamless",
  ecmwf_ifs025: "ECMWF IFS 0.25°",
  icon_seamless: "DWD ICON Seamless",
  gfs_seamless: "NOAA GFS Seamless",
};

export function computeEffectiveAgeSeconds(
  decision: DecisionCard | null,
  loadedAtMs: number | null,
  nowMs: number,
): number | null {
  if (!decision || decision.data_mode === "REPLAY") {
    return null;
  }
  const serverAge = decision.forecast_age_seconds;
  if (serverAge !== null && serverAge !== undefined && Number.isFinite(serverAge)) {
    if (serverAge < 0) {
      return serverAge;
    }
    const elapsedSec = loadedAtMs !== null ? Math.max(0, (nowMs - loadedAtMs) / 1000) : 0;
    return serverAge + elapsedSec;
  }
  if (decision.fetched_at) {
    const parsedMs = Date.parse(decision.fetched_at);
    if (!Number.isNaN(parsedMs)) {
      return (nowMs - parsedMs) / 1000;
    }
  }
  return null;
}

export function formatSourceProvenanceLabel(
  provenance?: string,
  source?: string,
): string {
  if (provenance === "synthetic_fixture" || source === "synthetic-test-fixture") {
    return "Synthetic test fixture (not real weather)";
  }
  if (provenance === "actual_open_meteo") {
    if (source === "open-meteo-single-runs") {
      return "Actual Open-Meteo archive (Single Runs API)";
    }
    return "Actual Open-Meteo forecast";
  }
  if (source === "open-meteo-single-runs") {
    return "Archived Open-Meteo Single Runs";
  }
  return "Unknown or unverified forecast source";
}

export interface RiskOverviewCounts {
  elevated: number;
  watch: number;
  lowOrMinimal: number;
  uncertain: number;
  staleOrUnavailable: number;
  pending: number;
  total: number;
}

export function summarizeRiskOverview(
  locations: LocationInfo[],
  decisionsMap: Map<string, DecisionCard>,
  mode: DataMode,
  loadedAtMs: number | null,
  nowMs: number,
): RiskOverviewCounts {
  const counts: RiskOverviewCounts = {
    elevated: 0,
    watch: 0,
    lowOrMinimal: 0,
    uncertain: 0,
    staleOrUnavailable: 0,
    pending: 0,
    total: locations.length,
  };
  for (const loc of locations) {
    const dec = decisionsMap.get(loc.id) ?? null;
    if (!dec) {
      counts.pending += 1;
      continue;
    }
    const age = computeEffectiveAgeSeconds(dec, loadedAtMs, nowMs);
    const isStale =
      dec.decision_status === "STALE" ||
      (mode !== "REPLAY" && age !== null && age > STALE_MAX_SECONDS);
    if (isStale || dec.decision_status === "UNAVAILABLE") {
      counts.staleOrUnavailable += 1;
    } else if (dec.decision_status === "UNCERTAIN") {
      counts.uncertain += 1;
    } else if (dec.decision_status === "OK") {
      if (dec.risk_band === "ELEVATED") {
        counts.elevated += 1;
      } else if (dec.risk_band === "WATCH") {
        counts.watch += 1;
      } else if (dec.risk_band === "LOW" || dec.risk_band === "MINIMAL") {
        counts.lowOrMinimal += 1;
      } else {
        counts.staleOrUnavailable += 1;
      }
    } else {
      counts.staleOrUnavailable += 1;
    }
  }
  return counts;
}

/**
 * Compute canonical IST night_date (D+1 morning date for tonight's D 18:00 - D+1 08:00 window),
 * matching backend/common/weather.py resolve_night_date().
 */
export function getDefaultUpcomingIstNightDate(now: Date = new Date()): string {
  const istDateStr = new Intl.DateTimeFormat("en-CA", {
    timeZone: "Asia/Kolkata",
    year: "numeric",
    month: "2-digit",
    day: "2-digit",
  }).format(now);
  return addDaysIsoDate(istDateStr, 1);
}

export function addDaysIsoDate(isoDate: string, deltaDays: number): string {
  const [y, m, d] = isoDate.split("-").map(Number);
  const dt = new Date(Date.UTC(y, m - 1, d + deltaDays));
  const year = dt.getUTCFullYear();
  const month = String(dt.getUTCMonth() + 1).padStart(2, "0");
  const day = String(dt.getUTCDate()).padStart(2, "0");
  return `${year}-${month}-${day}`;
}

export function formatNightWindowLabel(nightDate: string): string {
  if (!/^\d{4}-\d{2}-\d{2}$/.test(nightDate)) {
    return "Invalid night_date";
  }
  const eveningDate = addDaysIsoDate(nightDate, -1);
  return `${eveningDate} 18:00 IST – ${nightDate} 08:00 IST`;
}

export function formatIstTimestamp(iso: string | null | undefined): string {
  if (!iso) {
    return "Not recorded";
  }
  const parsed = new Date(iso);
  if (Number.isNaN(parsed.getTime())) {
    return iso;
  }
  return (
    new Intl.DateTimeFormat("en-IN", {
      timeZone: "Asia/Kolkata",
      year: "numeric",
      month: "short",
      day: "2-digit",
      hour: "2-digit",
      minute: "2-digit",
      hour12: false,
    }).format(parsed) + " IST"
  );
}

export function formatForecastAge(ageSeconds: number | null | undefined): string {
  if (ageSeconds === null || ageSeconds === undefined || !Number.isFinite(ageSeconds)) {
    return "Age unavailable";
  }
  if (ageSeconds < 0) {
    return "Invalid future timestamp";
  }
  const totalMinutes = Math.floor(ageSeconds / 60);
  const hours = Math.floor(totalMinutes / 60);
  const minutes = totalMinutes % 60;
  if (hours === 0) {
    return `${minutes}m old`;
  }
  return `${hours}h ${minutes}m old`;
}

async function fetchJson<T>(url: string, signal?: AbortSignal): Promise<T> {
  const response = await fetch(url, {
    method: "GET",
    headers: { Accept: "application/json" },
    signal,
  });
  const text = await response.text();
  let parsed: unknown = null;
  try {
    parsed = text ? JSON.parse(text) : null;
  } catch {
    throw new Error(`Invalid JSON response from ${url} (HTTP ${response.status}).`);
  }
  if (!response.ok) {
    const errMsg =
      parsed && typeof parsed === "object" && "error" in parsed
        ? String((parsed as { error: unknown }).error)
        : `HTTP ${response.status}`;
    throw new Error(errMsg);
  }
  return parsed as T;
}

export function getHealth(signal?: AbortSignal): Promise<HealthResponse> {
  return fetchJson<HealthResponse>("/health", signal);
}

export function getLocations(signal?: AbortSignal): Promise<LocationsResponse> {
  return fetchJson<LocationsResponse>("/locations", signal);
}

export function getDecisions(
  nightDate: string,
  mode: DataMode,
  signal?: AbortSignal,
): Promise<DecisionsResponse> {
  const params = new URLSearchParams({
    night_date: nightDate,
    mode,
  });
  return fetchJson<DecisionsResponse>(`/decisions?${params.toString()}`, signal);
}

export function getLocationDetail(
  locationId: string,
  nightDate: string,
  mode: DataMode,
  signal?: AbortSignal,
): Promise<SingleLocationResponse> {
  const params = new URLSearchParams({
    night_date: nightDate,
    mode,
  });
  return fetchJson<SingleLocationResponse>(
    `/location/${encodeURIComponent(locationId)}?${params.toString()}`,
    signal,
  );
}
