import { expect, test } from '@playwright/test'
import axe from 'axe-core'

test.use({ storageState: { cookies: [], origins: [] } })

const card = (page) => page.getByRole('dialog')

test('the tour returns on every visit until it is skipped once', async ({ page }) => {
  await page.goto('/')
  await expect(card(page)).toBeVisible()
  await page.reload()
  await expect(card(page)).toBeVisible()
  await page.getByRole('button', { name: 'Skip tour' }).click()
  await expect(card(page)).toHaveCount(0)
  await page.reload()
  await expect(page.getByText('Running')).toBeVisible()
  await expect(card(page)).toHaveCount(0)
  await page.getByRole('button', { name: /Tour/ }).click()
  await expect(card(page)).toBeVisible()
})

for (const [name, viewport] of Object.entries({ desktop: { width: 1366, height: 768 }, phone: { width: 375, height: 667 } })) {
  test(`every step keeps its card and buttons on a ${name} screen, with no accessibility violation`, async ({ page }) => {
    await page.setViewportSize(viewport)
    await page.goto('/')
    await expect(card(page)).toBeVisible()
    await page.evaluate(axe.source)
    for (let step = 1; ; step++) {
      await expect(card(page)).toBeInViewport({ ratio: 1 })
      const violations = await page.evaluate(async () => (await window.axe.run('[role=dialog]')).violations.map((v) => `${v.id}: ${v.nodes[0].html.slice(0, 90)} ${v.nodes[0].failureSummary}`))
      expect(violations, `step ${step}`).toEqual([])
      if (process.env.TOUR_SHOTS) await page.screenshot({ path: `${process.env.TOUR_SHOTS}/${name}-${step}.png` })
      const done = page.getByRole('button', { name: 'Done' })
      if (await done.count()) { await done.click(); break }
      await page.getByRole('button', { name: 'Next' }).click()
    }
    await expect(card(page)).toHaveCount(0)
  })
}
