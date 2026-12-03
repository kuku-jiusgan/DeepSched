import { beforeEach, describe, expect, it, vi } from 'vitest'
import { getApprovalGates } from '@/services/api'
import { getMyTasks } from '@/services/workspaceApi'
import { normalizeWorkspaceTask } from '@/domains/tasks/workspaceTask'
import { useWorkspaceData } from './useWorkspaceData'

vi.mock('@/services/api', () => ({ getApprovalGates: vi.fn() }))
vi.mock('@/services/workspaceApi', () => ({ getMyTasks: vi.fn() }))

const scheduled = normalizeWorkspaceTask({ task_id: 42, execution_status: 'scheduled' })
const running = { ...scheduled, execution_status: 'running' }
const approvals = {
  items: [], total: 0, page: 1, page_size: 500,
  pending_count: 0, approved_count: 0, upcoming_count: 0, overdue_count: 0,
}

function deferred<T>() {
  let resolve!: (value: T) => void
  const promise = new Promise<T>(complete => { resolve = complete })
  return { promise, resolve }
}

describe('工作台数据刷新', () => {
  beforeEach(() => {
    vi.resetAllMocks()
    vi.mocked(getMyTasks).mockResolvedValue([scheduled])
    vi.mocked(getApprovalGates).mockResolvedValue(approvals)
  })

  it('操作后等待旧请求结束，再读取新任务状态', async () => {
    const oldTasks = deferred<typeof scheduled[]>()
    vi.mocked(getMyTasks).mockReturnValueOnce(oldTasks.promise).mockResolvedValueOnce([running])
    const workspace = useWorkspaceData()
    const oldRefresh = workspace.fetchData(false)
    const afterAction = workspace.fetchData()
    expect(getMyTasks).toHaveBeenCalledTimes(1)

    oldTasks.resolve([scheduled])
    await oldRefresh
    expect(await afterAction).toEqual({ tasksLoaded: true, approvalsLoaded: true })
    expect(getMyTasks).toHaveBeenCalledTimes(2)
    expect(workspace.tasks.value[0].execution_status).toBe('running')
    expect(workspace.isRefreshing.value).toBe(false)
  })

  it('同批操作刷新共享新请求，焦点刷新共享在途请求', async () => {
    const oldTasks = deferred<typeof scheduled[]>()
    const newTasks = deferred<typeof scheduled[]>()
    vi.mocked(getMyTasks).mockReturnValueOnce(oldTasks.promise).mockReturnValueOnce(newTasks.promise)
    const workspace = useWorkspaceData()
    const first = workspace.fetchData(false)
    expect(workspace.fetchData(false)).toBe(first)
    const actionRefreshes = [workspace.fetchData(), workspace.fetchData()]
    oldTasks.resolve([scheduled])
    await first
    expect(getMyTasks).toHaveBeenCalledTimes(2)
    expect(workspace.isRefreshing.value).toBe(true)
    newTasks.resolve([running])
    await Promise.all(actionRefreshes)
    expect(getMyTasks).toHaveBeenCalledTimes(2)
    expect(workspace.tasks.value[0].execution_status).toBe('running')
  })

  it('签批请求失败时仍更新任务，重试后清除错误', async () => {
    const log = vi.spyOn(console, 'error').mockImplementation(() => {})
    vi.mocked(getMyTasks).mockResolvedValue([running])
    vi.mocked(getApprovalGates).mockRejectedValueOnce(new Error('network'))
    const workspace = useWorkspaceData()
    expect(await workspace.fetchData()).toEqual({ tasksLoaded: true, approvalsLoaded: false })
    expect(workspace.tasks.value[0].execution_status).toBe('running')
    expect(workspace.approvalLoadError.value).toBe('签批数据加载失败')
    await workspace.fetchData()
    expect(workspace.approvalLoadError.value).toBe('')
    expect(workspace.loading.value).toBe(false)
    log.mockRestore()
  })

  it('签批请求仍在等待时即可更新任务数据', async () => {
    const pendingApprovals = deferred<typeof approvals>()
    vi.mocked(getMyTasks).mockResolvedValue([running])
    vi.mocked(getApprovalGates).mockReturnValueOnce(pendingApprovals.promise)
    const workspace = useWorkspaceData()
    const request = workspace.fetchData()
    await vi.waitFor(() => expect(workspace.tasks.value[0]?.execution_status).toBe('running'))
    pendingApprovals.resolve(approvals)
    await request
  })

  it('任务刷新失败时清除旧任务，保留签批结果并允许重试', async () => {
    const log = vi.spyOn(console, 'error').mockImplementation(() => {})
    const workspace = useWorkspaceData()
    await workspace.fetchData()
    vi.mocked(getMyTasks).mockRejectedValueOnce(new Error('network')).mockResolvedValueOnce([running])
    expect(await workspace.fetchData()).toEqual({ tasksLoaded: false, approvalsLoaded: true })
    expect(workspace.tasks.value).toEqual([])
    expect(workspace.taskLoadError.value).toBe('任务数据加载失败')
    expect(workspace.isRefreshing.value).toBe(false)
    await workspace.fetchData()
    expect(workspace.taskLoadError.value).toBe('')
    expect(workspace.tasks.value[0].execution_status).toBe('running')
    log.mockRestore()
  })
})
