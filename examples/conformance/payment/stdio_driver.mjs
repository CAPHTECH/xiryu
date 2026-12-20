// Serial xiryu-stdio/v1 adapter. Finish each operation before reading its snapshot.
import { createInterface } from "node:readline";

export async function serve(service) {
  for await (const line of createInterface({ input: process.stdin })) {
    const { op, action } = JSON.parse(line);
    let reply;
    if (op === "handshake") {
      reply = { protocol: "xiryu-stdio/v1", env: [], parallel: false };
    } else if (op === "reset") {
      await service.reset();
      reply = { state: await service.snapshot() };
    } else if (op === "step") {
      const outcome = await service.step(action);
      reply = { outcome, state: await service.snapshot() };
    } else {
      throw new Error(`unsupported request: ${op}`);
    }
    console.log(JSON.stringify(reply));
  }
}
