import { test, expect, stack } from '../fixtures.mjs'

test('actual starter supports keyboard interaction and reload', async ({ page, origin }) => {
  if (stack === 'react') {
    await page.goto(origin)
    await expect(page.getByRole('heading', { name: 'Get started' })).toBeVisible()
    const counter = page.getByRole('button', { name: 'Count is 0' })
    await counter.press('Enter')
    await expect(page.getByRole('button', { name: 'Count is 1' })).toBeVisible()
    await page.getByRole('button', { name: 'Count is 1' }).click()
    await expect(page.getByRole('button', { name: 'Count is 2' })).toBeVisible()
    await page.reload()
    await expect(counter).toBeVisible()
  } else {
    await page.goto(origin + '/counter')
    const status = page.getByRole('status')
    const button = page.getByRole('button', { name: 'Click me' })
    await expect(status).toHaveText('Current count: 0')
    // Wait for the interactive server circuit; retry only while the count is 0.
    await expect(async () => {
      if ((await status.textContent())?.trim() === 'Current count: 0') await button.press('Enter')
      await expect(status).toHaveText('Current count: 1', { timeout: 500 })
    }).toPass({ timeout: 10_000 })
    await page.reload()
    await expect(status).toHaveText('Current count: 0')
  }
})

test('real network loss and reconnection with synthetic data', async ({ page, context, origin }) => {
  test.skip(stack !== 'react', 'PWA networking example applies to the React starter')
  await page.goto(origin)
  const fetchFixture = () => page.evaluate(async () => {
    const response = await fetch('/__forge_test__/ping', { cache: 'no-store' })
    if (!response.ok) throw new Error('fixture request failed')
    return await response.json()
  })
  await expect(fetchFixture()).resolves.toEqual({ value: 'synthetic fixture' })
  try {
    await context.setOffline(true)
    await expect.poll(() => page.evaluate(() => navigator.onLine)).toBe(false)
    await expect(fetchFixture()).rejects.toThrow()
    // In-memory UI remains usable. This does not claim cached reload or sync.
    await page.getByRole('button', { name: 'Count is 0' }).click()
    await expect(page.getByRole('button', { name: 'Count is 1' })).toBeVisible()
  } finally {
    await context.setOffline(false)
  }
  await expect.poll(() => page.evaluate(() => navigator.onLine)).toBe(true)
  await expect(fetchFixture()).resolves.toEqual({ value: 'synthetic fixture' })
})
