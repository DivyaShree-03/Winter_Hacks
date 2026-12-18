import { VERIFIED_REPLAY_DATES } from "../api";

interface ReplayNoticeProps {
  nightDate: string;
  archivedCount: number;
  onSelectReplayDate: (dateStr: string) => void;
}

export function ReplayNotice({
  nightDate,
  archivedCount,
  onSelectReplayDate,
}: ReplayNoticeProps) {
  return (
    <section className="callout callout--replay" aria-label="Historical replay information">
      <div>
        <strong>Past Nights Archive (Historical Replay — Not a Current Warning)</strong>
        <p>
          Archived Single Runs replays for Fatehpur and Churu (2026-12-15 to 2026-12-17) evaluated
          at 09:00 IST with a conservative 6.0-hour assumed model release margin.{" "}
          <strong>{archivedCount}</strong> location(s) found for {nightDate}.
        </p>
      </div>

      <div className="replay-quick-dates" role="group" aria-label="Archived replay dates">
        <span className="replay-quick-label">Archived dates:</span>
        {VERIFIED_REPLAY_DATES.map((d) => (
          <button
            key={d}
            type="button"
            className={`btn btn--chip ${nightDate === d ? "btn--chip-active" : ""}`}
            onClick={() => onSelectReplayDate(d)}
          >
            {d}
          </button>
        ))}
      </div>

      <p className="replay-accuracy-disclaimer">
        Evaluation notice: Nearby WMO station logs (Churu 42170, Sikar 42249) lack verified field
        frost labels, so <strong>the existing evaluation does not establish frost prediction accuracy</strong>.
      </p>
    </section>
  );
}
