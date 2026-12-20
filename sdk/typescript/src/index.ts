import { createInterface } from "node:readline";
import { spawn, spawnSync } from "node:child_process";

type Awaitable<T> = T | Promise<T>;
export interface Service {
  reset(): Awaitable<void>;
  step(action: string): Awaitable<"applied" | "rejected" | "error">;
  snapshot(): Awaitable<unknown>;
}
export async function serve(service: Service) {
  for await (const line of createInterface({ input: process.stdin })) {
    const { op, action } = JSON.parse(line);
    if (op === "handshake") {
      console.log(JSON.stringify({ protocol: "xiryu-stdio/v1", parallel: false, env: [] }));
    } else if (op === "reset") {
      await service.reset();
      console.log(JSON.stringify({ state: await service.snapshot() }));
    } else if (op === "step") {
      const outcome = await service.step(action);
      console.log(JSON.stringify({ outcome, state: await service.snapshot() }));
    } else {
      throw new Error("Unsupported operation");
    }
  }
}

type Report = { status: string; cases: Record<string, {status: string; message: string}> };
export function suite(bridge: string, config: string, driver: string[]) {
  const python = process.env.XIRYU_PYTHON ?? "python3";
  const listing = spawnSync(python, [bridge, "list", config], {encoding:"utf8"});
  if (listing.status !== 0) throw listing.error ?? Error(listing.stderr);
  const ids: string[] = JSON.parse(listing.stdout);
  let pending: Promise<Report> | undefined;
  let cancel = () => {};
  function execute(): Promise<Report> {
    return new Promise((resolve, reject) => {
      const child = spawn(python, [bridge, "run", config, ...driver], {stdio:["ignore", "pipe", "pipe"]});
      let out = "", err = "";
      cancel = () => { child.kill("SIGTERM"); };
      child.stdout.setEncoding("utf8").on("data", value => out += value);
      child.stderr.setEncoding("utf8").on("data", value => err += value);
      child.on("error", reject);
      child.on("close", code => {
        if (code !== 0) return reject(Error(err || "xiryu bridge failed"));
        try { resolve(JSON.parse(out)); } catch (e) { reject(e); }
      });
    });
  }
  return {
    ids,
    async check(id: string) {
      const report = await (pending ??= execute());
      const row = report.cases[id];
      if (row.status !== "PASS") throw Error(row.message);
    },
    async close() {
      cancel();
      await pending?.catch(() => {});
    },
  };
}
