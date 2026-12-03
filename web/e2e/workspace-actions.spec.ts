import { expect, test, type Page } from '@playwright/test'

async function openWorkspace(page: Page, status: 'running' | 'scheduled' = 'running', isFuture = false) {
  const state = await mockWorkspaceApi(page, status, isFuture)
  await page.addInitScript(() => {
    localStorage.setItem('token', 'visual-test-token')
    localStorage.setItem('user', JSON.stringify({ username: 'visual', display_name: '视觉测试' }))
    localStorage.setItem('lastActivityAt', String(Date.now()))
  })
  await page.goto('/tasks/workspace')
  await expect(page.getByRole('heading', { name: '个人工作台' })).toBeVisible()
  return state
}

async function mockWorkspaceApi(page: Page, status: 'running' | 'scheduled', isFuture: boolean) {
  const now = new Date()
  const planStart = new Date(now.getTime() + (isFuture ? 48 : -1) * 60 * 60 * 1000).toISOString()
  const planEnd = new Date(new Date(planStart).getTime() + 4 * 60 * 60 * 1000).toISOString()
  await page.route('**/api/v1/**', route => route.fulfill({ json: {} }))
  await page.route('**/api/v1/role-permissions/me', route => route.fulfill({
    json: {
      role: '技术员',
      roles: ['技术员'],
      permissions: [{
        page_key: '/tasks/workspace',
        page_name: '个人工作台',
        group_name: '任务',
        can_view: true,
        can_operate: true,
        actions: ['start', 'complete', 'pause', 'night_run', 'delay', 'approve'].map(actionKey => ({
          action_key: actionKey,
          action_name: actionKey,
          allowed: true,
        })),
      }],
    },
  }))
  const task = {
      task_id: 42,
      task_name: '方法开发',
      task_type: 'FFKF_001',
      assignee_id: 3,
      assignee_name: '陈婷婷',
      project_id: 19,
      project_name: '奥拉帕利中9个基因毒杂质方法研究',
      project_code: 'XM2026208',
      execution_status: status,
      can_report_delay: true,
      est_duration_hours: 32,
      actual_duration_hours: 4.5,
      task_window: { start: planStart, end: planEnd },
      actual_window: { start: status === 'running' ? planStart : null, end: null },
      actionable_slot: {
        id: 25,
        instrument_id: 7,
        instrument_name: '三重四极气质联用仪',
        instrument_code: 'ZBYY-002-0007',
        plan_start: planStart,
        plan_end: planEnd,
        actual_start: status === 'running' ? planStart : null,
        actual_end: null,
        tier: 'confirmed',
        status,
      },
      night_run: {
        slot_id: 26,
        start_at: `${planStart.slice(0, 10)}T20:00:00`,
        is_eligible: true,
        reason: '',
      },
      segments: [],
      delay: { status: 'not_delayed', hours: null, reason: null, reported_at: null },
  }
  const state = { task, startRequests: 0 }
  await page.route('**/api/v1/schedules/my-tasks', route => route.fulfill({ json: [state.task] }))
  await page.route('**/api/v1/schedules/timeslots/25/start', route => {
    state.startRequests++
    state.task.execution_status = 'running'
    state.task.actionable_slot.status = 'running'
    state.task.actual_window.start = new Date().toISOString()
    state.task.actionable_slot.actual_start = state.task.actual_window.start
    return route.fulfill({ json: { status: 'ok' } })
  })
  await page.route('**/api/v1/approval-gates**', route => route.fulfill({
    json: { items: [], total: 0, page: 1, page_size: 500 },
  }))
  await page.route('**/api/v1/task-types', route => route.fulfill({ json: [] }))
  await page.route('**/api/v1/schedules/rules**', route => route.fulfill({ json: [] }))
  return state
}

async function assertActionButtonDimensions(page: Page) {
  const runningCard = page.locator('.today-card').filter({
    has: page.getByRole('button', { name: '暂停' }),
  }).first()
  await expect(runningCard).toBeVisible()
  const buttons = runningCard.locator('.today-card-actions .workspace-action-button')
  await expect(buttons).toHaveCount(4)
  const dimensions = await buttons.evaluateAll(elements => elements.map(element => {
    const rect = element.getBoundingClientRect()
    return { left: rect.left, right: rect.right, width: rect.width, height: rect.height }
  }))
  for (const dimension of dimensions) {
    expect(dimension.width).toBeGreaterThanOrEqual(88)
    expect(dimension.height).toBe((page.viewportSize()?.width || 0) <= 768 ? 44 : 30)
    expect(dimension.left).toBeGreaterThanOrEqual(0)
    expect(dimension.right).toBeLessThanOrEqual(page.viewportSize()?.width || 0)
  }
}

