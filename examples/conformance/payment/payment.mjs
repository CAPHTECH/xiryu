import { serve } from "./stdio_driver.mjs";
import { payment } from "./service.mjs";

await serve(payment(Number(process.argv[2] ?? 2)));
