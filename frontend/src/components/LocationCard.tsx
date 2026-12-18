import { formatForecastAge, formatIstTimestamp, STALE_MAX_SECONDS } from "../api";
import type { CardStateLabel, DataMode, DecisionCard, LocationInfo } from "../types";
import { StatusBadge } from "./StatusBadge";

interface LocationCardProps {
  location: LocationInfo;
  decision: DecisionCard | null;
  mode: DataMode;
  nightDate: string;
  onInspect: (locationId: string) => void;
}

export function resolveCardState(decision: DecisionCard | null): CardStateLabel {
  if (!decision) {
    return "PENDING";
  }
  const ds = String(decision.decision_status || "UNAVAILABLE").toUpperCase();
  if (ds === "UNAVAILABLE" || ds === "STALE" || ds === "UNCERTAIN") {
    return ds;
  }
  if (
    decision.data_mode !== "REPLAY" &&
    decision.forecast_age_seconds !== null &&
    decision.forecast_age_seconds !== undefined &&
    decision.forecast_age_seconds > STALE_MAX_SECONDS
  ) {
    return "STALE";
  }
  if (ds === "OK") {
    const rb = String(decision.risk_band || "UNAVAILABLE").toUpperCase();
    if (rb === "ELEVATED" || rb === "WATCH" || rb === "LOW" || rb === "MINIMAL") {
      return rb;
    }
  }
  return "UNAVAILABLE";
}

export function LocationCard({
  location,
  decision,
  mode,
  nightDate,
  onInspect,
}: LocationCardProps) {
  const cardState = resolveCardState(decision);
  const isStale =
    cardState === "STALE" ||
    (mode !== "REPLAY" &&
      decision?.forecast_age_seconds !== null &&
      decision?.forecast_age_seconds !== undefined &&
      decision.forecast_age_seconds > STALE_MAX_SECONDS);
  const isResolvedOk =
    decision !== null &&
    decision.decision_status === "OK" &&
    !isStale &&
    decision.score !== null;

  const advisoryText =
    decision?.advisory ??
    `No persisted ${mode} decision found yet for ${nightDate}. Do not treat missing data as low risk; check official local guidance.`;

  const availableCount = decision?.available_models?.length ?? 0;
  const totalModelsCount =
    availableCount + Object.keys(decision?.missing_models ?? {}).length;

  return (
    <article className={`loc-card loc-card--${cardState.toLowerCase()}`}>
      <div className="loc-card__top">
        <div>
          <h3 className="loc-card__title">{location.label}</h3>
          <p className="loc-card__subtitle">
            {location.district}, {location.state}
          </p>
        </div>
        <StatusBadge status={cardState} />
      </div>

      {mode !== "LIVE" && (
        <p className="mode-pill-inline">
          {mode === "TEST" ? "TEST DATA — NOT AN ACTIONABLE WARNING" : "HISTORICAL REPLAY — ARCHIVE ONLY"}
        </p>
      )}

      <p className="loc-card__advisory">{advisoryText}</p>

      <dl className="loc-card__meta">
        <div className="loc-card__meta-row">
          <dt>Models</dt>
          <dd>
            {decision
              ? `${availableCount}/${totalModelsCount || 4} valid${
                  decision.model_spread_c !== null && decision.model_spread_c !== undefined
                    ? ` · Spread ${decision.model_spread_c.toFixed(1)}°C`
                    : ""
                }`
              : "Awaiting pipeline run"}
          </dd>
        </div>

        <div className="loc-card__meta-row">
          <dt>{mode === "REPLAY" ? "Simulated Decision" : "Forecast Fetched"}</dt>
          <dd>
            {mode === "REPLAY"
              ? formatIstTimestamp(decision?.simulated_decision_at)
              : formatIstTimestamp(decision?.fetched_at)}
            {mode !== "REPLAY" && decision?.forecast_age_seconds !== null && decision?.forecast_age_seconds !== undefined && (
              <span className={isStale ? "age-tag age-tag--stale" : "age-tag"}>
                {" · "}
                {formatForecastAge(decision.forecast_age_seconds)}
              </span>
            )}
          </dd>
        </div>

        <div className="loc-card__meta-row">
          <dt>Provisional Index</dt>
          <dd className="tabular-nums">
            {isResolvedOk ? (
              <>
                {decision.score!.toFixed(1)} / 100{" "}
                <span className="muted-note">(heuristic, not probability)</span>
              </>
            ) : (
              <span className="muted-note">
                {cardState === "PENDING"
                  ? "Pending — not yet scored"
                  : "Unresolved — candidate index withheld"}
              </span>
            )}
          </dd>
        </div>
      </dl>

      <div className="loc-card__actions">
        <button
          type="button"
          className="btn btn--secondary btn--full"
          onClick={() => onInspect(location.id)}
        >
          View model breakdown
        </button>
      </div>
    </article>
  );
}
