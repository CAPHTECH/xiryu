import { test, expect } from 'vitest'
import { payment } from '../../examples/conformance/payment/service.mjs'
test('unit', () => {
  const p = payment()
  p.reset()
  expect(p.step('submit_payment')).toBe('applied')
  expect(p.step('retry_gateway_timeout')).toBe('rejected')
  expect(p.step('dispatch_async_checks')).toBe('applied')
  expect(p.step('retry_gateway_timeout')).toBe('applied')
  expect(p.snapshot().auth_retries).toBe(1)
  if (process.env.STRONG) {
    expect(p.step('retry_gateway_timeout')).toBe('applied')
    expect(p.step('retry_gateway_timeout')).toBe('rejected')
    expect(p.snapshot().auth_retries).toBe(2)
  }
  if (process.env.RESET_TEST) { p.reset(); expect(p.snapshot().auth_retries).toBe(0) }
})
