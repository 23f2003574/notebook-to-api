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

test('a release check is still shown, and followed, after the page is reloaded', async ({ page }) => {
  test.setTimeout(240_000)
  const name = 'release_reload_e2e.ipynb'
  await uploadNotebook(page, name)
  await compile(page).click()
  const panel = page.getByTestId('release-check')
  await expect(panel).toBeVisible()
  await panel.getByLabel('Run the compiled app (live checks)').uncheck()
  const started = page.waitForResponse((r) => r.url().endsWith('/api/release-checks') && r.request().method() === 'POST')
  await panel.getByTestId('release-check-start').click()
  const task = await (await started).json()
  await page.reload()
  await expect(page.getByTestId('release-check')).toHaveCount(0)  // nothing open yet after the reload
  // Opened again from the library: the panel picks up the same check (running or already finished) by itself.
  await page.locator('li', { has: page.locator('code', { hasText: name }) }).first()
    .getByRole('button', { name: 'Open', exact: true }).click()
  const resumed = page.getByTestId('release-check')
  await expect(resumed).toBeVisible()
  await expect(resumed.getByTestId('release-check-status')).toHaveText(/running|passed|failed|warnings/)
  await expect(resumed.getByTestId('release-check-status')).toHaveText(/passed|failed|warnings/, { timeout: 200_000 })
  await expect(resumed.getByTestId('release-check-announce')).toContainText('Release check')
  const listed = await (await page.request.get(`/api/release-checks?notebook=${name}&limit=1`)).json()
  expect(listed.checks[0].task_id).toBe(task.task_id)
})

test('several notebooks are released together as a project from the panel', async ({ page }) => {
  test.setTimeout(300_000)
  const second = 'release_project_two_e2e.ipynb'
  await uploadNotebook(page, second, 'def mul(a: int, b: int) -> int:\n    return a * b\n')
  await uploadNotebook(page, 'release_project_one_e2e.ipynb')
  await compile(page).click()
  const panel = page.getByTestId('release-check')
  await expect(panel).toBeVisible()
  await panel.getByLabel('Run the compiled app (live checks)').uncheck()
  await panel.getByLabel('Release with other notebooks (project)').check()
  await panel.getByTestId('release-check-project').getByLabel(second, { exact: true }).check()
  const started = page.waitForResponse((r) => r.url().endsWith('/api/release-checks') && r.request().method() === 'POST')
  await panel.getByTestId('release-check-start').click()
  const response = await started
  expect(response.request().postDataJSON().notebooks).toEqual(['release_project_one_e2e.ipynb', second])
  expect((await response.json()).kind).toBe('project')
  await expect(panel.getByTestId('release-check-status')).toHaveText(/passed|failed/, { timeout: 280_000 })
  await expect(panel.getByTestId('release-check-stage').filter({ hasText: /\S+: \S+/ }).first()).toBeVisible()
})
