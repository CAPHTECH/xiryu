import {test,afterAll} from "vitest"
import {createRequire} from "node:module"
const sdk = createRequire(import.meta.url)(process.env.ROOT + "/sdk/typescript/dist/index.js")
const plan = sdk.suite(process.env.BRIDGE,process.env.SUITE,[process.execPath,process.cwd()+"/driver.cjs"])
afterAll(plan.close)
test.each(plan.ids)("%s",async id => plan.check(id),30000)
