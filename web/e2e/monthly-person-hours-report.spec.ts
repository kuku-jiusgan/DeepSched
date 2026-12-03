import { expect, test, type Page } from '@playwright/test'
import type { MonthlyDailyHours, MonthlyPersonHoursReport } from '../src/types/monthlyPersonHoursReport'

const REPORT_PATH = '/operations/monthly-person-hours'

function dailyHours(month: string, taskName: string, hours: number): MonthlyDailyHours[] {
  const endMinutes = 8 * 60 + 30 + hours * 30
  const endTime = `${String(Math.floor(endMinutes / 60)).padStart(2, '0')}:${String(endMinutes % 60).padStart(2, '0')}`
  return [1, 2].map(day => ({
    date: `${month}-0${day}`,
    actual_hours: hours / 2,
    entries: [{
      task_id: day,
      task_name: taskName,
      actual_start: `${month}-0${day}T08:30:00`,
      actual_end: `${month}-0${day}T${endTime}:00`,
      actual_hours: hours / 2,
    }],
  }))
}

function reportData(month = '2026-10'): MonthlyPersonHoursReport {
  return {
    month,
    start_date: `${month}-01`,
    end_date: `${month}-${month.endsWith('09') ? '30' : '31'}`,
    generated_at: '2026-10-17T12:00:00',
    person_count: 2,
    actual_hours: 23.5,
    items: [
      {
        operator_id: 2, operator_name: '张三', actual_hours: 19.5,
        projects: [
          { project_key: 'project:1', project_id: 1, project_kind: 'project', project_code: 'P-001', project_name: '方法开发项目', actual_hours: 12, days: dailyHours(month, '方法开发', 12) },
          { project_key: 'detection', project_id: null, project_kind: 'detection', project_code: null, project_name: '检测任务', actual_hours: 7.5, days: dailyHours(month, '水样检测', 7.5) },
        ],
      },
      {
        operator_id: 3, operator_name: '李四', actual_hours: 4,
        projects: [
          { project_key: 'project:2', project_id: 2, project_kind: 'project', project_code: 'P-002', project_name: '方法验证项目', actual_hours: 4, days: dailyHours(month, '方法验证', 4) },
        ],
      },
    ],
  }
}

