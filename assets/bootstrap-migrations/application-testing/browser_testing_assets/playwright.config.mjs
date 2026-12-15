import { defineConfig } from '@playwright/test'

export default defineConfig({
  testDir: './specs',
  workers: 1,
  timeout: 30_000,
  reporter: [['list'], ['html', { open: 'never' }]],
  use: { browserName: 'chromium', serviceWorkers: 'block', trace: 'retain-on-failure' },
  projects: [
    { name: 'chromium', testMatch: '**/*.browser.spec.mjs' },
    { name: 'accessibility', testMatch: '**/*.accessibility.spec.mjs' },
  ],
})
