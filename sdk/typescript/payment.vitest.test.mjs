import { test, afterAll } from "vitest";
import plan from "./payment.cjs";
afterAll(plan.close);
test.each(plan.ids)("%s", async id => plan.check(id), 40000);
