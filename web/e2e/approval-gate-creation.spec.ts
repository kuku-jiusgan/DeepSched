import { expect, test } from '@playwright/test'

test('project plan can add an approval with no predecessor', async ({ page }) => {
  await page.addInitScript(() => {
    localStorage.setItem('token', 'approval-test-token')
    localStorage.setItem('user', JSON.stringify({ username: 'analyst', display_name: '项目负责人' }))
    localStorage.setItem('lastActivityAt', String(Date.now()))
  })
  await page.route('**/api/v1/**', route => route.fulfill({ json: [] }))
  await page.route('**/api/v1/role-permissions/me', route => route.fulfill({
    json: {
      role: '分析员',
      roles: ['分析员'],
      permissions: [{
        page_key: '/projects/plan-breakdown',
        can_view: true,
        can_operate: true,
        actions: [{ action_key: 'approval_gate', action_name: '添加方案签批', allowed: true }],
      }],
    },
  }))
  await page.route('**/api/v1/users/directory', route => route.fulfill({
    json: [{ id: 7, display_name: '项目负责人', is_active: true }],
  }))
  await page.route('**/api/v1/projects/1', route => route.fulfill({
    json: {
      id: 1,
      name: '签批测试项目',
      code: 'TEST',
      manager_id: 7,
      status: 'active',
      tasks: [{
        id: 2, name: '方法验证', task_type: 'FFYZ_001', status: 'pending',
        plan_order: 0, predecessor_ids: [], instrument_ids: [],
      }],
    },
  }))
  await page.route('**/api/v1/projects/1/dag', route => route.fulfill({ json: { nodes: [], edges: [] } }))
  await page.route('**/api/v1/projects/1/approval-gates', route => route.fulfill({ json: { id: 3 } }))
  await page.goto('/projects/plan-breakdown?id=1')

  await page.getByRole('button', { name: '添加方案签批' }).click()
  const dialog = page.getByRole('dialog', { name: '添加方案签批' })
  await expect(dialog.getByText('无前置任务')).toBeVisible()
  const unlockField = dialog.locator('.ant-form-item').filter({ hasText: '签批后解锁的任务' })
  const unlockSelect = unlockField.getByRole('combobox')
  await unlockSelect.click()
  await page.locator('.ant-select-dropdown').getByText('方法验证', { exact: true }).click()
  await dialog.getByText('前置方案任务', { exact: true }).click()

  const [submitted] = await Promise.all([
    page.waitForRequest(request =>
      request.method() === 'POST' && request.url().endsWith('/projects/1/approval-gates'),
    ),
    dialog.getByRole('button', { name: '添加限制' }).click(),
  ])
  expect(submitted.postDataJSON()).toEqual({
    name: '方案签批', assignee_id: 7, unlock_task_ids: [2],
  })
  await expect(dialog).toBeHidden()
})
