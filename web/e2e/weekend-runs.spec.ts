import { expect, test, type Page } from '@playwright/test'
import type { WeekendRun, WeekendRunCalendarDay, WeekendRunInput } from '../src/types/weekendRun'

const PAGE_PATH = '/tasks/weekend-runs'

function calendarData(year: number): WeekendRunCalendarDay[] {
  const result: WeekendRunCalendarDay[] = []
  const date = new Date(Date.UTC(year, 0, 1))
  while (date.getUTCFullYear() === year) {
    const text = date.toISOString().slice(0, 10)
    result.push({ date: text, is_selectable: text === '2026-11-09' || (text !== '2026-11-08' && [0, 6].includes(date.getUTCDay())) })
    date.setUTCDate(date.getUTCDate() + 1)
  }
  return result
}

function runData(input?: WeekendRunInput): WeekendRun {
  return {
    id: 1, instrument_id: 1, operator_id: 2,
    instrument_code: 'WK-001', instrument_name: '液相色谱仪', operator_name: '张三',
    started_at: '2026-11-07T09:00:00', ended_at: '2026-11-07T12:00:00',
    duration_hours: 3, actual_run_hours: 3, status: 'completed', created_at: '2026-11-06T10:00:00',
    ...input,
  }
}

async function setupPage(page: Page, canOperate = true) {
  const state = { runs: [runData()], submissions: [] as WeekendRunInput[], failSave: false, failLoad: false, failCalendar: false }
  await page.clock.install({ time: new Date('2026-11-10T12:00:00+08:00') })
  await page.addInitScript(() => {
    localStorage.setItem('token', 'weekend-test-token')
    localStorage.setItem('user', JSON.stringify({ username: 'weekend', display_name: '周末测试' }))
    localStorage.setItem('lastActivityAt', String(Date.now()))
  })
  await page.route('**/api/v1/**', async route => {
    const path = new URL(route.request().url()).pathname
    const method = route.request().method()
    if (path.endsWith('/role-permissions/me')) {
      return route.fulfill({ json: {
        role: '技术员', roles: ['技术员'], permissions: [{
          page_key: PAGE_PATH, page_name: '周末运行', group_name: '任务管理', can_view: true,
          can_operate: canOperate, actions: ['create', 'edit', 'delete'].map(action => ({ action_key: action, action_name: action, allowed: canOperate })),
        }],
      } })
    }
    if (path.endsWith('/weekend-runs/options')) {
      return route.fulfill({ json: {
        instruments: [{ id: 1, code: 'WK-001', name: '液相色谱仪' }], operators: [{ id: 2, display_name: '张三' }],
      } })
    }
    if (path.endsWith('/weekend-runs/calendar')) {
      if (state.failCalendar) return route.fulfill({ status: 500, json: { detail: '工作日历加载失败' } })
      const year = Number(new URL(route.request().url()).searchParams.get('year'))
      return route.fulfill({ json: calendarData(year) })
    }
    if (path.includes('/weekend-runs')) {
      if (method === 'GET') {
        return state.failLoad
          ? route.fulfill({ status: 500, json: { detail: '周末运行加载失败' } })
          : route.fulfill({ json: state.runs })
      }
      if (method === 'DELETE') {
        state.runs = []
        return route.fulfill({ status: 204 })
      }
      const input = route.request().postDataJSON() as WeekendRunInput
      state.submissions.push(input)
      if (state.failSave) return route.fulfill({ status: 409, json: { detail: '该仪器在所选时间已有周末运行记录' } })
      state.runs = [runData(input)]
      return route.fulfill({ status: method === 'POST' ? 201 : 200, json: state.runs[0] })
    }
    return route.fulfill({ json: [] })
  })
  return state
}

async function fillNewRun(page: Page, start = '2026-11-07 09:00', end = '2026-11-07 12:00') {
  await page.getByLabel('仪器', { exact: true }).click()
  await page.getByTitle('WK-001 · 液相色谱仪', { exact: true }).click()
  await page.getByLabel('人员', { exact: true }).click()
  await page.getByTitle('张三', { exact: true }).click()
  for (const [label, value] of [['开始时间', start], ['结束时间', end]]) {
    const input = page.getByLabel(label, { exact: true })
    await input.click()
    await input.fill(value)
    await input.press('Enter')
  }
}

test.use({ viewport: { width: 1440, height: 1000 }, timezoneId: 'Asia/Shanghai' })

test('registers, edits, and deletes weekend instrument runs', async ({ page }) => {
  const errors: string[] = []
  page.on('pageerror', error => errors.push(error.message))
  const state = await setupPage(page)
  state.runs = []
  await page.goto(PAGE_PATH)
  await expect(page.getByRole('heading', { name: '周末运行' })).toBeVisible()
  await expect(page.getByText('暂无周末运行记录')).toBeVisible()
  await page.getByRole('button', { name: '登记运行' }).click()
  await fillNewRun(page)
  await page.screenshot({ path: test.info().outputPath('weekend-run-form-desktop.png'), fullPage: true })
  await page.getByRole('button', { name: /保\s*存/ }).click()
  await expect(page.locator('.run-editor')).toHaveCount(0)
  await expect(page.locator('.runs-table').getByText('WK-001')).toBeVisible()
  expect(state.submissions[0]).toEqual({ instrument_id: 1, operator_id: 2, started_at: '2026-11-07T09:00:00', ended_at: '2026-11-07T12:00:00' })

  await page.getByRole('button', { name: /编\s*辑/ }).click()
  await expect(page.getByLabel('开始时间', { exact: true })).toHaveValue('2026-11-07 09:00')
  await page.getByRole('button', { name: /保\s*存/ }).click()
  await expect(page.locator('.run-editor')).toHaveCount(0)
  expect(state.submissions).toHaveLength(2)
  await page.screenshot({ path: test.info().outputPath('weekend-runs-desktop.png'), fullPage: true })

  await page.getByRole('button', { name: /删\s*除/ }).click()
  await page.locator('.ant-popover').getByRole('button', { name: /删\s*除/ }).click()
  await expect(page.getByText('暂无周末运行记录')).toBeVisible()
  expect(errors).toEqual([])
})