test('workspace action buttons share dimensions on desktop', async ({ page }) => {
  await page.setViewportSize({ width: 1440, height: 1000 })
  await openWorkspace(page)
  await assertActionButtonDimensions(page)
  await page.screenshot({ path: 'test-results/workspace-actions-desktop.png', fullPage: true })
})

test('workspace action buttons wrap without overlap on mobile', async ({ page }) => {
  await page.setViewportSize({ width: 390, height: 844 })
  await openWorkspace(page)
  await assertActionButtonDimensions(page)
  await page.screenshot({ path: 'test-results/workspace-actions-mobile.png', fullPage: true })
})

test('night run submits the backend-selected daily slot instead of the original execution slot', async ({ page }) => {
  await openWorkspace(page)
  const button = page.getByRole('button', { name: '夜间运行', exact: true })
  await expect(button).toBeEnabled()
  await button.click()
  const submitted = page.waitForRequest(request => request.url().endsWith('/timeslots/26/night-run'))
  await page.getByRole('dialog').getByRole('button', { name: /提\s*交/ }).click()
  const request = await submitted
  expect(request.postDataJSON().earliest_start).toBe('20:00')
  await expect(page.getByText('方法开发 已记录为夜间运行', { exact: true })).toBeVisible()
})

function deferred() {
  let resolve!: () => void
  const promise = new Promise<void>(complete => { resolve = complete })
  return { promise, resolve }
}

for (const isMobile of [false, true]) {
  for (const isFuture of [false, true]) {
    test(`start waits for fresh data on ${isMobile ? 'mobile' : 'desktop'} ${isFuture ? 'pending list' : 'today cards'}`, async ({ page }) => {
      await page.setViewportSize(isMobile ? { width: 390, height: 844 } : { width: 1440, height: 1000 })
      const state = await openWorkspace(page, 'scheduled', isFuture)
      if (isFuture) await page.getByRole('tab', { name: '待开始', exact: true }).click()
      const start = page.getByRole('button', { name: /开始/ })
      await expect(start).toBeEnabled()
      const refresh = deferred()
      await page.route('**/api/v1/schedules/my-tasks', async route => {
        await refresh.promise
        await route.fulfill({ json: [state.task] })
      })
      await start.click()
      await expect(start).toBeDisabled()
      await expect(start).toHaveClass(/ant-btn-loading/)
      await start.dispatchEvent('click')
      expect(state.startRequests).toBe(1)
      refresh.resolve()
      await expect(start).toHaveCount(0)
      if (isFuture) await page.getByRole('tab', { name: '进行中', exact: true }).click()
      await expect(page.getByRole('button', { name: '确认完成', exact: true })).toBeEnabled()
      expect(state.startRequests).toBe(1)
    })
  }
}

test('start reads again after a concurrent refresh returns the old status', async ({ page }) => {
  const state = await openWorkspace(page, 'scheduled')
  const start = page.getByRole('button', { name: /开始任务/ })
  await expect(start).toBeEnabled()
  const oldRefresh = deferred()
  const oldRequestStarted = deferred()
  let reads = 0
  await page.route('**/api/v1/schedules/my-tasks', async route => {
    const snapshot = structuredClone(state.task)
    if (++reads === 1) {
      oldRequestStarted.resolve()
      await oldRefresh.promise
    }
    await route.fulfill({ json: [snapshot] })
  })
  await page.evaluate(() => window.dispatchEvent(new Event('focus')))
  await oldRequestStarted.promise
  await start.click()
  await expect(page.getByText('任务已开始', { exact: true })).toBeVisible()
  oldRefresh.resolve()
  await expect(page.getByRole('button', { name: '确认完成', exact: true })).toBeEnabled()
  expect(reads).toBe(2)
  expect(state.startRequests).toBe(1)
})

