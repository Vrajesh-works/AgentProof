import { afterEach, describe, expect, it, vi } from "vitest";

afterEach(() => {
  vi.unstubAllEnvs();
  vi.unstubAllGlobals();
  vi.resetModules();
});

function mockFetch(files: Record<string, unknown>) {
  const calls: string[] = [];
  vi.stubGlobal(
    "fetch",
    vi.fn(async (url: string) => {
      calls.push(url);
      const body = files[url];
      return body === undefined
        ? new Response("not found", { status: 404, statusText: "Not Found" })
        : new Response(JSON.stringify(body), { status: 200 });
    }),
  );
  return calls;
}

async function staticApi() {
  vi.stubEnv("VITE_STATIC", "1");
  vi.resetModules();
  return (await import("./api")).api;
}

describe("static snapshot api", () => {
  it("reads the exported files and filters runs by suite on the client", async () => {
    const calls = mockFetch({
      "/data/runs.json": [
        { id: "a", suite: "retail-core" },
        { id: "b", suite: "netlab-bringup" },
      ],
      "/data/runs/a.json": { id: "a" },
      "/data/trials/a/mtu-blackhole/2.json": { index: 2 },
    });
    const api = await staticApi();
    expect((await api.runs("netlab-bringup")).map((r) => r.id)).toEqual(["b"]);
    expect(await api.runs()).toHaveLength(2);
    expect((await api.run("a")).id).toBe("a");
    expect((await api.trial("a", "mtu-blackhole", 2)).index).toBe(2);
    expect(calls.every((c) => c.startsWith("/data/"))).toBe(true);
  });

  it("serves precomputed diffs and explains a missing pair", async () => {
    mockFetch({ "/data/diffs/a__b.json": { failed: true } });
    const api = await staticApi();
    expect((await api.diff("a", "b")).failed).toBe(true);
    await expect(api.diff("a", "zzz")).rejects.toMatchObject({
      status: 404,
      message: expect.stringContaining("not in the static demo"),
    });
  });
});

describe("live api", () => {
  it("still calls /api when the build is not static", async () => {
    const calls = mockFetch({ "/api/runs?suite=s": [], "/api/diff?base=a&head=b&tolerance=0.1": { failed: false } });
    vi.resetModules();
    const api = (await import("./api")).api;
    await api.runs("s");
    await api.diff("a", "b", 0.1);
    expect(calls).toEqual(["/api/runs?suite=s", "/api/diff?base=a&head=b&tolerance=0.1"]);
  });
});