test('shows validation and conflict errors while retaining form values', async ({ page }) => {
  const state = await setupPage(page)
  await page.goto(PAGE_PATH)
  await page.getByRole('button', { name: '登记运行' }).click()
  await page.getByRole('button', { name: /保\s*存/ }).click()
  await expect(page.getByText('请选择仪器', { exact: true })).toBeVisible()
  expect(state.submissions).toHaveLength(0)
  await fillNewRun(page)
  state.failSave = true
  await page.getByRole('button', { name: /保\s*存/ }).click()
  await expect(page.getByRole('alert')).toContainText('该仪器在所选时间已有周末运行记录')
  await expect(page.getByLabel('开始时间', { exact: true })).toHaveValue('2026-11-07 09:00')
  state.failSave = false
  await page.getByRole('button', { name: /保\s*存/ }).click()
  await expect(page.locator('.run-editor')).toHaveCount(0)
})

test('read-only users can view records and retry failed loads', async ({ page }) => {
  const state = await setupPage(page, false)
  await page.goto(PAGE_PATH)
  await expect(page.locator('.runs-table').getByText('张三')).toBeVisible()
  await expect(page.getByRole('button', { name: '登记运行' })).toHaveCount(0)
  await expect(page.getByRole('button', { name: /编\s*辑/ })).toHaveCount(0)
  await expect(page.getByRole('button', { name: /删\s*除/ })).toHaveCount(0)
  state.failLoad = true
  await page.getByRole('button', { name: /刷\s*新/ }).click()
  await expect(page.getByRole('alert')).toContainText('周末运行加载失败')
  state.failLoad = false
  await page.getByRole('button', { name: /重\s*试/ }).click()
  await expect(page.getByRole('alert')).toHaveCount(0)
  await expect(page.locator('.runs-table').getByText('张三')).toBeVisible()
})

test('mobile form and table stay inside the viewport', async ({ page }) => {
  await page.setViewportSize({ width: 390, height: 844 })
  await setupPage(page)
  await page.goto(PAGE_PATH)
  await page.getByRole('button', { name: '登记运行' }).click()
  await expect(page.getByLabel('结束时间', { exact: true })).toBeVisible()
  const dimensions = await page.evaluate(() => ({ viewport: window.innerWidth, document: document.documentElement.scrollWidth }))
  expect(dimensions.document).toBeLessThanOrEqual(dimensions.viewport)
  await page.screenshot({ path: test.info().outputPath('weekend-run-form-mobile.png'), fullPage: true })
})

test('both date pickers disable workdays and compensating days and allow configured holidays', async ({ page }) => {
  const state = await setupPage(page)
  await page.goto(PAGE_PATH)
  await page.getByRole('button', { name: '登记运行' }).click()
  await expect(page.getByRole('button', { name: /保\s*存/ })).toBeEnabled()
  for (const label of ['开始时间', '结束时间']) {
    const input = page.getByLabel(label, { exact: true })
    await input.click()
    const calendar = page.locator('.ant-picker-dropdown:visible')
    await expect(calendar.locator('[title="2026-11-07"]')).not.toHaveClass(/ant-picker-cell-disabled/)
    await expect(calendar.locator('[title="2026-11-08"]')).toHaveClass(/ant-picker-cell-disabled/)
    await expect(calendar.locator('[title="2026-11-09"]')).not.toHaveClass(/ant-picker-cell-disabled/)
    await expect(calendar.locator('[title="2026-11-10"]')).toHaveClass(/ant-picker-cell-disabled/)
    await input.press('Escape')
  }
  await fillNewRun(page, '2026-11-09 09:00', '2026-11-09 12:00')
  await page.getByRole('button', { name: /保\s*存/ }).click()
  await expect(page.locator('.run-editor')).toHaveCount(0)
  expect(state.submissions[0]?.started_at).toBe('2026-11-09T09:00:00')
})

test('calendar failures block saving and recover after retry', async ({ page }) => {
  const state = await setupPage(page)
  state.failCalendar = true
  await page.goto(PAGE_PATH)
  await page.getByRole('button', { name: '登记运行' }).click()
  await expect(page.getByRole('alert')).toContainText('工作日历加载失败')
  await expect(page.getByRole('button', { name: /保\s*存/ })).toBeDisabled()
  state.failCalendar = false
  await page.getByRole('button', { name: /重\s*试/ }).click()
  await expect(page.getByRole('alert')).toHaveCount(0)
  await expect(page.getByRole('button', { name: /保\s*存/ })).toBeEnabled()
})
