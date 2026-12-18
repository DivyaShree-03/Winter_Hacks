import { VERIFIED_REPLAY_DATES } from "../api";

interface ReplayNoticeProps {
  nightDate: string;
  onSelectReplayDate: (dateStr: string) => void;
}

export function ReplayNotice({ nightDate, onSelectReplayDate }: ReplayNoticeProps) {
  return (
    <section className="callout callout--replay" aria-label="Historical replay information">
      <div className="replay-header-row">
        <div>
          <strong>Historical Replay (Single Runs API Archive — Non-Live)</strong>
          <p>
            Select an archived night date and inspect persisted Gate 3 Single Runs decisions.
            Archived snapshots currently cover Fatehpur and Churu for 2026-12-15, 2026-12-16, and
            2026-12-17 using 18:00 UTC runs evaluated at simulated 09:00 IST with an assumed 6.0h
            release margin.
          </p>
        </div>
      </div>

      <div className="replay-quick-dates" role="group" aria-label="Verified archived replay dates">
        <span className="replay-quick-label">Verified local replay dates:</span>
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
        Evaluation honesty notice: Primary WMO SYNOP station logs (Churu 42170, Sikar 42249) lack
        verified field frost labels; therefore,{" "}
        <strong>the existing evaluation does not establish frost prediction accuracy</strong>.
      </p>
    </section>
  );
}
