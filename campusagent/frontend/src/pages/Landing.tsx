import { useEffect, useState } from "react";
import { Link } from "react-router-dom";
import {
  Activity,
  ArrowRight,
  BookOpenCheck,
  Bot,
  Building2,
  Cpu,
  FileText,
  GraduationCap,
  Github,
  Menu,
  MessageSquareText,
  ShieldCheck,
  Sparkles,
  Users,
  X,
} from "lucide-react";
import { ProductDemo } from "@/components/landing/ProductDemo";
import { cn } from "@/lib/utils";

/** The public landing page (M-38). Everything the product does lives at
 *  /app; this page says what it is and gets a visitor there. Figures quoted
 *  here are the measured ones from the repository's eval and load-test
 *  reports, not marketing numbers. */

const GITHUB_URL = "https://github.com/ISHANT57/CampusAI";

const NAV = [
  { href: "#features", label: "Features" },
  { href: "#how", label: "How it works" },
  { href: "#numbers", label: "Results" },
  { href: "#campus", label: "For campuses" },
];

const WORKS_WITH = ["Google Gemini", "OpenAI-compatible APIs", "Ollama (local)", "PostgreSQL", "Qdrant", "OpenTelemetry"];

const FEATURES = [
  {
    icon: BookOpenCheck,
    title: "Answers with sources",
    body: "Every answer cites the handbook, policy or notice it came from, down to the section and page. If the documents do not say, it says so.",
  },
  {
    icon: Bot,
    title: "An agent, not a chatbot",
    body: "It plans, searches your documents, reads whole files when it needs to, calculates, and falls back to the web, then shows each step as it happens.",
  },
  {
    icon: Cpu,
    title: "Your model, your choice",
    body: "Bring your own Gemini or OpenAI-compatible key, or point it at a local model with Ollama, which needs no key at all. Keys are never stored.",
  },
  {
    icon: ShieldCheck,
    title: "Asks before it acts",
    body: "Actions with side effects wait for a person to approve them. Prompt-injection and red-team suites run on every change.",
  },
  {
    icon: Activity,
    title: "See inside every run",
    body: "Live traces from question to model call to search to database, with metrics and a dashboard per tenant. Nothing is a black box.",
  },
  {
    icon: Building2,
    title: "Built to stay up",
    body: "A durable queue, leases that resume interrupted runs, circuit breakers on model providers, and duplicate-request protection. All of it tested by breaking it.",
  },
];

const STEPS = [
  {
    icon: FileText,
    title: "Add your documents",
    body: "Upload handbooks, policies and notices as PDF or Markdown. CampusBrain splits them into passages and indexes them for keyword and semantic search.",
  },
  {
    icon: MessageSquareText,
    title: "Ask in plain words",
    body: "Students ask the way they would ask a senior. The agent decides what to look up, and where, and how many steps it takes.",
  },
  {
    icon: Sparkles,
    title: "Get a cited answer",
    body: "The answer streams in with numbered sources. Follow any citation back to the passage it came from, and watch every step of the run.",
  },
];

const NUMBERS = [
  { value: "0.620", label: "MRR on held-out questions", note: "BM25 retrieval, up from 0.497 for the baseline" },
  { value: "123", label: "runs per minute", note: "one agent process, local k6 load test at 25 users" },
  { value: "7 / 7", label: "failure experiments survived", note: "database and vector-store outages, crashes, model hangs" },
  { value: "1,000+", label: "automated tests", note: "plus eval and red-team gates in CI on every change" },
];

const AUDIENCES = [
  {
    icon: GraduationCap,
    title: "Students",
    body: "Rules, deadlines, fees and contacts, answered at 2 AM, with the page to check it against.",
  },
  {
    icon: Users,
    title: "Faculty and staff",
    body: "Fewer repeated questions in the inbox. Point people to a source instead of retyping it.",
  },
  {
    icon: Building2,
    title: "Administrators",
    body: "Keep documents current in one place, see what people ask, and run it on your own servers if you need to.",
  },
];

