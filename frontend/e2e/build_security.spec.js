import { expect, test } from '@playwright/test'
import { uploadNotebook } from './helpers.js'

// The compile workflow against the real dashboard: what the Build security panel shows is what the backend wrote
// to .compile_metadata.json, and the networking declaration reaches the compiled app's recorded profile.
test.describe.configure({ mode: 'serial' })

const NAME = 'build_security_e2e.ipynb'
const NAME_NETWORK = 'build_security_network_e2e.ipynb'
const NAME_CHECKS = 'deployment_checks_e2e.ipynb'
const compile = (page) => page.getByRole('button', { name: /Compile Now/ })

test('a default compile shows the secure profile, the lock state and the verified network boundary', async ({ page, request }) => {
  await uploadNotebook(page, NAME)
  await expect(page.getByLabel('This notebook needs network access')).not.toBeChecked()
  await compile(page).click()

  const panel = page.getByTestId('build-security')
  await expect(panel).toBeVisible()
  await expect(panel.getByTestId('build-profile')).toContainText('Isolated child process')
  await expect(panel.getByTestId('build-profile')).toContainText('Network denied')
  await expect(panel.getByTestId('build-identity')).toContainText('deterministic build')
  await expect(panel.getByTestId('build-limits')).toContainText('Memory headroom (MB): 1024')
  await expect(panel.getByTestId('build-lock')).not.toContainText('Not reported')
  // the dashboard's own boundary: shown from the probe the backend ran, whatever it concluded
  const health = await (await request.get('/api/health')).json()
  const expected = { verified: 'Verified blocked', failed: 'Verification failed', unavailable: 'Unavailable on this host', allowed: 'Network allowed (opt-out)' }[health.network.state]
  await expect(panel.getByTestId('build-network')).toContainText(expected)
})

test('declaring that the notebook needs the network is sent, recorded and displayed', async ({ page }) => {
  await uploadNotebook(page, NAME_NETWORK)
  await page.getByLabel('This notebook needs network access').check()
  const request = page.waitForRequest((r) => r.url().endsWith('/api/compile') && r.method() === 'POST')
  await compile(page).click()
  expect(JSON.parse((await request).postData()).allow_network).toBe(true)
  await expect(page.getByTestId('build-profile')).toContainText('Network allowed (declared at compile time)')
})

test('the deployment checks the backend computed are shown after a compile', async ({ page, request }) => {
  await uploadNotebook(page, NAME_CHECKS)
  await compile(page).click()
  const checks = page.getByTestId('deployment-checks')
  await expect(checks).toBeVisible()
  const body = await (await request.get(`/api/deployment-checks?notebook=${encodeURIComponent(NAME_CHECKS)}`)).json()
  await expect(checks.getByTestId('deployment-checks-status')).toHaveText(body.status)
  await expect(checks.getByTestId('deployment-checks-preflight')).toContainText(`${body.preflight.errors} error(s)`)
})
