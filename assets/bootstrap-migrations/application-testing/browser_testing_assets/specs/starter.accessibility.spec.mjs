import { createRequire } from 'node:module'
import { test, expect, stack } from '../fixtures.mjs'

const require = createRequire(import.meta.url)

test('starter accessibility findings (informational)', async ({ page, origin }, testInfo) => {
  await page.goto(origin + (stack === 'blazor' ? '/counter' : '/'))
  await expect(page.getByRole('button', { name: stack === 'blazor' ? 'Click me' : 'Count is 0' })).toBeVisible()
  await page.addScriptTag({ path: require.resolve('axe-core') })
  const results = await page.evaluate(async () => await globalThis.axe.run())
  expect(Array.isArray(results.violations)).toBe(true)
  expect(results.passes.length + results.violations.length).toBeGreaterThan(0)
  await testInfo.attach('axe-results.json', {
    body: Buffer.from(JSON.stringify(results, null, 2)), contentType: 'application/json',
  })
  for (const violation of results.violations) {
    console.log(violation.id + ': ' + violation.help + ' — ' + violation.helpUrl)
    for (const node of violation.nodes) console.log('  ' + JSON.stringify(node.target) + ': ' + node.failureSummary)
  }
  console.log('axe findings: ' + results.violations.length + ' (informational)')
  // Findings are not an automatic gate; a broken/empty scan still fails.
})
