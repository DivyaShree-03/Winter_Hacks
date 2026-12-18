import { useEffect, useRef } from "react";
import {
  formatForecastAge,
  formatIstTimestamp,
  formatNightWindowLabel,
  formatSourceProvenanceLabel,
  MODEL_DISPLAY_NAMES,
  STALE_MAX_SECONDS,
} from "../api";
import type { DataMode, DecisionCard, IndividualModelResult, LocationInfo } from "../types";
import { resolveCardState } from "./LocationCard";
import { StatusBadge } from "./StatusBadge";

interface LocationDetailSheetProps {
  location: LocationInfo | null;
  decision: DecisionCard | null;
  effectiveAgeSeconds: number | null;
  loading: boolean;
  error: string | null;
  mode: DataMode;
  nightDate: string;
  onClose: () => void;
}

const FOCUSABLE_SELECTOR =
  'button:not([disabled]), [href], input:not([disabled]), select:not([disabled]), textarea:not([disabled]), [tabindex]:not([tabindex="-1"])';

function MinTempComparison({ models }: { models: IndividualModelResult[] }) {
  const validModels = models.filter(
    (m) => m.status === "available" && m.min_temp_c !== null && Number.isFinite(m.min_temp_c),
  );
  if (validModels.length === 0) {
    return (
      <p className="muted-note">
        No valid model minimum temperatures available to compare for this night.
      </p>
    );
  }

  const temps = validModels.map((m) => m.min_temp_c as number);
  const rawMin = Math.min(...temps, 0);
  const rawMax = Math.max(...temps, 6);
  const spanMin = Math.floor(rawMin - 1);
  const spanMax = Math.ceil(rawMax + 1);
  const totalSpan = Math.max(spanMax - spanMin, 1);
  const zeroPct = Math.max(0, Math.min(100, ((0 - spanMin) / totalSpan) * 100));

  return (
    <div className="temp-compare" aria-label="Minimum temperature comparison across weather models">
      <div className="temp-compare__scale">
        <span>{spanMin}°C (colder)</span>
        <span>0°C air ref</span>
        <span>{spanMax}°C (warmer)</span>
      </div>
      <div className="temp-compare__rows">
        {validModels.map((m) => {
          const temp = m.min_temp_c as number;
          const pct = Math.max(4, Math.min(100, ((temp - spanMin) / totalSpan) * 100));
          const bandLower = String(m.risk_band || "minimal").toLowerCase();
          return (
            <div key={m.model_id} className="temp-bar-row">
              <div className="temp-bar-row__label">
                <span>{MODEL_DISPLAY_NAMES[m.model_id] ?? m.model_id}</span>
                <strong className="tabular-nums">{temp.toFixed(1)}°C</strong>
              </div>
              <div className="temp-bar-track" aria-hidden="true">
                <div className="temp-bar-zero" style={{ left: `${zeroPct}%` }} />
                <div
                  className={`temp-bar-fill temp-bar-fill--${bandLower}`}
                  style={{ width: `${pct}%` }}
                />
              </div>
            </div>
          );
        })}
      </div>
      <p className="muted-small temp-compare__note">
        Model 2m air minimum temperatures (canopy surface is estimated cooler, not directly measured).
      </p>
    </div>
  );
}

