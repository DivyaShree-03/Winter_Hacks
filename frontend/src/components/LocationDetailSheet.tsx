import { useEffect, useRef } from "react";
import {
  formatForecastAge,
  formatIstTimestamp,
  formatNightWindowLabel,
  MODEL_DISPLAY_NAMES,
  STALE_MAX_SECONDS,
} from "../api";
import type { DataMode, DecisionCard, LocationInfo } from "../types";
import { resolveCardState } from "./LocationCard";
import { StatusBadge } from "./StatusBadge";

interface LocationDetailSheetProps {
  location: LocationInfo | null;
  decision: DecisionCard | null;
  loading: boolean;
  error: string | null;
  mode: DataMode;
  nightDate: string;
  onClose: () => void;
}

export function LocationDetailSheet({
  location,
  decision,
  loading,
  error,
  mode,
  nightDate,
  onClose,
}: LocationDetailSheetProps) {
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
  const modelEntries = Object.values(decision?.individual_models ?? {});
  const missingEntries = Object.entries(decision?.missing_models ?? {});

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
      <div className="detail-sheet">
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
                    ? "Local Demonstration (TEST Mode)"
                    : "Historical Replay (REPLAY Archive)"}
                </strong>
                <p>
                  This assessment is isolated from production LIVE alerts and must not be read as
                  a current actionable frost warning.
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
                {decision?.advisory ??
                  `No persisted ${mode} decision exists yet for ${location.label} on ${nightDate}. Do not treat missing data as low risk; check official local guidance.`}
              </p>
              <p className="safety-disclaimer">
                Note: Risk indices are experimental uncalibrated heuristics, canopy temperature is an
                unverified model assumption, and Pala never issues unvalidated irrigation volumes or
                chemical treatments.
              </p>
            </section>

            {decision && (
              <>
                <section className="detail-section">
                  <h3>Model Agreement &amp; Temperature Spread</h3>
                  <div className="kv-grid">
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
                      <span className="kv-label">Minimum Temp Range</span>
                      <span className="kv-value tabular-nums">
                        {decision.min_model_temp_c !== null && decision.max_model_temp_c !== null
                          ? `${decision.min_model_temp_c.toFixed(1)}°C to ${decision.max_model_temp_c.toFixed(1)}°C`
                          : "Unavailable"}
                      </span>
                    </div>
                    <div>
                      <span className="kv-label">Model Spread</span>
                      <span className="kv-value tabular-nums">
                        {decision.model_spread_c !== null
                          ? `${decision.model_spread_c.toFixed(1)}°C`
                          : "Unavailable"}
                      </span>
                    </div>
                  </div>
                </section>

                <section className="detail-section">
                  <h3>Individual Model Breakdown</h3>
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
                  <h3>Decision Reasons</h3>
                  <ul className="reasons-list">
                    {(decision.reasons ?? []).map((reason, idx) => (
                      <li key={idx}>{reason}</li>
                    ))}
                  </ul>
                </section>

                <section className="detail-section">
                  <h3>Data Freshness &amp; Source Attribution</h3>
                  <div className="kv-grid">
                    <div>
                      <span className="kv-label">Source</span>
                      <span className="kv-value">
                        {decision.source} (CC-BY 4.0 Open-Meteo weather data)
                      </span>
                    </div>
                    <div>
                      <span className="kv-label">Coordinates Note</span>
                      <span className="kv-value">
                        {location.coordinate_source || "Demonstration point"} — not a farm plot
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
                            {decision.forecast_availability_basis ?? "Assumed release margin"}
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
                          <span className="kv-label">Data Freshness</span>
                          <span className={`kv-value ${isStale ? "stale-highlight" : ""}`}>
                            {formatForecastAge(decision.forecast_age_seconds)}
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