test('approval failure does not prevent the started task from updating', async ({ page }) => {
  await openWorkspace(page, 'scheduled')
  const start = page.getByRole('button', { name: /开始任务/ })
  await expect(start).toBeEnabled()
  await page.route('**/api/v1/approval-gates**', route => route.fulfill({ status: 503, json: { detail: '服务暂不可用' } }))
  await start.click()
  await expect(page.getByRole('button', { name: '确认完成', exact: true })).toBeEnabled()
  await expect(page.getByRole('alert')).toContainText('签批数据加载失败')
  await expect(start).toHaveCount(0)
})

test('approval uses the backend list of unfinished predecessors', async ({ page }) => {
  await openWorkspace(page)
  const sharedGate = {
    project_id: 19,
    project_code: 'TEST',
    project_name: '签批测试项目',
    gate_status: 'waiting_approval',
    risk_status: 'normal',
    unlock_tasks: [],
    can_operate: true,
  }
  const noPredecessor = {
    ...sharedGate, id: 1, name: '无前置方案', predecessor_tasks: [], incomplete_predecessor_names: [],
  }
  const incomplete = {
    ...sharedGate, id: 2, name: '等待前置方案',
    predecessor_tasks: [{ id: 10, name: '方案撰写', status: 'running' }],
    incomplete_predecessor_names: ['方案撰写'],
  }
  const completed = {
    ...sharedGate, id: 3, name: '前置已完成方案',
    predecessor_tasks: [{ id: 11, name: '方案撰写', status: 'completed' }],
    incomplete_predecessor_names: [],
  }
  let isApproved = false
  await page.route('**/api/v1/approval-gates?*', route => route.fulfill({
    json: { items: isApproved ? [incomplete, completed] : [noPredecessor, incomplete, completed] },
  }))
  await page.route('**/api/v1/approval-gates/1/approve', route => {
    expect(route.request().method()).toBe('POST')
    isApproved = true
    return route.fulfill({ json: { schedule_status: 'applied', schedule_message: '排程完成' } })
  })
  await page.reload()

  const approvalCard = (name: string) => page.locator('.approval-group article')
    .filter({ has: page.getByText(name, { exact: false }) })
  const approve = (name: string) => approvalCard(name).getByRole('button', { name: '确认签批' })
  await expect(approve('无前置方案')).toBeEnabled()
  await expect(approve('等待前置方案')).toBeDisabled()
  await expect(approvalCard('等待前置方案')).toContainText('前置任务【方案撰写】尚未完成')
  await expect(approve('前置已完成方案')).toBeEnabled()

  await approve('无前置方案').click()
  await page.getByRole('dialog').getByRole('button', { name: '确认完成并排程' }).click()
  await expect(approvalCard('无前置方案')).toHaveCount(0)
  expect(isApproved).toBe(true)
})

test('failed task refresh hides old actions and reload recovers the actual status', async ({ page }) => {
  const state = await openWorkspace(page, 'scheduled')
  const start = page.getByRole('button', { name: /开始任务/ })
  await expect(start).toBeEnabled()
  let hasFailure = true
  await page.route('**/api/v1/schedules/my-tasks', route => route.fulfill(hasFailure
    ? { status: 503, json: { detail: '服务暂不可用' } }
    : { json: [state.task] }))
  await start.click()
  await expect(page.getByRole('alert')).toContainText('任务已开始，页面数据刷新失败')
  await expect(start).toHaveCount(0)
  hasFailure = false
  await page.getByRole('button', { name: '重新加载', exact: true }).click()
  await expect(page.getByRole('alert')).toHaveCount(0)
  await expect(page.getByRole('button', { name: '确认完成', exact: true })).toBeEnabled()
  expect(state.startRequests).toBe(1)
})

test('rejected start keeps the task startable and displays the server error', async ({ page }) => {
  const state = await openWorkspace(page, 'scheduled')
  await page.route('**/api/v1/schedules/timeslots/25/start', route => route.fulfill({
    status: 409, json: { detail: '仪器当前被其他任务占用' },
  }))
  const start = page.getByRole('button', { name: /开始任务/ })
  await start.click()
  await expect(page.getByText('仪器当前被其他任务占用', { exact: true })).toBeVisible()
  await expect(start).toBeEnabled()
  await expect(start).not.toHaveClass(/ant-btn-loading/)
  expect(state.task.execution_status).toBe('scheduled')
})
