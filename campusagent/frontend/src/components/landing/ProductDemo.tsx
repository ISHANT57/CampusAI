import { useEffect, useRef, useState } from "react";
import { BookOpen, CheckCircle2, Pause, Play, Search, Sparkles } from "lucide-react";
import { cn } from "@/lib/utils";

/** The landing page's hero "video": a looping, scripted replay of what the
 *  real app does with one question -- plan, knowledge_search, passages, a
 *  cited answer -- drawn in the app's own (light) style. Built in code
 *  rather than recorded so it stays sharp at any width and costs no
 *  download. A sample, labelled as one: the passages are illustrative.
 *
 *  Motion: pauses off-screen, has a pause button (moving content longer
 *  than five seconds must be stoppable), and shows the finished frame
 *  without animating when the visitor prefers reduced motion. */

const QUESTION = "What is the hostel curfew, and what happens if I come back late?";
const ANSWER_PARTS: { text: string; cite?: number }[] = [
  { text: "Hostel gates close at 10:00 PM on weekdays and 11:00 PM on weekends." , cite: 1 },
  { text: " A student returning later needs a late-entry pass approved by the warden in advance." , cite: 2 },
  { text: " Repeated unapproved late entries are reported to the Dean of Students." , cite: 2 },
];
const PASSAGES = [
  { n: 1, source: "Hostel Handbook", where: "§4.2 · p. 12", score: "0.91" },
  { n: 2, source: "Student Code of Conduct", where: "§7.3 · p. 31", score: "0.84" },
  { n: 3, source: "Warden's office notice", where: "Aug 2026", score: "0.62" },
];

// Timeline, in ms from the start of a loop.
const TYPE_MS = 32;
const T_TYPED = QUESTION.length * TYPE_MS;
const T_PLAN = T_TYPED + 500;
const T_TOOL = T_PLAN + 900;
const T_PASSAGES = T_TOOL + 1100;
const T_ANSWER = T_PASSAGES + 1300;
const ANSWER_WORDS = ANSWER_PARTS.map((p) => p.text.split(/(?<= )/));
const WORD_COUNT = ANSWER_WORDS.reduce((n, w) => n + w.length, 0);
const WORD_MS = 55;
const T_DONE = T_ANSWER + WORD_COUNT * WORD_MS + 300;
const T_LOOP = T_DONE + 4200;
const TICK = 40;

function usePrefersReducedMotion(): boolean {
  const [reduced, setReduced] = useState(
    () => typeof window !== "undefined" && window.matchMedia?.("(prefers-reduced-motion: reduce)").matches,
  );
  useEffect(() => {
    const mq = window.matchMedia?.("(prefers-reduced-motion: reduce)");
    if (!mq) return;
    const on = () => setReduced(mq.matches);
    mq.addEventListener("change", on);
    return () => mq.removeEventListener("change", on);
  }, []);
  return reduced;
}

