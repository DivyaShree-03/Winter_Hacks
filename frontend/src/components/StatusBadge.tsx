import type { CardStateLabel } from "../types";

interface StatusBadgeProps {
  status: CardStateLabel | string;
}

const BADGE_CONFIG: Record<string, { label: string; symbol: string; className: string }> = {
  ELEVATED: {
    label: "ELEVATED RISK",
    symbol: "▲",
    className: "badge badge--elevated",
  },
  WATCH: {
    label: "WATCH",
    symbol: "◆",
    className: "badge badge--watch",
  },
  LOW: {
    label: "LOW RISK",
    symbol: "●",
    className: "badge badge--low",
  },
  MINIMAL: {
    label: "MINIMAL",
    symbol: "○",
    className: "badge badge--minimal",
  },
  UNCERTAIN: {
    label: "UNCERTAIN",
    symbol: "?",
    className: "badge badge--uncertain",
  },
  STALE: {
    label: "STALE (>6h)",
    symbol: "⏱",
    className: "badge badge--stale",
  },
  UNAVAILABLE: {
    label: "UNAVAILABLE",
    symbol: "✕",
    className: "badge badge--unavailable",
  },
  PENDING: {
    label: "PENDING",
    symbol: "…",
    className: "badge badge--pending",
  },
};

export function StatusBadge({ status }: StatusBadgeProps) {
  const key = String(status || "UNAVAILABLE").toUpperCase();
  const cfg = BADGE_CONFIG[key] ?? {
    label: key,
    symbol: "!",
    className: "badge badge--unavailable",
  };
  return (
    <span className={cfg.className} aria-label={`Status: ${cfg.label}`}>
      <span aria-hidden="true">{cfg.symbol}</span>
      <span>{cfg.label}</span>
    </span>
  );
}
