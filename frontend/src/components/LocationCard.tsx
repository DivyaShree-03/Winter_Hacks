import {
  formatForecastAge,
  formatIstTimestamp,
  formatSourceProvenanceLabel,
  STALE_MAX_SECONDS,
} from "../api";
import type { CardStateLabel, DataMode, DecisionCard, LocationInfo } from "../types";
import { StatusBadge } from "./StatusBadge";

interface LocationCardProps {
  location: LocationInfo;
  decision: DecisionCard | null;
  effectiveAgeSeconds: number | null;
  mode: DataMode;
  nightDate: string;
  onInspect: (locationId: string) => void;
}

export function resolveCardState(
  decision: DecisionCard | null,
  effectiveAgeSeconds: number | null = null,
): CardStateLabel {
  if (!decision) {
    return "PENDING";
  }
  const ds = String(decision.decision_status || "UNAVAILABLE").toUpperCase();
  if (ds === "UNAVAILABLE" || ds === "STALE" || ds === "UNCERTAIN") {
    return ds;
  }
  const age = effectiveAgeSeconds ?? decision.forecast_age_seconds;
  if (
    decision.data_mode !== "REPLAY" &&
    age !== null &&
    age !== undefined &&
    age > STALE_MAX_SECONDS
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
  effectiveAgeSeconds,
  mode,
  nightDate,
  onInspect,
}: LocationCardProps) {
  const cardState = resolveCardState(decision, effectiveAgeSeconds);
  const age = effectiveAgeSeconds ?? decision?.forecast_age_seconds ?? null;
  const isStale =
    cardState === "STALE" ||
    (mode !== "REPLAY" && age !== null && age > STALE_MAX_SECONDS);
  const isResolvedOk =
    decision !== null &&
    decision.decision_status === "OK" &&
    !isStale &&
    decision.score !== null;

  const advisoryText =
    isStale && decision?.decision_status !== "STALE"
      ? "Forecast is now older than 6 hours (stale); refresh updates before making decisions. Check official local guidance."
      : decision?.advisory ??
        (mode === "REPLAY"
          ? `Outside archived replay coverage for ${nightDate}.`
          : `No saved ${mode} update yet for ${nightDate}. Do not treat missing data as low risk.`);

  const availableCount = decision?.available_models?.length ?? 0;
  const totalModelsCount =
    availableCount + Object.keys(decision?.missing_models ?? {}).length;

  const showProvenanceTag =
    decision !== null &&
    (decision.source_provenance === "synthetic_fixture" ||
      decision.source_provenance === "unknown" ||
      mode === "REPLAY");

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

      {showProvenanceTag && (
        <p className="mode-pill-inline">
          {mode === "REPLAY"
            ? "ARCHIVED REPLAY — NOT A CURRENT WARNING"
            : formatSourceProvenanceLabel(decision?.source_provenance, decision?.source)}
        </p>
      )}

      <p className="loc-card__advisory">{advisoryText}</p>

      <dl className="loc-card__meta">
        <div className="loc-card__meta-row">
          <dt>Model Agreement</dt>
          <dd>
            {decision
              ? `${availableCount}/${totalModelsCount || 4} models${
                  decision.model_spread_c !== null && decision.model_spread_c !== undefined
                    ? ` · Spread ${decision.model_spread_c.toFixed(1)}°C`
                    : ""
                }`
              : mode === "REPLAY"
                ? "Outside archive"
                : "Waiting for forecast run"}
          </dd>
        </div>

        <div className="loc-card__meta-row">
          <dt>{mode === "REPLAY" ? "Simulated Decision Time" : "Updated"}</dt>
          <dd>
            {mode === "REPLAY"
              ? formatIstTimestamp(decision?.simulated_decision_at)
              : formatIstTimestamp(decision?.fetched_at)}
            {mode !== "REPLAY" && age !== null && (
              <span className={isStale ? "age-tag age-tag--stale" : "age-tag"}>
                {" · "}
                {formatForecastAge(age)}
              </span>
            )}
          </dd>
        </div>

        <div className="loc-card__meta-row">
          <dt>Risk Index (Provisional)</dt>
          <dd className="tabular-nums">
            {isResolvedOk ? (
              <>
                {decision.score!.toFixed(1)} / 100{" "}
                <span className="muted-note">(heuristic, not probability)</span>
              </>
            ) : (
              <span className="muted-note">
                {cardState === "PENDING"
                  ? "Not available yet"
                  : "Withheld (forecast unresolved)"}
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
          View model details
        </button>
      </div>
    </article>
  );
}
