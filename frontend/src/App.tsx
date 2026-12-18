import { useCallback, useEffect, useMemo, useState } from "react";
import {
  formatNightWindowLabel,
  getDecisions,
  getDefaultUpcomingIstNightDate,
  getHealth,
  getLocationDetail,
  getLocations,
  STALE_MAX_SECONDS,
  VERIFIED_REPLAY_DATES,
} from "./api";
import { LocationCard } from "./components/LocationCard";
import { LocationDetailSheet } from "./components/LocationDetailSheet";
import { ReplayNotice } from "./components/ReplayNotice";
import type {
  DataMode,
  DecisionCard,
  DecisionsResponse,
  HealthResponse,
  LocationInfo,
} from "./types";

const MODE_LABELS: { mode: DataMode; title: string; subtitle: string }[] = [
  { mode: "TEST", title: "Local Test (TEST)", subtitle: "Default local demo" },
  { mode: "LIVE", title: "Live Store (LIVE)", subtitle: "Upcoming night" },
  { mode: "REPLAY", title: "Historical Replay", subtitle: "Gate 3 archive" },
];

export function App() {
  const defaultUpcomingNight = useMemo(() => getDefaultUpcomingIstNightDate(), []);

  const [mode, setMode] = useState<DataMode>("TEST");
  const [nightDateByMode, setNightDateByMode] = useState<Record<DataMode, string>>({
    TEST: defaultUpcomingNight,
    LIVE: defaultUpcomingNight,
    REPLAY: VERIFIED_REPLAY_DATES[0],
  });
  const activeNightDate = nightDateByMode[mode];

  const [selectedLocationFilter, setSelectedLocationFilter] = useState<string>("ALL");
  const [health, setHealth] = useState<HealthResponse | null>(null);
  const [locations, setLocations] = useState<LocationInfo[]>([]);
  const [decisionsResp, setDecisionsResp] = useState<DecisionsResponse | null>(null);

  const [loading, setLoading] = useState<boolean>(true);
  const [apiError, setApiError] = useState<string | null>(null);

  const [inspectedLocId, setInspectedLocId] = useState<string | null>(null);
  const [detailDecision, setDetailDecision] = useState<DecisionCard | null>(null);
  const [detailLoading, setDetailLoading] = useState<boolean>(false);
  const [detailError, setDetailError] = useState<string | null>(null);

  const loadDashboard = useCallback(
    async (targetMode: DataMode, targetNightDate: string, signal?: AbortSignal) => {
      setLoading(true);
      setApiError(null);
      try {
        const [healthData, locsData, decsData] = await Promise.all([
          getHealth(signal),
          getLocations(signal),
          getDecisions(targetNightDate, targetMode, signal),
        ]);
        if (decsData.mode !== targetMode) {
          throw new Error(
            `Mode isolation error: requested ${targetMode} but received ${decsData.mode}.`,
          );
        }
        setHealth(healthData);
        setLocations(locsData.locations);
        setDecisionsResp(decsData);
      } catch (err) {
        if (err instanceof DOMException && err.name === "AbortError") {
          return;
        }
        setDecisionsResp(null);
        setApiError(
          err instanceof Error
            ? err.message
            : "Unable to reach the local Pala read-only API at http://127.0.0.1:8000.",
        );
      } finally {
        setLoading(false);
      }
    },
    [],
  );

  useEffect(() => {
    const controller = new AbortController();
    void loadDashboard(mode, activeNightDate, controller.signal);
    return () => controller.abort();
  }, [mode, activeNightDate, loadDashboard]);

  const handleOpenLocationDetail = useCallback(
    async (locationId: string) => {
      setInspectedLocId(locationId);
      setDetailLoading(true);
      setDetailError(null);
      setDetailDecision(null);
      try {
        const res = await getLocationDetail(locationId, activeNightDate, mode);
        if (res.mode !== mode) {
          throw new Error(`Mode isolation mismatch (${res.mode} != ${mode}).`);
        }
        setDetailDecision(res.decision);
      } catch (err) {
        setDetailError(
          err instanceof Error ? err.message : "Failed to load location details.",
        );
      } finally {
        setDetailLoading(false);
      }
    },
    [activeNightDate, mode],
  );

  const handleNightDateChange = (newDate: string) => {
    if (!newDate) {
      return;
    }
    setNightDateByMode((prev) => ({
      ...prev,
      [mode]: newDate,
    }));
  };

  const decisionsByLocation = useMemo(() => {
    const map = new Map<string, DecisionCard>();
    for (const card of decisionsResp?.decisions ?? []) {
      map.set(card.location_id, card);
    }
    return map;
  }, [decisionsResp]);

  const visibleLocations = useMemo(() => {
    if (selectedLocationFilter === "ALL") {
      return locations;
    }
    return locations.filter((loc) => loc.id === selectedLocationFilter);
  }, [locations, selectedLocationFilter]);

  const inspectedLocation = useMemo(
    () => locations.find((loc) => loc.id === inspectedLocId) ?? null,
    [locations, inspectedLocId],
  );

  const hasStaleDecision = useMemo(() => {
    if (!decisionsResp || mode === "REPLAY") {
      return false;
    }
    if (decisionsResp.status === "stale") {
      return true;
    }
    return decisionsResp.decisions.some(
      (d) =>
        d.decision_status === "STALE" ||
        (d.forecast_age_seconds !== null &&
          d.forecast_age_seconds !== undefined &&
          d.forecast_age_seconds > STALE_MAX_SECONDS),
    );
  }, [decisionsResp, mode]);

  const isLocalDemo = Boolean(health?.local_demo || decisionsResp?.local_demo);

  return (
    <div className="app-shell">
      <header className="top-banner">
        <div className="top-banner__inner">
          <div className="brand-block">
            <div className="brand-title-row">
              <h1 className="brand-title">Pala</h1>
              <span className="demo-badge">
                {isLocalDemo ? "LOCAL DEMONSTRATION (SQLite)" : "LOCAL READ-ONLY PREVIEW"}
              </span>
            </div>
            <p className="brand-subtitle">
              Rajasthan Mustard Frost-Risk Decision Support · Loopback Local Environment
            </p>
          </div>

          <div className="telegram-status-box" role="note" aria-label="Telegram alert status">
            <strong>Telegram Alerts: Unavailable in local demo</strong>
            <span>
              Simulated offline only; no live subscriptions, receipts, or external sends are active.
            </span>
          </div>
        </div>
      </header>

      <main className="main-content">
        <section className="control-panel" aria-label="Mode and night window controls">
          <div className="mode-tabs" role="tablist" aria-label="Forecast data mode">
            {MODE_LABELS.map((item) => {
              const active = mode === item.mode;
              return (
                <button
                  key={item.mode}
                  type="button"
                  role="tab"
                  aria-selected={active}
                  className={`mode-tab ${active ? "mode-tab--active" : ""}`}
                  onClick={() => {
                    setInspectedLocId(null);
                    setMode(item.mode);
                  }}
                >
                  <span className="mode-tab__title">{item.title}</span>
                  <span className="mode-tab__sub">{item.subtitle}</span>
                </button>
              );
            })}
          </div>

          <div className="filters-row">
            <div className="field-group">
              <label htmlFor="night-date-input">Canonical Night Date (D+1 morning)</label>
              <input
                id="night-date-input"
                type="date"
                className="field-control"
                value={activeNightDate}
                onChange={(e) => handleNightDateChange(e.target.value)}
              />
              <span className="field-hint">
                Window: {formatNightWindowLabel(activeNightDate)}
              </span>
            </div>

            <div className="field-group">
              <label htmlFor="location-select">Location View</label>
              <select
                id="location-select"
                className="field-control"
                value={selectedLocationFilter}
                onChange={(e) => setSelectedLocationFilter(e.target.value)}
              >
                <option value="ALL">All 6 Rajasthan locations</option>
                {locations.map((loc) => (
                  <option key={loc.id} value={loc.id}>
                    {loc.label} ({loc.district})
                  </option>
                ))}
              </select>
            </div>

            <div className="field-group field-group--action">
              <button
                type="button"
                className="btn btn--primary"
                disabled={loading}
                onClick={() => void loadDashboard(mode, activeNightDate)}
              >
                {loading ? "Refreshing…" : "Refresh persisted decisions"}
              </button>
              <span className="field-hint">
                Reads saved local decisions only; makes zero Open-Meteo calls.
              </span>
            </div>
          </div>
        </section>

        {mode === "TEST" && (
          <div className="callout callout--nonlive" role="note">
            <strong>Local Verification Mode (TEST)</strong>
            <p>
              Showing real Open-Meteo forecasts stored under the isolated <code>TEST</code>{" "}
              partition for demonstration. TEST outputs are not actionable live frost warnings.
            </p>
          </div>
        )}

        {mode === "REPLAY" && (
          <ReplayNotice
            nightDate={activeNightDate}
            onSelectReplayDate={handleNightDateChange}
          />
        )}

        {loading && (
          <div className="state-panel" role="status">
            Loading persisted {mode} decisions for {activeNightDate}…
          </div>
        )}

        {apiError && (
          <div className="state-panel state-panel--error" role="alert">
            <strong>API / Network Failure:</strong> {apiError}. Do not assume low frost risk when
            the local backend is unreachable; start{" "}
            <code>py -3.12 -m backend.tools.local_demo serve</code> on{" "}
            <code>127.0.0.1:8000</code> and retry.
          </div>
        )}

        {!loading && !apiError && decisionsResp?.status === "pending" && (
          <div className="state-panel state-panel--pending" role="status">
            <strong>Pending ({mode} · {activeNightDate}):</strong> No persisted decisions found in
            local SQLite for this mode and night date. Mode isolation is enforced — TEST, LIVE,
            and REPLAY never fall back to each other.
          </div>
        )}

        {!loading && !apiError && hasStaleDecision && (
          <div className="state-panel state-panel--stale" role="alert">
            <strong>Stale Forecast Warning:</strong> At least one persisted {mode} decision is older
            than 6 hours. Refresh the local forecast pipeline before relying on these cards.
          </div>
        )}

        {!loading && !apiError && (
          <section aria-label="Location frost-risk decisions">
            <div className="section-header-row">
              <h2>
                {mode === "REPLAY"
                  ? `Historical Replay Cards (${activeNightDate})`
                  : `Demonstration Locations (${activeNightDate})`}
              </h2>
              <span className="section-meta">
                Aggregate API status: <strong>{decisionsResp?.status ?? "unknown"}</strong> ·{" "}
                {visibleLocations.length} location(s) shown
              </span>
            </div>

            {visibleLocations.length === 0 ? (
              <div className="state-panel">No seeded Rajasthan locations returned by `/locations`.</div>
            ) : (
              <div className="cards-grid">
                {visibleLocations.map((loc) => (
                  <LocationCard
                    key={loc.id}
                    location={loc}
                    decision={decisionsByLocation.get(loc.id) ?? null}
                    mode={mode}
                    nightDate={activeNightDate}
                    onInspect={(id) => void handleOpenLocationDetail(id)}
                  />
                ))}
              </div>
            )}
          </section>
        )}
      </main>

      <footer className="app-footer">
        <p>
          Pala Prototype · Weather data attribution: Open-Meteo (CC-BY 4.0) · Provisional heuristic
          indices are not probabilities · Demonstration coordinates only (not verified farm plots).
        </p>
      </footer>

      <LocationDetailSheet
        location={inspectedLocation}
        decision={detailDecision}
        loading={detailLoading}
        error={detailError}
        mode={mode}
        nightDate={activeNightDate}
        onClose={() => setInspectedLocId(null)}
      />
    </div>
  );
}
export default App;
