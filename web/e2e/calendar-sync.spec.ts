import { expect, test, type Page } from '@playwright/test'

const syncLabel = '同步今明年节假日'

async function setupPage(page: Page, canSync = true) {
  let finishSync = () => {}
  const pendingSync = new Promise<void>(resolve => { finishSync = resolve })
  const state = { syncRequests: 0, calendarLoads: 0, failSync: false, failCurrentYear: false, failNextYear: false, holdSync: false, finishSync }
  await page.clock.install({ time: new Date('2026-12-31T12:00:00+08:00') })
  await page.addInitScript(() => {
    localStorage.setItem('token', 'calendar-test-token')
    localStorage.setItem('user', JSON.stringify({ username: 'calendar', display_name: '日历测试' }))
    localStorage.setItem('lastActivityAt', String(Date.now()))
  })
  await page.route('**/api/v1/**', async route => {
    const url = new URL(route.request().url())
    if (url.pathname.endsWith('/role-permissions/me')) {
      return route.fulfill({ json: {
        role: '技术组长', roles: ['技术组长'], permissions: [{
          page_key: '/system/calendar', page_name: '工作日历管理', group_name: '系统管理',
          can_view: true, can_operate: canSync,
          actions: [{ action_key: 'sync', action_name: syncLabel, allowed: canSync }],
        }],
      } })
    }
    if (url.pathname.endsWith('/calendar/sync-holidays')) {
      state.syncRequests += 1
      expect(route.request().method()).toBe('POST')
      expect(url.search).toBe('')
      if (state.holdSync) await pendingSync
      const results = [2026, 2027].map(year => {
        const isFailed = state.failSync || (year === 2026 ? state.failCurrentYear : state.failNextYear)
        return { year, status: isFailed ? 'failed' : 'success', detail: isFailed ? `同步失败：未找到${year}年节假日数据` : '同步完成' }
      })
      return route.fulfill({ status: state.failSync ? 400 : 200, json: {
        detail: results.map(item => `${item.year}年${item.detail}`).join('；'),
        years: [2026, 2027], results,
      } })
    }
    if (url.pathname.endsWith('/calendar')) {
      state.calendarLoads += 1
      const year = Number(url.searchParams.get('year'))
      const month = Number(url.searchParams.get('month'))
      return route.fulfill({ json: [{
        id: 1, date: `${year}-${String(month).padStart(2, '0')}-01`,
        is_working_day: state.syncRequests === 0, holiday_name: state.syncRequests ? '元旦' : null,
        day_type: state.syncRequests ? 'holiday' : 'workday', source: state.syncRequests ? 'sync' : 'default',
      }] })
    }
    return route.fulfill({ json: [] })
  })
  await page.goto('/system/calendar')
  await expect(page.getByRole('heading', { name: '工作日历管理' })).toBeVisible()
  await expect(page.locator('.calendar-grid')).toBeVisible()
  return state
}

test('syncs this year and next year while viewing another year, then refreshes the calendar', async ({ page }) => {
  const state = await setupPage(page)
  const errors: string[] = []
  page.on('pageerror', error => errors.push(error.message))
  await page.getByRole('button', { name: '下一个月' }).click()
  await expect(page.getByText('2027年1月', { exact: true })).toBeVisible()
  const button = page.getByRole('button', { name: syncLabel })
  await expect(button).toBeEnabled()
  state.holdSync = true
  await button.click()
  await expect(button).toHaveClass(/ant-btn-loading/)
  await expect(page.getByRole('button', { name: '下一个月' })).toBeDisabled()
  const loads = state.calendarLoads
  state.finishSync()
  await expect(page.getByText('2026年同步完成；2027年同步完成')).toBeVisible()
  await expect(page.locator('.calendar-grid').getByText('元旦')).toBeVisible()
  await expect(button).not.toHaveClass(/ant-btn-loading/)
  expect(state.calendarLoads).toBe(loads + 1)
  expect(state.syncRequests).toBe(1)
  expect(errors).toEqual([])
  await page.screenshot({ path: test.info().outputPath('calendar-sync.png'), fullPage: true })
})

test('shows the failed year and allows retrying', async ({ page }) => {
  const state = await setupPage(page)
  state.failSync = true
  const button = page.getByRole('button', { name: syncLabel })
  await button.click()
  await expect(page.getByText('2026年同步失败：未找到2026年节假日数据；2027年同步失败：未找到2027年节假日数据')).toBeVisible()
  await expect(button).not.toHaveClass(/ant-btn-loading/)
  expect(state.calendarLoads).toBe(1)
  state.failSync = false
  await button.click()
  await expect(page.getByText('2026年同步完成；2027年同步完成')).toBeVisible()
  expect(state.syncRequests).toBe(2)
})

for (const failedYear of [2026, 2027]) {
  test(`refreshes saved data when ${failedYear} fails`, async ({ page }) => {
    const state = await setupPage(page)
    state.failCurrentYear = failedYear === 2026
    state.failNextYear = failedYear === 2027
    await page.getByRole('button', { name: syncLabel }).click()
    const detail = failedYear === 2026
      ? '2026年同步失败：未找到2026年节假日数据；2027年同步完成'
      : '2026年同步完成；2027年同步失败：未找到2027年节假日数据'
    await expect(page.locator('.ant-message-warning').getByText(detail)).toBeVisible()
    await expect.poll(() => state.calendarLoads).toBe(2)
    await expect(page.getByRole('button', { name: syncLabel })).not.toHaveClass(/ant-btn-loading/)
  })
}

test('hides manual sync without operation permission', async ({ page }) => {
  const state = await setupPage(page, false)
  await expect(page.getByRole('button', { name: syncLabel })).toBeHidden()
  expect(state.syncRequests).toBe(0)
})
