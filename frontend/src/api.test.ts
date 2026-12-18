import assert from "node:assert/strict";
import test from "node:test";
import {
  computeEffectiveAgeSeconds,
  formatNightWindowLabel,
  formatSourceProvenanceLabel,
  STALE_MAX_SECONDS,
  summarizeRiskOverview,
} from "./api.ts";
import type { DecisionCard, LocationInfo } from "./types.ts";

function makeDecision(overrides: Partial<DecisionCard> = {}): DecisionCard {
  return {
    location_id: "fatehpur-sikar",
    location_label: "Fatehpur",
    night_date: "2026-12-19",
    data_mode: "TEST",
    decision_status: "OK",
    risk_band: "MINIMAL",
    score: 0.0,
    candidate_score: 0.0,
    min_model_temp_c: 8.0,
    max_model_temp_c: 9.0,
    model_spread_c: 1.0,
    coldest_model: null,
    available_models: ["jma_seamless", "ecmwf_ifs025"],
    missing_models: {},
    individual_models: {},
    reasons: [],
    advisory: "Lower frost risk in the available forecast; conditions can change.",
    fetched_at: "2026-12-18T09:00:00+05:30",
    evaluated_at: "2026-12-18T09:00:00+05:30",
    forecast_age_seconds: 3600,
    scoring_config_version: "v1-provisional-baseline",
    source: "open-meteo-forecast",
    source_provenance: "actual_open_meteo",
    ...overrides,
  };
}

test("computeEffectiveAgeSeconds ticks while open and crosses 6h threshold", () => {
  const loadedAt = 1_700_000_000_000;
  const card = makeDecision({ forecast_age_seconds: STALE_MAX_SECONDS - 10 });
  const initialAge = computeEffectiveAgeSeconds(card, loadedAt, loadedAt);
  assert.equal(initialAge, STALE_MAX_SECONDS - 10);
  assert.ok(initialAge! <= STALE_MAX_SECONDS);

  const after30s = computeEffectiveAgeSeconds(card, loadedAt, loadedAt + 30_000);
  assert.equal(after30s, STALE_MAX_SECONDS + 20);
  assert.ok(after30s! > STALE_MAX_SECONDS);

  // REPLAY never computes live age
  const replayCard = makeDecision({ data_mode: "REPLAY", forecast_age_seconds: null });
  assert.equal(computeEffectiveAgeSeconds(replayCard, loadedAt, loadedAt + 99_000), null);
});

test("summarizeRiskOverview counts live stale crossing and actual states", () => {
  const locs: LocationInfo[] = [
    { id: "fatehpur-sikar", label: "Fatehpur", district: "Sikar", state: "Rajasthan" },
    { id: "churu-churu", label: "Churu", district: "Churu", state: "Rajasthan" },
    { id: "nagaur-nagaur", label: "Nagaur", district: "Nagaur", state: "Rajasthan" },
  ];
  const loadedAt = 1_700_000_000_000;
  const map = new Map<string, DecisionCard>([
    ["fatehpur-sikar", makeDecision({ location_id: "fatehpur-sikar", forecast_age_seconds: STALE_MAX_SECONDS - 5 })],
    ["churu-churu", makeDecision({ location_id: "churu-churu", decision_status: "UNCERTAIN", risk_band: "UNCERTAIN", score: null, forecast_age_seconds: 600 })],
  ]);

  const beforeTick = summarizeRiskOverview(locs, map, "TEST", loadedAt, loadedAt);
  assert.equal(beforeTick.lowOrMinimal, 1);
  assert.equal(beforeTick.uncertain, 1);
  assert.equal(beforeTick.staleOrUnavailable, 0);
  assert.equal(beforeTick.pending, 1);

  // 20 seconds later, Fatehpur crosses 6h and automatically flips into staleOrUnavailable!
  const afterTick = summarizeRiskOverview(locs, map, "TEST", loadedAt, loadedAt + 20_000);
  assert.equal(afterTick.lowOrMinimal, 0);
  assert.equal(afterTick.staleOrUnavailable, 1);
  assert.equal(afterTick.uncertain, 1);
  assert.equal(afterTick.pending, 1);
});

test("formatSourceProvenanceLabel distinguishes actual, synthetic, and unknown", () => {
  assert.match(formatSourceProvenanceLabel("actual_open_meteo", "open-meteo-forecast"), /Actual Open-Meteo/i);
  assert.match(formatSourceProvenanceLabel("synthetic_fixture", "synthetic-test-fixture"), /Synthetic/i);
  assert.match(formatSourceProvenanceLabel("unknown", "unknown"), /Unknown/i);
  assert.equal(formatNightWindowLabel("2026-12-19"), "2026-12-18 18:00 IST – 2026-12-19 08:00 IST");
});
