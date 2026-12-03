import { ref } from 'vue'
import { getApprovalGates } from '@/services/api'
import { getMyTasks } from '@/services/workspaceApi'
import type { ApprovalGate } from '@/types'
import type { WorkspaceTask } from '@/domains/tasks/workspaceTask'

interface WorkspaceRefreshResult {
  tasksLoaded: boolean
  approvalsLoaded: boolean
}

export function useWorkspaceData() {
  const tasks = ref<WorkspaceTask[]>([])
  const approvalGates = ref<ApprovalGate[]>([])
  const approvedGates = ref<ApprovalGate[]>([])
  const loading = ref(true)
  const isRefreshing = ref(false)
  const taskLoadError = ref('')
  const approvalLoadError = ref('')
  let activeFetch: Promise<WorkspaceRefreshResult> | null = null

  function fetchData(refreshAfterActive = true): Promise<WorkspaceRefreshResult> {
    if (activeFetch) {
      // 操作后的刷新必须在旧请求结束后重新取数；同批等待者共享新请求。
      return refreshAfterActive ? activeFetch.then(() => fetchData(false)) : activeFetch
    }
    isRefreshing.value = true
    const request = loadWorkspaceData().finally(() => {
      activeFetch = null
      loading.value = false
      isRefreshing.value = false
    })
    activeFetch = request
    return request
  }

  async function loadWorkspaceData(): Promise<WorkspaceRefreshResult> {
    const [tasksLoaded, approvalsLoaded] = await Promise.all([loadTasks(), loadApprovals()])
    return { tasksLoaded, approvalsLoaded }
  }

  async function loadTasks(): Promise<boolean> {
    try {
      tasks.value = await getMyTasks()
      taskLoadError.value = ''
      return true
    } catch {
      console.error('工作台任务数据加载失败')
      tasks.value = []
      taskLoadError.value = '任务数据加载失败'
      return false
    }
  }

  async function loadApprovals(): Promise<boolean> {
    try {
      const result = await getApprovalGates({ page_size: 500, workspace_only: true })
      approvalGates.value = result.items.filter(item => item.gate_status !== 'approved')
      approvedGates.value = result.items.filter(item => item.gate_status === 'approved')
      approvalLoadError.value = ''
      return true
    } catch {
      console.error('工作台签批数据加载失败')
      approvalGates.value = []
      approvedGates.value = []
      approvalLoadError.value = '签批数据加载失败'
      return false
    }
  }

  return {
    tasks, approvalGates, approvedGates, loading, isRefreshing,
    taskLoadError, approvalLoadError, fetchData,
  }
}
