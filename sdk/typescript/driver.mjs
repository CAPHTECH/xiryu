import sdk from "./dist/index.js";
import { payment } from "../../examples/conformance/payment/service.mjs";

const service = payment(Number(process.env.PAYMENT_LIMIT ?? 2));
await sdk.serve({
  reset: () => service.reset(),
  async step(action) {
    await new Promise(resolve => setImmediate(resolve));
    return service.step(action);
  },
  snapshot: () => service.snapshot(),
});
