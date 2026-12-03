import { expect, test, type Page } from '@playwright/test'
import type { NightRunActualWindow, TimeSlot } from '../src/types'

const PLAN_START = '2026-10-15T20:00:00'
const PLAN_END = '2026-10-16T04:00:00'
const GANTT_PATH = '/kanban/instrument-gantt'

function nightSlot(status: string, window: NightRunActualWindow): TimeSlot {
  return {
    id: 2,
    task_id: 1,
    instrument_id: 1,
    plan_start: PLAN_START,
    plan_end: PLAN_END,
    is_night_run: true,
    night_run_actual_window: window,
    task_actual_start: '2026-10-15T13:07:01',
    task_actual_end: null,
    task_status: 'running',
    status,
    execution_status: status,
    tier: 'confirmed',
    task_name: '方法验证',
    top_level_task_name: 'GCMS',
    project_code: 'TEST',
    assignee_id: 1,
    assignee_name: '负责人',
    display_spans: [[PLAN_START, PLAN_END]],
  }
}

async function openGantt(page: Page, slot: TimeSlot) {
  await page.clock.setFixedTime(new Date('2026-10-16T10:00:00+08:00'))
  await page.addInitScript(() => {
    localStorage.setItem('token', 'visual-test-token')
    localStorage.setItem('user', JSON.stringify({ username: 'visual', display_name: '视觉测试' }))
    localStorage.setItem('lastActivityAt', String(Date.now()))
  })
  await page.route('**/api/v1/**', route => {
    const path = new URL(route.request().url()).pathname
    if (path.endsWith('/role-permissions/me')) {
      return route.fulfill({ json: {
        role: '技术员',
        roles: ['技术员'],
        permissions: [{
          page_key: GANTT_PATH,
          page_name: '仪器甘特图',
          group_name: '看板',
          can_view: true,
          can_operate: false,
          actions: [],
        }],
      } })
    }
    if (path.endsWith('/schedules/timeslots')) return route.fulfill({ json: [slot] })
    if (path.endsWith('/pending-forecast/snapshot')) return route.fulfill({ json: {
      status: 'ready', input_version: 1, result_version: 1, generated_at: null, error: null, segments: [],
    } })
    if (path.endsWith('/instruments')) {
      return route.fulfill({ json: [{
        id: 1, code: 'I-1', name: '测试仪器', status: 'running',
        effective_work_start: '08:30', effective_work_end: '20:00',
      }] })
    }
    return route.fulfill({ json: [] })
  })
  await page.goto(GANTT_PATH)
  await expect(page.getByRole('heading', { name: '仪器甘特图' })).toBeVisible()
  return page.getByRole('button', { name: '查看 TEST 方法验证详情' }).first()
}

test.use({ viewport: { width: 1440, height: 1000 }, timezoneId: 'Asia/Shanghai' })

for (const scenario of [
  { status: 'scheduled', window: { start: null, end: null }, start: '未开始', end: '未开始' },
  { status: 'running', window: { start: PLAN_START, end: null }, start: '10-15 20:00:00', end: '运行中' },
  { status: 'completed', window: { start: PLAN_START, end: PLAN_END }, start: '10-15 20:00:00', end: '10-16 04:00:00' },
]) {
  test(`night run tooltip uses its automatic interval when ${scenario.status}`, async ({ page }) => {
    const errors: string[] = []
    page.on('pageerror', error => errors.push(error.message))
    const bar = await openGantt(page, nightSlot(scenario.status, scenario.window))
    await expect(bar).toHaveClass(new RegExp(`status-${scenario.status}`))
    await bar.click()
    const tooltip = page.locator('.gantt-tooltip')
    await expect(tooltip.locator('.tooltip-title')).toHaveText('GCMS')
    await expect(tooltip.locator('.tooltip-section')).toHaveText('夜间运行')
    await expect(tooltip.locator('.tooltip-row').filter({ has: page.getByText('实际开始', { exact: true }) }))
      .toHaveText(`实际开始${scenario.start}`)
    await expect(tooltip.locator('.tooltip-row').filter({ has: page.getByText('实际结束', { exact: true }) }))
      .toHaveText(`实际结束${scenario.end}`)
    await expect(tooltip).not.toContainText('任务整体执行')
    await expect(tooltip).not.toContainText('未完成')
    expect(errors).toEqual([])
    await tooltip.screenshot({ path: test.info().outputPath('night-run-tooltip.png') })
  })
}

test('daytime tooltip retains task execution times', async ({ page }) => {
  const slot = nightSlot('running', { start: PLAN_START, end: null })
  slot.is_night_run = false
  slot.night_run_actual_window = null
  slot.plan_start = '2026-10-15T13:30:00'
  slot.plan_end = PLAN_START
  slot.display_spans = [[slot.plan_start, slot.plan_end]]
  const bar = await openGantt(page, slot)
  await bar.hover()
  const tooltip = page.locator('.gantt-tooltip')
  await expect(tooltip.locator('.tooltip-title')).toHaveText('GCMS')
  await expect(tooltip).toContainText('任务整体执行')
  await expect(tooltip.locator('.tooltip-row').filter({ has: page.getByText('实际开始', { exact: true }) }))
    .toHaveText('实际开始10-15 13:07:01')
  await expect(tooltip.locator('.tooltip-row').filter({ has: page.getByText('实际结束', { exact: true }) }))
    .toHaveText('实际结束未完成（运行中）')
})
