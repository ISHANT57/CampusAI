import type { StoredStep } from "@/api/types";

/** A numbered citation, shown in the source-chip strip and the Sources rail.
 *
 *  Built only from web_search and knowledge_search observations — a
 *  calculator result has no title, domain, or snippet to show as a source,
 *  and fabricating one would be worse than omitting it.
 *
 *  The number is the one the model was shown, so "[3]" in the answer is source
 *  3 here: the server stores it with each observation (meta.source_numbers)
 *  and a passage found twice has one number. Runs stored before that carry no
 *  numbers and are numbered in step order. */
export interface Source {
  index: number;
  kind: "web" | "knowledge";
  title: string;
  snippet: string;
  domain?: string;
  url?: string;
  documentId?: number;
  pageNumber?: number;
}

function domainOf(url: string): string {
  try {
    return new URL(url).hostname.replace(/^www\./, "");
  } catch {
    return url;
  }
}

/** Requires the STORED steps (GET /runs/{id}), not the live SSE summary —
 *  the stream only carries a 600-char truncated preview string, not the
 *  structured per-result list this needs. So the rail can only be fully
 *  populated once a run finishes and the full record loads, same as the
 *  existing token/step totals on the run header. */
export function extractSources(steps: StoredStep[]): Source[] {
  const sources = new Map<number, Source>();
  let last = 0;

  for (const step of steps) {
    if (step.kind !== "observation") continue;
    if (step.tool_name !== "web_search" && step.tool_name !== "knowledge_search") continue;

    const output = step.output as
      | { ok?: boolean; data?: unknown; meta?: { source_numbers?: unknown } }
      | null;
    if (!output?.ok || !Array.isArray(output.data)) continue;

    const numbers = Array.isArray(output.meta?.source_numbers) ? output.meta.source_numbers : [];
    for (const [i, item] of (output.data as Record<string, unknown>[]).entries()) {
      const given: unknown = numbers[i];
      const index = typeof given === "number" ? given : last + 1;
      last = Math.max(last, index);
      if (sources.has(index)) continue;
      if (step.tool_name === "web_search") {
        const url = typeof item.url === "string" ? item.url : "";
        sources.set(index, {
          index,
          kind: "web",
          title: String(item.title || url || "(untitled)"),
          snippet: String(item.content ?? ""),
          domain: url ? domainOf(url) : undefined,
          url: url || undefined,
        });
      } else {
        sources.set(index, {
          index,
          kind: "knowledge",
          title: `Document ${item.document_id ?? "?"}`,
          snippet: String(item.text ?? ""),
          documentId: typeof item.document_id === "number" ? item.document_id : undefined,
          pageNumber: typeof item.page_number === "number" ? item.page_number : undefined,
        });
      }
    }
  }

  return [...sources.values()].sort((a, b) => a.index - b.index);
}