export function LocationDetailSheet({
  location,
  decision,
  effectiveAgeSeconds,
  loading,
  error,
  mode,
  nightDate,
  onClose,
}: LocationDetailSheetProps) {
  const sheetRef = useRef<HTMLDivElement | null>(null);
  const closeButtonRef = useRef<HTMLButtonElement | null>(null);
  const previousFocusRef = useRef<HTMLElement | null>(null);
  const onCloseRef = useRef(onClose);
  onCloseRef.current = onClose;

  useEffect(() => {
    if (!location) {
      return;
    }
    previousFocusRef.current = document.activeElement as HTMLElement | null;
    closeButtonRef.current?.focus();

    const handleKeyDown = (event: KeyboardEvent) => {
      if (event.key === "Escape") {
        event.preventDefault();
        onCloseRef.current();
        return;
      }
      if (event.key === "Tab" && sheetRef.current) {
        const focusables = Array.from(
          sheetRef.current.querySelectorAll<HTMLElement>(FOCUSABLE_SELECTOR),
        );
        if (focusables.length === 0) {
          event.preventDefault();
          sheetRef.current.focus();
          return;
        }
        const first = focusables[0];
        const last = focusables[focusables.length - 1];
        const active = document.activeElement as HTMLElement | null;
        if (!sheetRef.current.contains(active)) {
          event.preventDefault();
          first.focus();
        } else if (event.shiftKey && (active === first || active === sheetRef.current)) {
          event.preventDefault();
          last.focus();
        } else if (!event.shiftKey && active === last) {
          event.preventDefault();
          first.focus();
        }
      }
    };
    window.addEventListener("keydown", handleKeyDown);
    return () => {
      window.removeEventListener("keydown", handleKeyDown);
      previousFocusRef.current?.focus();
    };
  }, [location]);

  if (!location) {
    return null;
  }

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

  const modelEntries = Object.values(decision?.individual_models ?? {});
  const missingEntries = Object.entries(decision?.missing_models ?? {});
  const provenanceLabel = decision
    ? formatSourceProvenanceLabel(decision.source_provenance, decision.source)
    : "No persisted source";

  return (
    <div
      className="detail-backdrop"
      role="dialog"
      aria-modal="true"
      aria-labelledby="detail-dialog-title"
      onClick={(e) => {
        if (e.target === e.currentTarget) {
          onClose();
        }
      }}
    >
      <div className="detail-sheet" ref={sheetRef} tabIndex={-1}>
        <header className="detail-sheet__header">
          <div>
            <p className="detail-sheet__eyebrow">
              {mode} · {formatNightWindowLabel(nightDate)}
            </p>
            <h2 id="detail-dialog-title" className="detail-sheet__title">
              {location.label} ({location.district})
            </h2>
          </div>
          <button
            ref={closeButtonRef}
            type="button"
            className="btn btn--ghost"
            onClick={onClose}
            aria-label={`Close ${location.label} details`}
          >
            Close ✕
          </button>
        </header>

        {loading && (
          <div className="state-panel" role="status">
            Loading persisted details for {location.label}…
          </div>
        )}

        {error && (
          <div className="state-panel state-panel--error" role="alert">
            <strong>Unable to load location details:</strong> {error}
          </div>
        )}

        {!loading && !error && (
          <div className="detail-sheet__body">
            {mode !== "LIVE" && (
              <div className="callout callout--nonlive">
                <strong>
                  {mode === "TEST"
                    ? "Practice / Test Mode — Not a Live Warning"
                    : "Past Night Archive (Historical Replay)"}
                </strong>
                <p>
                  This assessment is isolated from live notifications. Provenance:{" "}
                  <strong>{provenanceLabel}</strong>.
                </p>
              </div>
            )}

            <section className="detail-section">
              <div className="detail-classification-row">
                <StatusBadge status={cardState} />
                <span className="tabular-nums detail-index">
                  {isResolvedOk ? (
                    <>
                      Provisional Index: <strong>{decision!.score!.toFixed(1)} / 100</strong>{" "}
                      (not a frost probability)
                    </>
                  ) : (
                    <>
                      Final Index: <strong>Unresolved (null)</strong>
                    </>
                  )}
                </span>
              </div>
              <p className="detail-advisory">
                {isStale && decision?.decision_status !== "STALE"
                  ? "Forecast is now older than 6 hours (stale); refresh updates before making decisions. Check official local guidance."
                  : decision?.advisory ??
                    `No saved ${mode} decision exists yet for ${location.label} on ${nightDate}. Check official local guidance.`}
              </p>
              <p className="safety-disclaimer">
                Provisional indices are uncalibrated guidance—not probabilities. Pala never issues
                unvalidated irrigation amounts or chemical sprays.
              </p>
            </section>

            {decision && (
              <>
                <section className="detail-section">
                  <h3>Model Minimum Temperatures</h3>
                  <MinTempComparison models={modelEntries} />
                  <div className="kv-grid kv-grid--spaced">
                    <div>
                      <span className="kv-label">Available Models</span>
                      <span className="kv-value">
                        {decision.available_models.length > 0
                          ? decision.available_models.map((m) => MODEL_DISPLAY_NAMES[m] ?? m).join(", ")
                          : "None"}
                      </span>
                    </div>
                    <div>
                      <span className="kv-label">Missing / Unavailable</span>
                      <span className="kv-value">
                        {missingEntries.length > 0
                          ? missingEntries
                              .map(([mid, reason]) => `${MODEL_DISPLAY_NAMES[mid] ?? mid} (${reason})`)
                              .join("; ")
                          : "None"}
                      </span>
                    </div>
                    <div>
                      <span className="kv-label">Temperature Spread</span>
                      <span className="kv-value tabular-nums">
                        {decision.min_model_temp_c !== null &&
                        decision.max_model_temp_c !== null &&
                        decision.model_spread_c !== null
                          ? `${decision.model_spread_c.toFixed(1)}°C (${decision.min_model_temp_c.toFixed(1)}°C to ${decision.max_model_temp_c.toFixed(1)}°C)`
                          : "Unavailable"}
                      </span>
                    </div>
                    <div>
                      <span className="kv-label">Coldest Model</span>
                      <span className="kv-value">
                        {decision.coldest_model
                          ? `${MODEL_DISPLAY_NAMES[decision.coldest_model.model_id] ?? decision.coldest_model.model_id} (${decision.coldest_model.min_temp_c.toFixed(1)}°C)`
                          : "Unavailable"}
                      </span>
                    </div>
                  </div>
                </section>

                <section className="detail-section">
                  <h3>Detailed Model Table</h3>
                  {modelEntries.length === 0 ? (
                    <p className="muted-note">No individual model breakdown persisted.</p>
                  ) : (
                    <div className="table-scroll">
                      <table className="model-table">
                        <thead>
                          <tr>
                            <th>Model</th>
                            <th>Status</th>
                            <th>Min Temp</th>
                            <th>Dew Pt</th>
                            <th>Cloud</th>
                            <th>Wind</th>
                            <th>Band &amp; Index</th>
                          </tr>
                        </thead>
                        <tbody>
                          {modelEntries.map((m) => (
                            <tr key={m.model_id}>
                              <td>
                                <strong>{MODEL_DISPLAY_NAMES[m.model_id] ?? m.model_id}</strong>
                                {m.min_temp_at && (
                                  <div className="muted-small">
                                    at {formatIstTimestamp(m.min_temp_at)}
                                  </div>
                                )}
                              </td>
                              <td>{m.status}</td>
                              <td className="tabular-nums">
                                {m.min_temp_c !== null ? `${m.min_temp_c.toFixed(1)}°C` : "—"}
                              </td>
                              <td className="tabular-nums">
                                {m.dew_point_at_min_temp_c !== null
                                  ? `${m.dew_point_at_min_temp_c.toFixed(1)}°C`
                                  : "—"}
                              </td>
                              <td className="tabular-nums">
                                {m.mean_cloud_cover_pct !== null
                                  ? `${m.mean_cloud_cover_pct.toFixed(0)}%`
                                  : "—"}
                              </td>
                              <td className="tabular-nums">
                                {m.wind_speed_at_min_temp_kmh !== null
                                  ? `${m.wind_speed_at_min_temp_kmh.toFixed(1)} km/h`
                                  : "—"}
                              </td>
                              <td className="tabular-nums">
                                {m.status === "available" && m.score !== null ? (
                                  <>
                                    {m.risk_band} ({m.score.toFixed(1)}/100)
                                  </>
                                ) : (
                                  <span className="muted-note">
                                    {m.unavailable_reason ?? "unavailable"}
                                  </span>
                                )}
                              </td>
                            </tr>
                          ))}
                        </tbody>
                      </table>
                    </div>
                  )}
                </section>

                <section className="detail-section">
                  <h3>Why Pala Assigned This Status</h3>
                  <ul className="reasons-list">
                    {(decision.reasons ?? []).map((reason, idx) => (
                      <li key={idx}>{reason}</li>
                    ))}
                  </ul>
                </section>

                <section className="detail-section">
                  <h3>Freshness &amp; Source Provenance</h3>
                  <div className="kv-grid">
                    <div>
                      <span className="kv-label">Data Source Provenance</span>
                      <span className="kv-value">{provenanceLabel}</span>
                    </div>
                    <div>
                      <span className="kv-label">Coordinates Note</span>
                      <span className="kv-value">
                        {location.coordinate_source || "Demonstration point"} — not a verified farm plot
                      </span>
                    </div>
                    {mode === "REPLAY" ? (
                      <>
                        <div>
                          <span className="kv-label">Model Run Init (UTC)</span>
                          <span className="kv-value">{decision.model_run_initialized_at ?? "—"}</span>
                        </div>
                        <div>
                          <span className="kv-label">Simulated Decision (IST)</span>
                          <span className="kv-value">
                            {formatIstTimestamp(decision.simulated_decision_at)}
                          </span>
                        </div>
                        <div>
                          <span className="kv-label">Retrieved Locally (IST)</span>
                          <span className="kv-value">{formatIstTimestamp(decision.retrieved_at)}</span>
                        </div>
                        <div>
                          <span className="kv-label">Availability Basis</span>
                          <span className="kv-value">
                            {decision.forecast_availability_basis ?? "Assumed 6.0h release margin"}
                          </span>
                        </div>
                      </>
                    ) : (
                      <>
                        <div>
                          <span className="kv-label">Forecast Fetched</span>
                          <span className="kv-value">{formatIstTimestamp(decision.fetched_at)}</span>
                        </div>
                        <div>
                          <span className="kv-label">Live Data Freshness</span>
                          <span className={`kv-value ${isStale ? "stale-highlight" : ""}`}>
                            {formatForecastAge(age)}
                            {isStale ? " (STALE — exceeds 6h threshold)" : " (Fresh <= 6h)"}
                          </span>
                        </div>
                      </>
                    )}
                    <div>
                      <span className="kv-label">Scoring Version</span>
                      <span className="kv-value">{decision.scoring_config_version ?? "v1"}</span>
                    </div>
                  </div>
                </section>
              </>
            )}
          </div>
        )}
      </div>
    </div>
  );
}
