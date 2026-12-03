import { expect, test } from '@playwright/test'

test.use({ viewport: { width: 1440, height: 1000 }, timezoneId: 'Asia/Shanghai' })

test('saved forecast appears with gantt and navigation only reads snapshots', async ({ page }) => {
  const errors: string[] = []
  let reads = 0
  let refreshes = 0
  page.on('pageerror', error => errors.push(error.message))
  await page.clock.setFixedTime(new Date('2026-10-22T10:00:00+08:00'))
  await page.addInitScript(() => {
    localStorage.setItem('token', 'forecast-test-token')
    localStorage.setItem('user', JSON.stringify({ username: 'visual', display_name: '视觉测试' }))
    localStorage.setItem('lastActivityAt', String(Date.now()))
  })
  await page.route('**/api/v1/**', route => {
    const path = new URL(route.request().url()).pathname
    if (path.endsWith('/role-permissions/me')) return route.fulfill({ json: {
      role: '技术员', roles: ['技术员'], permissions: [{
        page_key: '/kanban/instrument-gantt', page_name: '仪器甘特图', group_name: '看板',
        can_view: true, can_operate: false, actions: [],
      }],
    } })
    if (path.endsWith('/pending-forecast/refresh')) refreshes++
    if (path.endsWith('/pending-forecast/snapshot')) {
      reads++
      return route.fulfill({ json: {
        status: reads === 1 ? 'ready' : 'running', input_version: reads, result_version: 1,
        generated_at: '2026-10-22T09:59:00', error: null,
        segments: [{ instrument_id: 1, project_id: 1, project_code: 'TEST', project_name: '测试项目',
          task_id: 1, task_name: '方法验证', top_level_task_name: 'GCMS', hours: 4, segment_index: 0,
          plan_start: '2026-10-23T08:30:00', plan_end: '2026-10-23T12:30:00' }],
      } })
    }
    if (path.endsWith('/instruments')) return route.fulfill({ json: [{
      id: 1, code: 'I-1', name: '测试仪器', status: 'idle',
      effective_work_start: '08:30', effective_work_end: '20:00',
    }] })
    return route.fulfill({ json: [] })
  })
  await page.goto('/kanban/instrument-gantt')
  await expect(page.locator('.gantt-bar-pending').first()).toContainText('方法验证 · 待签批')
  await expect(page.locator('.gantt-bar-pending').first()).toHaveAttribute('title',
    'GCMS\nTEST 测试项目\n方法验证 4h\n待方案签批后排入，预计 10-23 08:30 → 10-23 12:30')
  await expect(page.locator('.forecast-status')).toContainText('预测 10-22 09:59')
  await page.getByRole('button', { name: '月', exact: true }).click()
  await expect(page.locator('.forecast-status')).toContainText('预测更新中')
  await expect(page.locator('.gantt-bar-pending').first()).toBeVisible()
  await expect(page.locator('.gantt-bar-pending').first()).toHaveAttribute('title', /^GCMS\n/)
  expect(reads).toBe(2)
  expect(refreshes).toBe(0)
  expect(errors).toEqual([])
  await page.screenshot({ path: test.info().outputPath('forecast-gantt.png') })
})
