import type { DiffReport, Run, RunListItem, Trial } from "./types";

export class ApiError extends Error {
  constructor(
    public status: number,
    message: string,
  ) {
    super(message);
  }
}

// A static build (VITE_STATIC=1) reads JSON files written by `agentproof export-static`
// instead of calling the API. The files mirror the API responses, so the types are shared.
export const STATIC = import.meta.env.VITE_STATIC === "1";
const DATA = `${import.meta.env.BASE_URL}data`;

async function get<T>(path: string): Promise<T> {
  const response = await fetch(path, { headers: { Accept: "application/json" } });
  if (!response.ok) {
    let detail = response.statusText;
    try {
      const body = await response.json();
      detail = typeof body.detail === "string" ? body.detail : JSON.stringify(body.detail);
    } catch {
      // keep statusText
    }
    throw new ApiError(response.status, detail || `HTTP ${response.status}`);
  }
  return (await response.json()) as T;
}

function seg(value: string | number): string {
  return encodeURIComponent(String(value));
}

const live = {
  runs: (suite?: string) => get<RunListItem[]>(suite ? `/api/runs?suite=${encodeURIComponent(suite)}` : "/api/runs"),
  run: (id: string) => get<Run>(`/api/runs/${encodeURIComponent(id)}`),
  trial: (runId: string, taskId: string, index: number) =>
    get<Trial>(
      `/api/runs/${encodeURIComponent(runId)}/tasks/${encodeURIComponent(taskId)}/trials/${index}`,
    ),
  diff: (base: string, head: string, tolerance = 0) =>
    get<DiffReport>(
      `/api/diff?base=${encodeURIComponent(base)}&head=${encodeURIComponent(head)}&tolerance=${tolerance}`,
    ),
};

const snapshot: typeof live = {
  runs: async (suite) => {
    const all = await get<RunListItem[]>(`${DATA}/runs.json`);
    return suite ? all.filter((r) => r.suite === suite) : all;
  },
  run: (id) => get<Run>(`${DATA}/runs/${seg(id)}.json`),
  trial: (runId, taskId, index) => get<Trial>(`${DATA}/trials/${seg(runId)}/${seg(taskId)}/${index}.json`),
  // The gate cannot run on a static host, so diffs are precomputed at tolerance 0 for runs of one suite.
  diff: async (base, head) => {
    try {
      return await get<DiffReport>(`${DATA}/diffs/${seg(base)}__${seg(head)}.json`);
    } catch (error) {
      if (error instanceof ApiError && error.status === 404) {
        throw new ApiError(404, "This comparison is not in the static demo. Pick two runs of the same suite.");
      }
      throw error;
    }
  },
};

export const api = STATIC ? snapshot : live;