export function Landing() {
  const [menuOpen, setMenuOpen] = useState(false);
  const [scrolled, setScrolled] = useState(false);

  useEffect(() => {
    const onScroll = () => setScrolled(window.scrollY > 8);
    onScroll();
    window.addEventListener("scroll", onScroll, { passive: true });
    return () => window.removeEventListener("scroll", onScroll);
  }, []);

  useEffect(() => {
    document.title = "CampusAI: answers from your campus documents";
  }, []);

  return (
    <div className="min-h-full bg-[#0a0b0f] text-[#e7e9ee]">
      {/* --- nav ------------------------------------------------------------ */}
      <header
        className={cn(
          "sticky top-0 z-40 border-b transition-colors",
          scrolled ? "border-white/10 bg-[#0a0b0f]/80 backdrop-blur-md" : "border-transparent",
        )}
      >
        <div className="mx-auto flex h-16 max-w-6xl items-center gap-6 px-5">
          <Link to="/" className="flex items-center gap-2 font-heading text-[15px] font-semibold text-white">
            <span className="flex h-7 w-7 items-center justify-center rounded-lg bg-[var(--color-accent)]">
              <Sparkles size={15} className="text-white" />
            </span>
            CampusAI
          </Link>
          <nav className="hidden items-center gap-6 md:flex" aria-label="Sections">
            {NAV.map((n) => (
              <a key={n.href} href={n.href} className="text-sm text-[#a5acb8] transition-colors hover:text-white">
                {n.label}
              </a>
            ))}
          </nav>
          <div className="ml-auto hidden items-center gap-3 md:flex">
            <a
              href={GITHUB_URL}
              className="flex items-center gap-1.5 text-sm text-[#a5acb8] transition-colors hover:text-white"
            >
              <Github size={16} /> GitHub
            </a>
            <Link
              to="/app"
              className="rounded-lg bg-white px-3.5 py-2 text-sm font-medium text-[#0a0b0f] transition-colors hover:bg-[#e7e9ee]"
            >
              Open the app
            </Link>
          </div>
          <button
            type="button"
            onClick={() => setMenuOpen((o) => !o)}
            aria-label={menuOpen ? "Close menu" : "Open menu"}
            aria-expanded={menuOpen}
            className="ml-auto flex h-10 w-10 items-center justify-center rounded-lg text-[#a5acb8] hover:bg-white/5 md:hidden"
          >
            {menuOpen ? <X size={20} /> : <Menu size={20} />}
          </button>
        </div>
        {menuOpen && (
          <div className="border-t border-white/10 bg-[#0a0b0f] px-5 pb-5 pt-2 md:hidden">
            {NAV.map((n) => (
              <a
                key={n.href}
                href={n.href}
                onClick={() => setMenuOpen(false)}
                className="block py-2.5 text-[15px] text-[#c9ced7]"
              >
                {n.label}
              </a>
            ))}
            <div className="mt-3 flex gap-3">
              <Link to="/app" className="flex-1 rounded-lg bg-white py-2.5 text-center text-sm font-medium text-[#0a0b0f]">
                Open the app
              </Link>
              <a href={GITHUB_URL} className="flex-1 rounded-lg border border-white/15 py-2.5 text-center text-sm text-white">
                GitHub
              </a>
            </div>
          </div>
        )}
      </header>

      <main>
        {/* --- hero ----------------------------------------------------------- */}
        <section className="relative overflow-hidden">
          <div className="landing-grid pointer-events-none absolute inset-0" aria-hidden="true" />
          <div
            className="pointer-events-none absolute left-1/2 top-[-220px] h-[520px] w-[900px] -translate-x-1/2 rounded-full bg-[radial-gradient(closest-side,rgba(225,29,72,0.28),transparent)]"
            aria-hidden="true"
          />
          <div className="relative mx-auto max-w-6xl px-5 pb-20 pt-16 text-center sm:pt-24">
            <a
              href="#how"
              className="landing-rise inline-flex items-center gap-2 rounded-full border border-white/10 bg-white/[0.04] px-3 py-1 text-xs text-[#c9ced7] hover:border-white/20"
            >
              <span className="rounded-full bg-[var(--color-accent)] px-1.5 py-px text-[10px] font-semibold uppercase tracking-wide text-white">
                Open source
              </span>
              Grounded answers for Sitare University
              <ArrowRight size={12} />
            </a>
            <h1 className="landing-rise landing-text-gradient mx-auto mt-6 max-w-4xl font-heading text-4xl font-bold leading-[1.05] tracking-tight sm:text-6xl md:text-7xl">
              Your campus, answered.
            </h1>
            <p
              className="landing-rise mx-auto mt-6 max-w-2xl text-base leading-relaxed text-[#a5acb8] sm:text-lg"
              style={{ animationDelay: "80ms" }}
            >
              CampusAI reads your university's handbooks, policies and notices. Its agent plans, searches and cites
              every source, so students get answers they can check, not guesses.
            </p>
            <div className="landing-rise mt-9 flex flex-col items-center justify-center gap-3 sm:flex-row" style={{ animationDelay: "160ms" }}>
              <Link
                to="/app"
                className="flex w-full items-center justify-center gap-2 rounded-xl bg-[var(--color-accent)] px-5 py-3 text-sm font-semibold text-white shadow-[0_8px_30px_-6px_rgba(225,29,72,0.6)] transition-colors hover:bg-[var(--color-accent-hover)] sm:w-auto"
              >
                Ask your first question <ArrowRight size={16} />
              </Link>
              <a
                href={GITHUB_URL}
                className="flex w-full items-center justify-center gap-2 rounded-xl border border-white/15 bg-white/[0.03] px-5 py-3 text-sm font-medium text-white transition-colors hover:bg-white/[0.08] sm:w-auto"
              >
                <Github size={16} /> View on GitHub
              </a>
            </div>
            <p className="mt-4 text-xs text-[#6f7684]">No sign-up. Bring a free Gemini key, or a local model.</p>

            <div className="landing-rise relative mx-auto mt-16 max-w-5xl" style={{ animationDelay: "240ms" }}>
              <div
                className="pointer-events-none absolute -inset-px rounded-2xl bg-gradient-to-b from-white/25 to-white/0"
                aria-hidden="true"
              />
              <ProductDemo className="relative" />
            </div>
          </div>
        </section>

        {/* --- works with ------------------------------------------------------ */}
        <section className="border-y border-white/[0.06] bg-white/[0.015]">
          <div className="mx-auto flex max-w-6xl flex-col items-center gap-4 px-5 py-8 md:flex-row md:gap-8">
            <span className="shrink-0 text-xs font-medium uppercase tracking-wider text-[#6f7684]">Works with</span>
            <ul className="flex flex-wrap justify-center gap-x-8 gap-y-3 md:justify-start">
              {WORKS_WITH.map((w) => (
                <li key={w} className="text-sm font-medium text-[#8b92a0]">
                  {w}
                </li>
              ))}
            </ul>
          </div>
        </section>

        {/* --- features ---------------------------------------------------------- */}
        <section id="features" className="mx-auto max-w-6xl scroll-mt-20 px-5 py-24">
          <SectionHead
            eyebrow="Features"
            title="Everything a campus assistant should be"
            body="Not a demo wrapped around a model. A tested system with retrieval, an agent, safety checks and the operations to run it."
          />
          <div className="mt-14 grid gap-px overflow-hidden rounded-2xl border border-white/[0.08] bg-white/[0.08] sm:grid-cols-2 lg:grid-cols-3">
            {FEATURES.map((f) => (
              <div key={f.title} className="group bg-[#0d0f14] p-7 transition-colors hover:bg-[#11141b]">
                <span className="flex h-10 w-10 items-center justify-center rounded-xl border border-white/10 bg-white/[0.04] text-[#fb7190] transition-colors group-hover:border-[var(--color-accent)]/50">
                  <f.icon size={18} />
                </span>
                <h3 className="mt-5 font-heading text-lg font-semibold text-white">{f.title}</h3>
                <p className="mt-2 text-sm leading-relaxed text-[#a5acb8]">{f.body}</p>
              </div>
            ))}
          </div>
        </section>

        {/* --- how it works ------------------------------------------------------ */}
        <section id="how" className="scroll-mt-20 border-t border-white/[0.06] bg-gradient-to-b from-white/[0.02] to-transparent">
          <div className="mx-auto max-w-6xl px-5 py-24">
            <SectionHead eyebrow="How it works" title="From PDFs to answers in three steps" />
            <ol className="mt-14 grid gap-6 md:grid-cols-3">
              {STEPS.map((s, i) => (
                <li key={s.title} className="relative rounded-2xl border border-white/[0.08] bg-[#0d0f14] p-7">
                  <div className="flex items-center justify-between">
                    <span className="flex h-10 w-10 items-center justify-center rounded-xl bg-[var(--color-accent)]/15 text-[#fb7190]">
                      <s.icon size={18} />
                    </span>
                    <span className="mono text-sm text-[#4b515d]">0{i + 1}</span>
                  </div>
                  <h3 className="mt-5 font-heading text-lg font-semibold text-white">{s.title}</h3>
                  <p className="mt-2 text-sm leading-relaxed text-[#a5acb8]">{s.body}</p>
                </li>
              ))}
            </ol>
          </div>
        </section>

        {/* --- numbers ------------------------------------------------------------ */}
        <section id="numbers" className="mx-auto max-w-6xl scroll-mt-20 px-5 py-24">
          <SectionHead
            eyebrow="Results"
            title="Measured, not promised"
            body="Every figure below comes from a report in the repository: the retrieval evaluation, the load test and the failure experiments."
          />
          <dl className="mt-14 grid gap-6 sm:grid-cols-2 lg:grid-cols-4">
            {NUMBERS.map((n) => (
              <div key={n.label} className="rounded-2xl border border-white/[0.08] bg-[#0d0f14] p-6">
                <dt className="sr-only">{n.label}</dt>
                <dd>
                  <div className="landing-text-gradient font-heading text-4xl font-bold tracking-tight">{n.value}</div>
                  <div className="mt-2 text-sm font-medium text-white">{n.label}</div>
                  <div className="mt-1 text-xs leading-relaxed text-[#6f7684]">{n.note}</div>
                </dd>
              </div>
            ))}
          </dl>
        </section>

        {/* --- audiences ----------------------------------------------------------- */}
        <section id="campus" className="scroll-mt-20 border-t border-white/[0.06]">
          <div className="mx-auto max-w-6xl px-5 py-24">
            <SectionHead eyebrow="For campuses" title="One place everyone can ask" />
            <div className="mt-14 grid gap-6 md:grid-cols-3">
              {AUDIENCES.map((a) => (
                <div key={a.title} className="rounded-2xl border border-white/[0.08] bg-[#0d0f14] p-7">
                  <a.icon size={20} className="text-[#fb7190]" />
                  <h3 className="mt-4 font-heading text-lg font-semibold text-white">{a.title}</h3>
                  <p className="mt-2 text-sm leading-relaxed text-[#a5acb8]">{a.body}</p>
                </div>
              ))}
            </div>
          </div>
        </section>

        {/* --- final call to action ------------------------------------------------- */}
        <section className="px-5 pb-24">
          <div className="relative mx-auto max-w-6xl overflow-hidden rounded-3xl border border-white/10 bg-[#0d0f14] px-6 py-16 text-center sm:px-12">
            <div
              className="pointer-events-none absolute inset-x-0 bottom-[-180px] mx-auto h-[360px] w-[700px] max-w-full rounded-full bg-[radial-gradient(closest-side,rgba(225,29,72,0.3),transparent)]"
              aria-hidden="true"
            />
            <h2 className="relative font-heading text-3xl font-bold tracking-tight text-white sm:text-4xl">
              Ask it something only your handbook knows.
            </h2>
            <p className="relative mx-auto mt-4 max-w-xl text-[#a5acb8]">
              Try it on Sitare's documents now, or run the whole platform on your own machine with Docker Compose.
            </p>
            <div className="relative mt-8 flex flex-col justify-center gap-3 sm:flex-row">
              <Link
                to="/app"
                className="flex items-center justify-center gap-2 rounded-xl bg-white px-5 py-3 text-sm font-semibold text-[#0a0b0f] hover:bg-[#e7e9ee]"
              >
                Open the app <ArrowRight size={16} />
              </Link>
              <a
                href={GITHUB_URL}
                className="flex items-center justify-center gap-2 rounded-xl border border-white/15 px-5 py-3 text-sm font-medium text-white hover:bg-white/[0.06]"
              >
                <Github size={16} /> Self-host it
              </a>
            </div>
          </div>
        </section>
      </main>

      {/* --- footer ------------------------------------------------------------------ */}
      <footer className="border-t border-white/[0.06]">
        <div className="mx-auto flex max-w-6xl flex-col items-center justify-between gap-4 px-5 py-8 text-sm text-[#6f7684] sm:flex-row">
          <div className="flex items-center gap-2">
            <span className="flex h-6 w-6 items-center justify-center rounded-md bg-[var(--color-accent)]">
              <Sparkles size={12} className="text-white" />
            </span>
            <span className="font-heading font-semibold text-[#c9ced7]">CampusAI</span>
            <span>· © 2026</span>
          </div>
          <nav className="flex gap-6" aria-label="Footer">
            <Link to="/app" className="hover:text-white">
              App
            </Link>
            <Link to="/settings" className="hover:text-white">
              Connect a model
            </Link>
            <a href={GITHUB_URL} className="hover:text-white">
              GitHub
            </a>
          </nav>
        </div>
      </footer>
    </div>
  );
}

function SectionHead({ eyebrow, title, body }: { eyebrow: string; title: string; body?: string }) {
  return (
    <div className="mx-auto max-w-2xl text-center">
      <div className="text-xs font-semibold uppercase tracking-[0.18em] text-[#fb7190]">{eyebrow}</div>
      <h2 className="mt-3 font-heading text-3xl font-bold tracking-tight text-white sm:text-4xl">{title}</h2>
      {body && <p className="mt-4 text-[15px] leading-relaxed text-[#a5acb8]">{body}</p>}
    </div>
  );
}
