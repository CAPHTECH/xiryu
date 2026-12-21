import { createInterface } from 'node:readline'
import { Orders } from './orders.ts'

let shop
const state = () => ({saved: shop.store.saved, receipt: shop.receipt === 7, queued: shop.store.queued})
for await (const line of createInterface({ input: process.stdin })) {
  const {op, action} = JSON.parse(line)
  if (op === 'handshake') console.log(JSON.stringify({protocol:'xiryu-stdio/v1', env:[], parallel:false}))
  else if (op === 'reset') {
    shop = new Orders()
    console.log(JSON.stringify({state: state()}))
  } else if (op === 'step') {
    if (action !== 'submit' && action !== 'cancel') throw Error('unknown action: ' + action)
    const ok = action === 'submit' ? shop.submit(7) : shop.cancel()
    console.log(JSON.stringify({outcome:ok ? 'applied' : 'rejected', state:state()}))
  } else throw Error(op)
}
