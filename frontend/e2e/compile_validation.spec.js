import { expect, test } from '@playwright/test'
import { uploadNotebook } from './helpers.js'

test.describe.configure({ mode: 'serial' })

const FN = 'def total(a: int) -> int:\n    return a\n'

test('a notebook that fails on import is refused with its cell and line, and a healthy one compiles', async ({ page }) => {
  await uploadNotebook(page, 'cv_bad.ipynb', "x = 1\ny = x / 0\n" + FN)
  await page.getByRole('button', { name: /compile now/i }).click()
  await expect(page.getByText(/Compilation failed/).first()).toBeVisible()
  await expect(page.getByText(/At code cell 1, line 2/).first()).toBeVisible()
  await expect(page.getByText(/every endpoint would fail/).first()).toBeVisible()
  await expect(page.getByText('✅ Compilation successful')).toHaveCount(0)

  await uploadNotebook(page, 'cv_good.ipynb', FN)
  await page.getByRole('button', { name: /compile now/i }).click()
  await expect(page.getByText('✅ Compilation successful').first()).toBeVisible()
})