export function ProductDemo({ className }: { className?: string }) {
  const reduced = usePrefersReducedMotion();
  const [paused, setPaused] = useState(false);
  const [visible, setVisible] = useState(true);
  const [elapsed, setElapsed] = useState(0);
  const ref = useRef<HTMLDivElement>(null);

  useEffect(() => {
    const el = ref.current;
    if (!el || typeof IntersectionObserver === "undefined") return;
    const io = new IntersectionObserver(([entry]) => setVisible(entry.isIntersecting), { threshold: 0.15 });
    io.observe(el);
    return () => io.disconnect();
  }, []);

  const running = !reduced && !paused && visible;
  useEffect(() => {
    if (!running) return;
    const id = window.setInterval(() => setElapsed((t) => (t + TICK >= T_LOOP ? 0 : t + TICK)), TICK);
    return () => window.clearInterval(id);
  }, [running]);

  const t = reduced ? T_DONE : elapsed;
  const typed = QUESTION.slice(0, Math.min(QUESTION.length, Math.floor(t / TYPE_MS)));
  const wordsShown = t < T_ANSWER ? 0 : Math.min(WORD_COUNT, Math.floor((t - T_ANSWER) / WORD_MS) + 1);
  const done = t >= T_DONE;

  return (
    <div
      ref={ref}
      className={cn(
        "relative overflow-hidden rounded-2xl border border-white/10 bg-[var(--color-bg)] text-left shadow-[0_30px_120px_-20px_rgba(225,29,72,0.35)]",
        className,
      )}
    >
      {/* window chrome */}
      <div className="flex items-center gap-2 border-b border-[var(--color-border)] bg-[var(--color-surface)] px-4 py-2.5">
        <span className="h-2.5 w-2.5 rounded-full bg-[#ff5f57]" />
        <span className="h-2.5 w-2.5 rounded-full bg-[#febc2e]" />
        <span className="h-2.5 w-2.5 rounded-full bg-[#28c840]" />
        <span className="mono ml-3 hidden truncate text-[11px] text-[var(--color-faint)] sm:block">campusai / app</span>
        <span className="ml-auto rounded-full bg-[var(--color-surface-2)] px-2 py-0.5 text-[10px] font-medium uppercase tracking-wider text-[var(--color-muted)]">
          Demo · sample answer
        </span>
        {!reduced && (
          <button
            type="button"
            onClick={() => setPaused((p) => !p)}
            aria-label={paused ? "Play demo" : "Pause demo"}
            className="flex h-7 w-7 items-center justify-center rounded-md text-[var(--color-muted)] hover:bg-[var(--color-surface-2)] hover:text-[var(--color-text)]"
          >
            {paused ? <Play size={14} /> : <Pause size={14} />}
          </button>
        )}
      </div>

      <div className="grid min-h-[420px] grid-cols-1 md:grid-cols-[180px_1fr]" aria-hidden="true">
        {/* sidebar */}
        <div className="hidden border-r border-[var(--color-border)] bg-[var(--color-surface)] p-3 md:block">
          <div className="mb-3 rounded-lg bg-[var(--color-accent)] px-2 py-1.5 text-center text-[11px] font-medium text-white">
            + New query
          </div>
          {["Exam re-evaluation fees", "Library hours in exam week", "Scholarship contacts"].map((g) => (
            <div key={g} className="flex items-center gap-1.5 truncate rounded-md px-1.5 py-1.5 text-[11px] text-[var(--color-muted)]">
              <span className="h-1.5 w-1.5 shrink-0 rounded-full bg-[var(--color-ok)]" />
              <span className="truncate">{g}</span>
            </div>
          ))}
        </div>

        {/* run */}
        <div className="flex flex-col gap-3 p-4 sm:p-5">
          <div className="rounded-xl border border-[var(--color-border)] bg-[var(--color-surface)] px-3.5 py-3 text-[13px] text-[var(--color-text)]">
            {typed}
            {t < T_PLAN && <span className="ml-0.5 inline-block h-4 w-[2px] translate-y-[3px] animate-pulse bg-[var(--color-accent)]" />}
          </div>

          <Step show={t >= T_PLAN} icon={<Sparkles size={13} />} label="Plan">
            Look up the hostel rules on entry times, then what applies to a late return.
          </Step>

          <Step show={t >= T_TOOL} icon={<Search size={13} />} label="Tool call" busy={t < T_PASSAGES}>
            <span className="mono text-[11px]">
              knowledge_search{" "}
              <span className="text-[var(--color-muted)]">{'{"query": "hostel curfew late entry"}'}</span>
            </span>
          </Step>

          <Step show={t >= T_PASSAGES} icon={<BookOpen size={13} />} label="3 passages from your documents">
            <div className="mt-1.5 grid gap-1.5 sm:grid-cols-3">
              {PASSAGES.map((p, i) => (
                <div
                  key={p.n}
                  className="landing-rise rounded-lg border border-[var(--color-border)] bg-[var(--color-bg)] px-2 py-1.5"
                  style={{ animationDelay: `${i * 120}ms` }}
                >
                  <div className="flex items-center gap-1 text-[11px] font-medium text-[var(--color-text)]">
                    <span className="mono text-[var(--color-accent)]">[{p.n}]</span>
                    <span className="truncate">{p.source}</span>
                  </div>
                  <div className="mono mt-0.5 flex justify-between text-[10px] text-[var(--color-faint)]">
                    <span>{p.where}</span>
                    <span>{p.score}</span>
                  </div>
                </div>
              ))}
            </div>
          </Step>

          {t >= T_ANSWER && (
            <div className="landing-rise rounded-xl border border-[var(--color-accent-tint-border)] bg-[var(--color-surface)] px-3.5 py-3">
              <div className="mb-1 text-[10px] font-semibold uppercase tracking-wider text-[var(--color-accent)]">Answer</div>
              <p className="text-[13px] leading-relaxed text-[var(--color-text)]">
                <AnswerText wordsShown={wordsShown} />
              </p>
              {done && (
                <div className="landing-rise mt-2 flex items-center gap-1.5 text-[11px] text-[var(--color-ok)]">
                  <CheckCircle2 size={13} /> Completed · 3 steps · 2 sources cited
                </div>
              )}
            </div>
          )}
        </div>
      </div>
      <p className="sr-only">
        A demonstration: a student asks about the hostel curfew; the agent plans, searches the university's documents,
        finds three passages, and answers with citations to the Hostel Handbook and the Student Code of Conduct.
      </p>
    </div>
  );
}

function Step({
  show,
  icon,
  label,
  busy,
  children,
}: {
  show: boolean;
  icon: React.ReactNode;
  label: string;
  busy?: boolean;
  children: React.ReactNode;
}) {
  if (!show) return null;
  return (
    <div className="landing-rise flex gap-2.5">
      <span className="mt-0.5 flex h-6 w-6 shrink-0 items-center justify-center rounded-md bg-[var(--color-accent-tint)] text-[var(--color-accent)]">
        {icon}
      </span>
      <div className="min-w-0 flex-1">
        <div className="flex items-center gap-1.5 text-[11px] font-semibold text-[var(--color-muted)]">
          {label}
          {busy && <span className="h-1.5 w-1.5 animate-breathe rounded-full bg-[var(--color-accent)]" />}
        </div>
        <div className="text-[12px] text-[var(--color-text)]">{children}</div>
      </div>
    </div>
  );
}

function AnswerText({ wordsShown }: { wordsShown: number }) {
  let left = wordsShown;
  return (
    <>
      {ANSWER_PARTS.map((part, i) => {
        const words = ANSWER_WORDS[i];
        const n = Math.max(0, Math.min(words.length, left));
        left -= words.length;
        if (n === 0) return null;
        const complete = n === words.length;
        return (
          <span key={i}>
            {words.slice(0, n).join("")}
            {complete && part.cite && (
              <sup className="mono ml-0.5 rounded bg-[var(--color-accent-tint)] px-1 text-[10px] text-[var(--color-accent)]">
                {part.cite}
              </sup>
            )}
          </span>
        );
      })}
    </>
  );
}
