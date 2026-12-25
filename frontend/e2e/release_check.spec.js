import { expect, test } from '@playwright/test'
import { uploadNotebook } from './helpers.js'

// Release acceptance from the dashboard against the real backend: started from the panel, its stages appear as the
// backend reports them, and a running check can be cancelled.
test.describe.configure({ mode: 'serial' })

const compile = (page) => page.getByRole('button', { name: /Compile Now/ })

test('a release check runs from the panel and shows the stages the backend reports', async ({ page, request }) => {
  test.setTimeout(240_000)
  await uploadNotebook(page, 'release_check_e2e.ipynb')
  await compile(page).click()
  const panel = page.getByTestId('release-check')
  await expect(panel).toBeVisible()
  await panel.getByLabel('Run the compiled app (live checks)').uncheck()
  const started = page.waitForResponse((r) => r.url().endsWith('/api/release-checks') && r.request().method() === 'POST')
  await panel.getByTestId('release-check-start').click()
  const task = await (await started).json()
  await expect(panel.getByTestId('release-check-status')).toHaveText(/passed|failed|warnings/, { timeout: 200_000 })
  const final = await (await request.get(`/api/release-checks/${task.task_id}`)).json()
  await expect(panel.getByTestId('release-check-status')).toHaveText(final.status)
  const stages = panel.getByTestId('release-check-stage')
  await expect(stages).toHaveCount(final.stages.length)
  await expect(stages.first()).toContainText(final.stages[0].stage)
})

test('a running release check can be cancelled from the panel', async ({ page }) => {
  test.setTimeout(120_000)
  await uploadNotebook(page, 'release_cancel_e2e.ipynb', 'import time\ndef add(a: int, b: int) -> int:\n    return a + b\n')
  await compile(page).click()
  const panel = page.getByTestId('release-check')
  await expect(panel).toBeVisible()
  await panel.getByTestId('release-check-start').click()
  await panel.getByTestId('release-check-cancel').click()
  await expect(panel.getByTestId('release-check-status')).toHaveText(/cancelled|cancelling/, { timeout: 60_000 })
  await expect(panel.getByTestId('release-check-status')).toHaveText('cancelled', { timeout: 60_000 })
  await expect(panel.getByTestId('release-check-start')).toHaveText('Run again')
})