async function setupPage(page: Page) {
  const queries: string[] = []
  const exports: string[] = []
  await page.clock.setFixedTime(new Date('2026-10-17T12:00:00+08:00'))
  await page.addInitScript(() => {
    localStorage.setItem('token', 'report-test-token')
    localStorage.setItem('user', JSON.stringify({ username: 'report', display_name: '报表测试' }))
    localStorage.setItem('lastActivityAt', String(Date.now()))
  })
  await page.route('**/api/v1/**', route => {
    const url = new URL(route.request().url())
    if (url.pathname.endsWith('/role-permissions/me')) {
      return route.fulfill({ json: {
        role: '技术员', roles: ['技术员'], permissions: [{
          page_key: REPORT_PATH, page_name: '月度人员工时报表', group_name: '报表中心',
          can_view: true, can_operate: false, actions: [],
        }],
      } })
    }
    if (url.pathname.endsWith('/reports/monthly-person-hours/export')) {
      exports.push(url.searchParams.get('month') ?? '')
      return route.fulfill({ contentType: 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet', body: 'excel-test' })
    }
    if (url.pathname.endsWith('/reports/monthly-person-hours')) {
      const month = url.searchParams.get('month') ?? ''
      queries.push(month)
      return route.fulfill({ json: reportData(month) })
    }
    return route.fulfill({ json: [] })
  })
  return { queries, exports }
}

test.use({ viewport: { width: 1440, height: 1000 }, timezoneId: 'Asia/Shanghai' })

test('shows monthly person/project hours and exports the displayed month', async ({ page }) => {
  const errors: string[] = []
  page.on('pageerror', error => errors.push(error.message))
  const requests = await setupPage(page)
  await page.goto(REPORT_PATH)
  await expect(page.getByRole('heading', { name: '月度人员工时报表' })).toBeVisible()
  const table = page.locator('.hours-table')
  await expect(table.getByText('张三', { exact: true })).toBeVisible()
  await expect(table.getByText('检测任务', { exact: true })).toHaveCount(1)
  await expect(table.getByRole('cell', { name: '19.50', exact: true })).toHaveAttribute('rowspan', '2')
  expect(requests.queries).toEqual(['2026-10'])

  const monthInput = page.getByLabel('统计月份')
  await monthInput.click()
  await page.getByTitle('2026-09', { exact: true }).click()
  const downloadPromise = page.waitForEvent('download')
  await page.getByRole('button', { name: '导出 Excel' }).click()
  expect((await downloadPromise).suggestedFilename()).toBe('月度人员工时报表-2026-10.xlsx')
  expect(requests.exports).toEqual(['2026-10'])

  await page.getByRole('button', { name: /查\s*询/ }).click()
  await expect(page.locator('.report-meta')).toContainText('2026-09')
  expect(requests.queries).toEqual(['2026-10', '2026-09'])
  expect(errors).toEqual([])
  await page.screenshot({ path: test.info().outputPath('monthly-hours-desktop.png'), fullPage: true })
})

test('shows business errors, clears old results, and supports retry', async ({ page }) => {
  await setupPage(page)
  await page.goto(REPORT_PATH)
  await expect(page.locator('.hours-table')).toBeVisible()
  await page.route('**/reports/monthly-person-hours?*', route => route.fulfill({
    status: 409, json: { detail: '任务已完成，但仍有未结束的执行记录，请联系系统管理员修复' },
  }))

  await page.getByRole('button', { name: /查\s*询/ }).click()

  await expect(page.getByRole('alert')).toContainText('仍有未结束的执行记录')
  await expect(page.locator('.hours-table')).toHaveCount(0)
  await expect(page.getByRole('button', { name: '导出 Excel' })).toBeDisabled()
  await page.unroute('**/reports/monthly-person-hours?*')
  await page.getByRole('button', { name: /重\s*试/ }).click()
  await expect(page.locator('.hours-table')).toBeVisible()
  await expect(page.getByRole('alert')).toHaveCount(0)
})

test('expands daily hours with a small plus beside the project code and resets after querying', async ({ page }) => {
  const errors: string[] = []
  page.on('pageerror', error => errors.push(error.message))
  await setupPage(page)
  await page.goto(REPORT_PATH)
  const projectToggle = page.getByRole('button', { name: '展开张三的方法开发项目每日明细' })
  const projectCell = page.getByRole('cell', { name: /P-001/ })
  await expect(projectCell.getByRole('button')).toHaveAttribute('aria-expanded', 'false')
  await expect(projectToggle.locator('.anticon-plus')).toBeVisible()
  await expect(page.locator('.daily-hours')).toHaveCount(0)

  await projectToggle.click()

  const details = page.locator('.daily-hours').first()
  await expect(details).toBeVisible()
  await expect(projectCell.getByRole('button')).toHaveAttribute('aria-expanded', 'true')
  await expect(projectCell.locator('.anticon-minus')).toBeVisible()
  await expect(details.getByRole('rowgroup')).toHaveCount(3)
  await expect(details.getByText('2026-10-01', { exact: true })).toBeVisible()
  await expect(details.getByText('2026-10-02', { exact: true })).toBeVisible()
  await expect(details.getByText('2026-10-03', { exact: true })).toHaveCount(0)
  await expect(details.getByRole('cell', { name: '08:30', exact: true })).toHaveCount(2)
  await expect(details.getByRole('cell', { name: '方法开发', exact: true })).toHaveCount(2)
  await expect(page.getByRole('cell', { name: '19.50', exact: true })).toHaveJSProperty('rowSpan', 1)

  await page.getByRole('button', { name: '展开张三的检测任务每日明细' }).click()
  await expect(page.locator('.daily-hours:visible')).toHaveCount(2)
  await expect(page.locator('.daily-hours').nth(1)).toContainText('水样检测')
  await page.screenshot({ path: test.info().outputPath('monthly-hours-expanded-desktop.png'), fullPage: true })
  await page.getByRole('button', { name: '收起张三的方法开发项目每日明细' }).click()
  await expect(details).toBeHidden()
  await page.getByRole('button', { name: '收起张三的检测任务每日明细' }).focus()
  await page.keyboard.press('Enter')
  await expect(page.locator('.daily-hours:visible')).toHaveCount(0)
  await expect(page.getByRole('cell', { name: '19.50', exact: true })).toHaveAttribute('rowspan', '2')

  await page.getByRole('button', { name: '展开李四的方法验证项目每日明细' }).click()
  await page.getByRole('button', { name: /查\s*询/ }).click()
  await expect(page.locator('.daily-hours')).toHaveCount(0)
  await expect(page.getByRole('button', { name: '展开李四的方法验证项目每日明细' })).toHaveAttribute('aria-expanded', 'false')
  expect(errors).toEqual([])
})

test('shows an empty monthly report', async ({ page }) => {
  await setupPage(page)
  await page.route('**/reports/monthly-person-hours?*', route => route.fulfill({
    json: { ...reportData(), items: [], person_count: 0, actual_hours: 0 },
  }))
  await page.goto(REPORT_PATH)

  await expect(page.getByText('本月暂无实际工时', { exact: true })).toBeVisible()
  await expect(page.locator('.report-meta')).toContainText('0.00')
})

test('mobile report keeps controls visible and contains table scrolling', async ({ page }) => {
  await page.setViewportSize({ width: 390, height: 844 })
  await setupPage(page)
  await page.goto(REPORT_PATH)
  await expect(page.getByRole('heading', { name: '月度人员工时报表' })).toBeVisible()
  await expect(page.getByLabel('统计月份')).toBeVisible()
  await expect(page.getByRole('button', { name: '导出 Excel' })).toBeVisible()
  await expect(page.locator('.hours-table').getByText('张三', { exact: true })).toBeVisible()
  await expect(page.getByRole('button', { name: '导出 Excel' })).toBeEnabled()
  await page.getByRole('button', { name: '展开张三的方法开发项目每日明细' }).click()
  await expect(page.locator('.daily-hours')).toBeVisible()
  const dimensions = await page.evaluate(() => ({
    viewport: window.innerWidth,
    document: document.documentElement.scrollWidth,
  }))
  expect(dimensions.document).toBeLessThanOrEqual(dimensions.viewport)
  await page.screenshot({ path: test.info().outputPath('monthly-hours-mobile.png'), fullPage: true })
})
