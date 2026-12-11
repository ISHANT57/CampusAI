import type { RunStatus } from "@/api/types";
import { cn } from "@/lib/utils";

const STYLES: Record<string, string> = {
  connecting: "text-[var(--color-muted)]",
  created: "text-[var(--color-muted)]",
  running: "text-[var(--color-accent)]",
  awaiting_approval: "text-[var(--color-warn)]",
  completed: "text-[var(--color-ok)]",
  failed: "text-[var(--color-bad)]",
  cancelled: "text-[var(--color-warn)]",
  timed_out: "text-[var(--color-warn)]",
};

/* A `created` run is waiting in the durable queue (M-18): for a moment
   normally, longer when every slot is busy or after a restart put it back.
   "queued" says that; "created" did not. */
const LABELS: Record<string, string> = { created: "queued", awaiting_approval: "needs your approval" };

export function StatusBadge({ status }: { status: RunStatus | "connecting" }) {
  const live = status === "running" || status === "connecting" || status === "created";
  return (
    <span className={cn("flex items-center gap-1.5 text-xs", STYLES[status] ?? "text-[var(--color-muted)]")}>
      <span className={cn("h-1.5 w-1.5 rounded-full bg-current", live && "animate-breathe")} />
      {LABELS[status] ?? status}
    </span>
  );
}
