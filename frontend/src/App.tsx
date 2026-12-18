import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import {
  computeEffectiveAgeSeconds,
  formatNightWindowLabel,
  getDecisions,
  getDefaultUpcomingIstNightDate,
  getHealth,
  getLocationDetail,
  getLocations,
  STALE_MAX_SECONDS,
  summarizeRiskOverview,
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
  { mode: "TEST", title: "Practice / Test (TEST)", subtitle: "Local demo default" },
  { mode: "LIVE", title: "Live Forecast (LIVE)", subtitle: "Upcoming night" },
  { mode: "REPLAY", title: "Past Nights (REPLAY)", subtitle: "Gate 3 archive" },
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
  const [dashboardLoadedAtMs, setDashboardLoadedAtMs] = useState<number | null>(null);
  const [nowTickMs, setNowTickMs] = useState<number>(() => Date.now());

  const [loading, setLoading] = useState<boolean>(true);
  const [apiError, setApiError] = useState<string | null>(null);

  const [inspectedLocId, setInspectedLocId] = useState<string | null>(null);
  const [detailDecision, setDetailDecision] = useState<DecisionCard | null>(null);
  const [detailLoadedAtMs, setDetailLoadedAtMs] = useState<number | null>(null);
  const [detailLoading, setDetailLoading] = useState<boolean>(false);
  const [detailError, setDetailError] = useState<string | null>(null);

  const dashboardSeqRef = useRef<number>(0);
  const dashboardAbortRef = useRef<AbortController | null>(null);
  const detailSeqRef = useRef<number>(0);
  const detailAbortRef = useRef<AbortController | null>(null);

  useEffect(() => {
    const timer = window.setInterval(() => {
      setNowTickMs(Date.now());
    }, 15000);
    return () => window.clearInterval(timer);
  }, []);

  const closeDetailModal = useCallback(() => {
    detailSeqRef.current += 1;
    detailAbortRef.current?.abort();
    detailAbortRef.current = null;
    setInspectedLocId(null);
    setDetailDecision(null);
    setDetailLoadedAtMs(null);
    setDetailError(null);
    setDetailLoading(false);
  }, []);

  const loadDashboard = useCallback(async (targetMode: DataMode, targetNightDate: string) => {
    const seq = ++dashboardSeqRef.current;
    dashboardAbortRef.current?.abort();
    const controller = new AbortController();
    dashboardAbortRef.current = controller;

    setLoading(true);
    setApiError(null);
    try {
      const [healthData, locsData, decsData] = await Promise.all([
        getHealth(controller.signal),
        getLocations(controller.signal),
        getDecisions(targetNightDate, targetMode, controller.signal),
      ]);
      if (seq !== dashboardSeqRef.current) {
        return;
      }
      if (decsData.mode !== targetMode || decsData.night_date !== targetNightDate) {
        throw new Error(
          `Response mismatch: expected ${targetMode}/${targetNightDate}, got ${decsData.mode}/${decsData.night_date}.`,
        );
      }
      const nowMs = Date.now();
      setHealth(healthData);
      setLocations(locsData.locations);
      setDecisionsResp(decsData);
      setDashboardLoadedAtMs(nowMs);
      setNowTickMs(nowMs);
    } catch (err) {
      if (seq !== dashboardSeqRef.current) {
        return;
      }
      if (err instanceof DOMException && err.name === "AbortError") {
        return;
      }
      setDecisionsResp(null);
      setDashboardLoadedAtMs(null);
      setApiError(
        err instanceof Error
          ? err.message
          : "Unable to reach the local Pala read-only API at http://127.0.0.1:8000.",
      );
    } finally {
      if (seq === dashboardSeqRef.current) {
        setLoading(false);
      }
    }
  }, []);

  useEffect(() => {
    closeDetailModal();
    void loadDashboard(mode, activeNightDate);
    return () => {
      dashboardSeqRef.current += 1;
      dashboardAbortRef.current?.abort();
    };
  }, [mode, activeNightDate, loadDashboard, closeDetailModal]);

  const handleOpenLocationDetail = useCallback(
    async (locationId: string) => {
      const targetMode = mode;
      const targetNightDate = activeNightDate;
      const seq = ++detailSeqRef.current;
      detailAbortRef.current?.abort();
      const controller = new AbortController();
      detailAbortRef.current = controller;

      setInspectedLocId(locationId);
      setDetailLoading(true);
      setDetailError(null);
      setDetailDecision(null);
      setDetailLoadedAtMs(null);

      try {
        const res = await getLocationDetail(
          locationId,
          targetNightDate,
          targetMode,
          controller.signal,
        );
        if (seq !== detailSeqRef.current) {
          return;
        }
        if (
          res.mode !== targetMode ||
          res.night_date !== targetNightDate ||
          (res.decision !== null && res.decision.location_id !== locationId)
        ) {
          throw new Error(
            `Detail response mismatch for ${locationId} (${res.mode}/${res.night_date}).`,
          );
        }
        const nowMs = Date.now();
        setDetailDecision(res.decision);
        setDetailLoadedAtMs(nowMs);
        setNowTickMs(nowMs);
      } catch (err) {
        if (seq !== detailSeqRef.current) {
          return;
        }
        if (err instanceof DOMException && err.name === "AbortError") {
          return;
        }
        setDetailDecision(null);
        setDetailError(
          err instanceof Error ? err.message : "Failed to load location details.",
        );
      } finally {
        if (seq === detailSeqRef.current) {
          setDetailLoading(false);
        }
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

  const replayGroups = useMemo(() => {
    if (mode !== "REPLAY") {
      return { archived: visibleLocations, outsideArchive: [] as LocationInfo[] };
    }
    const archived: LocationInfo[] = [];
    const outsideArchive: LocationInfo[] = [];
    for (const loc of visibleLocations) {
      if (decisionsByLocation.has(loc.id)) {
        archived.push(loc);
      } else {
        outsideArchive.push(loc);
      }
    }
    return { archived, outsideArchive };
  }, [mode, visibleLocations, decisionsByLocation]);

  const riskOverview = useMemo(
    () =>
      summarizeRiskOverview(
        locations,
        decisionsByLocation,
        mode,
        dashboardLoadedAtMs,
        nowTickMs,
      ),
    [locations, decisionsByLocation, mode, dashboardLoadedAtMs, nowTickMs],
  );

  const hasStaleDecision = useMemo(() => {
    if (!decisionsResp || mode === "REPLAY") {
      return false;
    }
    if (decisionsResp.status === "stale") {
      return true;
    }
    return decisionsResp.decisions.some((d) => {
      if (d.decision_status === "STALE") {
        return true;
      }
      const age = computeEffectiveAgeSeconds(d, dashboardLoadedAtMs, nowTickMs);
      return age !== null && age > STALE_MAX_SECONDS;
    });
  }, [decisionsResp, mode, dashboardLoadedAtMs, nowTickMs]);

  const testProvenanceSummary = useMemo(() => {
    if (mode !== "TEST") {
      return "";
    }
    const list = decisionsResp?.decisions ?? [];
    if (list.length === 0) {
      return "Practice / Test mode (TEST) — no saved test forecasts loaded for this night yet.";
    }
    const provs = new Set(list.map((d) => d.source_provenance || "unknown"));
    if (provs.has("synthetic_fixture") && provs.has("actual_open_meteo")) {
      return "Practice / Test mode (TEST) — includes both persisted Open-Meteo data and synthetic fixtures (check source label on each card).";
    }
    if (provs.has("synthetic_fixture")) {
      return "Practice / Test mode (TEST) — showing synthetic test fixtures (simulated data, not real weather).";
    }
    if (provs.size === 1 && provs.has("actual_open_meteo")) {
      return "Practice / Test mode (TEST) — persisted Open-Meteo forecasts saved in the isolated TEST partition (not actionable live warnings).";
    }
    return "Practice / Test mode (TEST) — persisted forecast source provenance is unknown or unverified for one or more cards.";
  }, [mode, decisionsResp]);

  const inspectedLocation = useMemo(
    () => locations.find((loc) => loc.id === inspectedLocId) ?? null,
    [locations, inspectedLocId],
  );

  const effectiveDetailAgeSeconds = useMemo(
    () => computeEffectiveAgeSeconds(detailDecision, detailLoadedAtMs, nowTickMs),
    [detailDecision, detailLoadedAtMs, nowTickMs],
  );

  const isLocalDemo = Boolean(health?.local_demo || decisionsResp?.local_demo);

  return (
    <div className="app-shell">
      <header className="top-banner">
        <div className="top-banner__inner">
          <div className="brand-block">
            <div className="brand-title-row">
              <h1 className="brand-title">Pala</h1>
              <span className="demo-badge">
                {isLocalDemo ? "LOCAL DEMO (SQLite)" : "LOCAL READ-ONLY"}
              </span>
            </div>
            <p className="brand-subtitle">
              Frost-Risk Outlook for Rajasthan Mustard Districts
            </p>
          </div>

          <div className="telegram-status-box" role="note" aria-label="Telegram alert status">
            <strong>Telegram Alerts: Unavailable locally</strong>
            <span>Simulated offline only; no live subscriptions or messages sent.</span>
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
                  onClick={() => setMode(item.mode)}
                >
                  <span className="mode-tab__title">{item.title}</span>
                  <span className="mode-tab__sub">{item.subtitle}</span>
                </button>
              );
            })}
          </div>

          <div className="filters-row">
            <div className="field-group">
              <label htmlFor="night-date-input">Night Date (Morning of D+1)</label>
              <input
                id="night-date-input"
                type="date"
                className="field-control"
                value={activeNightDate}
                onChange={(e) => handleNightDateChange(e.target.value)}
              />
              <span className="field-hint">
                Night window: {formatNightWindowLabel(activeNightDate)}
              </span>
            </div>

            <div className="field-group">
              <label htmlFor="location-select">District / Town</label>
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
                onClick={() => void loadDashboard(mode, activeNightDate)}
              >
                {loading ? "Checking…" : "Check Saved Updates"}
              </button>
              <span className="field-hint">
                Reads saved local forecasts only; makes zero external weather calls.
              </span>
            </div>
          </div>
        </section>

        {mode === "TEST" && (
          <div className="callout callout--nonlive" role="note">
            <strong>Local Demonstration Notice</strong>
            <p>{testProvenanceSummary}</p>
          </div>
        )}

        {mode === "REPLAY" && (
          <ReplayNotice
            nightDate={activeNightDate}
            archivedCount={decisionsByLocation.size}
            onSelectReplayDate={handleNightDateChange}
          />
        )}

        {loading && (
          <div className="state-panel" role="status">
            Checking saved {mode} outlook for {activeNightDate}…
          </div>
        )}

        {apiError && (
          <div className="state-panel state-panel--error" role="alert">
            <strong>Service Unreachable:</strong> {apiError}. Do not assume low frost risk when the
            local backend is offline; start <code>py -3.12 -m backend.tools.local_demo serve</code>{" "}
            on <code>127.0.0.1:8000</code> and try again.
          </div>
        )}

        {!loading && !apiError && decisionsResp?.status === "pending" && (
          <div className="state-panel state-panel--pending" role="status">
            <strong>No Saved Data ({mode} · {activeNightDate}):</strong> No persisted decisions exist
            in this mode yet. TEST, LIVE, and REPLAY remain strictly separated.
          </div>
        )}

        {!loading && !apiError && hasStaleDecision && (
          <div className="state-panel state-panel--stale" role="alert">
            <strong>Outdated Forecast Warning:</strong> At least one saved forecast is over 6 hours
            old. Do not rely on outdated cards; refresh the local forecast pipeline before making
            field decisions.
          </div>
        )}

        {!loading && !apiError && locations.length > 0 && (
          <section className="overview-bar" aria-label="Compact risk overview">
            <h2 className="overview-bar__title">
              Overview ({mode} · {activeNightDate})
            </h2>
            <div className="overview-pills">
              <span className="ov-pill ov-pill--elevated">
                Elevated: <strong>{riskOverview.elevated}</strong>
              </span>
              <span className="ov-pill ov-pill--watch">
                Watch: <strong>{riskOverview.watch}</strong>
              </span>
              <span className="ov-pill ov-pill--low">
                Low / Minimal: <strong>{riskOverview.lowOrMinimal}</strong>
              </span>
              <span className="ov-pill ov-pill--uncertain">
                Uncertain: <strong>{riskOverview.uncertain}</strong>
              </span>
              <span className="ov-pill ov-pill--stale">
                Stale / Unavail: <strong>{riskOverview.staleOrUnavailable}</strong>
              </span>
              <span className="ov-pill ov-pill--pending">
                {mode === "REPLAY" ? "Outside Archive" : "Pending"}:{" "}
                <strong>{riskOverview.pending}</strong>
              </span>
            </div>
          </section>
        )}

        {!loading && !apiError && (
          <section aria-label="Location frost-risk decisions">
            {visibleLocations.length === 0 ? (
              <div className="state-panel">No seeded Rajasthan locations returned by `/locations`.</div>
            ) : mode === "REPLAY" ? (
              <div className="replay-groups">
                <div>
                  <div className="section-header-row">
                    <h2>Archived Forecasts Available ({activeNightDate})</h2>
                    <span className="section-meta">
                      {replayGroups.archived.length} location(s) in archive
                    </span>
                  </div>
                  {replayGroups.archived.length === 0 ? (
                    <div className="state-panel state-panel--pending">
                      No archived replay decisions stored for {activeNightDate}.
                    </div>
                  ) : (
                    <div className="cards-grid">
                      {replayGroups.archived.map((loc) => {
                        const dec = decisionsByLocation.get(loc.id) ?? null;
                        return (
                          <LocationCard
                            key={loc.id}
                            location={loc}
                            decision={dec}
                            effectiveAgeSeconds={null}
                            mode={mode}
                            nightDate={activeNightDate}
                            onInspect={(id) => void handleOpenLocationDetail(id)}
                          />
                        );
                      })}
                    </div>
                  )}
                </div>

                {replayGroups.outsideArchive.length > 0 && (
                  <div className="outside-archive-block">
                    <div className="section-header-row">
                      <h2>Outside Available Replay Archive</h2>
                      <span className="section-meta">
                        {replayGroups.outsideArchive.length} district(s) without Single Runs snapshots for {activeNightDate}
                      </span>
                    </div>
                    <div className="cards-grid">
                      {replayGroups.outsideArchive.map((loc) => (
                        <LocationCard
                          key={loc.id}
                          location={loc}
                          decision={null}
                          effectiveAgeSeconds={null}
                          mode={mode}
                          nightDate={activeNightDate}
                          onInspect={(id) => void handleOpenLocationDetail(id)}
                        />
                      ))}
                    </div>
                  </div>
                )}
              </div>
            ) : (
              <>
                <div className="section-header-row">
                  <h2>Mustard Pilot Districts ({activeNightDate})</h2>
                  <span className="section-meta">{visibleLocations.length} location(s)</span>
                </div>
                <div className="cards-grid">
                  {visibleLocations.map((loc) => {
                    const dec = decisionsByLocation.get(loc.id) ?? null;
                    const effAge = computeEffectiveAgeSeconds(
                      dec,
                      dashboardLoadedAtMs,
                      nowTickMs,
                    );
                    return (
                      <LocationCard
                        key={loc.id}
                        location={loc}
                        decision={dec}
                        effectiveAgeSeconds={effAge}
                        mode={mode}
                        nightDate={activeNightDate}
                        onInspect={(id) => void handleOpenLocationDetail(id)}
                      />
                    );
                  })}
                </div>
              </>
            )}
          </section>
        )}
      </main>

      <footer className="app-footer">
        <p>
          Pala Frost-Risk Prototype · Weather data: Open-Meteo (CC-BY 4.0) · Provisional heuristic
          indices are not frost probabilities · Demonstration coordinates only (not farm plots).
        </p>
      </footer>

      <LocationDetailSheet
        location={inspectedLocation}
        decision={detailDecision}
        effectiveAgeSeconds={effectiveDetailAgeSeconds}
        loading={detailLoading}
        error={detailError}
        mode={mode}
        nightDate={activeNightDate}
        onClose={closeDetailModal}
      />
    </div>
  );
}
export default App;
