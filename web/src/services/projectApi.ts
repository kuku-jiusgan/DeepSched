import api from './http'
import type {
  CapabilityReq, DAGData, DetectionTask, Project, ProjectHoursReport,
  ProjectPlanApplyResult, StandardPlanImportResult, Task,
} from '@/types'

// Projects
export const getProjects = (status?: 'active' | 'pending' | 'completed'): Promise<Project[]> =>
  api.get<Project[]>('/projects', { params: status ? { status } : undefined }).then(r => r.data);

export const createProject = (data: Partial<Project>): Promise<Project> =>
  api.post<Project>('/projects', data).then(r => r.data);

export const updateProject = (id: number, data: Partial<Project>): Promise<Project> =>
  api.put<Project>(`/projects/${id}`, data).then(r => r.data);

export const getProject = (id: number): Promise<Project> =>
  api.get<Project>(`/projects/${id}`).then(r => r.data);

export interface ProjectHealthTask { task_id: number; task_name: string; status: string; plan_start: string | null; plan_end: string | null; actual_start: string | null; actual_end: string | null; delay_days: number; delay_reason: string | null; assignee_name: string | null }
export interface ProjectHealthBlocker extends ProjectHealthTask { blocker_type: 'delayed' | 'unscheduled' | 'waiting_external' }
export interface ProjectHealthPoint { date: string; ideal: number; actual: number; forecast: number }
export interface ProjectHealthAnnotation { date: string; title: string; detail: string; task_id: number | null }
export interface ProjectHealthTimelineTask { task_id: number; task_name: string; status: string; plan_start: string | null; plan_end: string | null; actual_start: string | null; actual_end: string | null; assignee_name: string | null; is_external_gate: boolean; expected_approval_at: string | null }
export interface ProjectHealthFactor { key: string; label: string; score: number; max_score: number; status: 'good' | 'warning' | 'risk'; detail: string }
export interface ProjectArrangementItem {
  slot_id: number | null; task_id: number; task_name: string; top_level_task_name: string | null; plan_order: number
  task_status: string; slot_status: string | null; delay_status: string; assignee_id: number | null; assignee_name: string | null
  instrument_id: number | null; instrument_code: string | null; instrument_name: string | null
  plan_start: string | null; plan_end: string | null; actual_start: string | null; actual_end: string | null
  is_external_gate: boolean; expected_approval_at: string | null
}
export interface ProjectHealth {
  project_id: number; project_code: string; project_name: string; client_name: string | null; manager_name: string | null; start_date: string | null; end_date: string | null
  summary: { project_status: string; health_score: number; health_level: 'green' | 'yellow' | 'red'; delivery_status: 'on_time' | 'at_risk' | 'overdue'; due_date: string | null; predicted_end: string | null; days_delta: number; schedule_state: 'not_scheduled' | 'scheduled' | 'dirty' | 'executing' | 'completed'; metric_mode: 'estimated_hours' | 'task_count'; task_counts: Record<string, number>; health_factors?: ProjectHealthFactor[]; risk_reasons?: string[] }
  due_this_week_open: ProjectHealthTask[]; delayed_over_three_days: ProjectHealthTask[]; blockers: ProjectHealthBlocker[]
  timeline: { total_value: number; points: ProjectHealthPoint[]; annotations: ProjectHealthAnnotation[]; tasks: ProjectHealthTimelineTask[] }
  arrangement_items: ProjectArrangementItem[]
}
export const getProjectHealth = (id: number): Promise<ProjectHealth> => api.get<ProjectHealth>(`/projects/${id}/health`).then(r => r.data)

export type ProjectDeliveryStatus = 'on_time' | 'at_risk' | 'overdue'
export interface ProjectProgressOverview {
  project_id: number; project_code: string; project_name: string; client_name: string | null; manager_name: string | null
  project_status: string; delivery_status: ProjectDeliveryStatus; health_level: 'green' | 'yellow' | 'red'
  plan_start: string | null; plan_end: string | null; actual_start: string | null; actual_end: string | null
  actual_started_at: string | null; due_date: string | null; predicted_end: string | null; days_delta: number
  completed_tasks: number; total_tasks: number
}
export interface ProjectProgressList { generated_at: string; items: ProjectProgressOverview[] }
export const getProjectProgress = (): Promise<ProjectProgressList> =>
  api.get<ProjectProgressList>('/stats/project-progress').then(response => response.data)

export interface ProjectHoursReportQuery {
  start_date?: string
  end_date?: string
  keyword?: string
}

export const getProjectHoursReport = (params?: ProjectHoursReportQuery): Promise<ProjectHoursReport> =>
  api.get<ProjectHoursReport>('/reports/project-hours', { params }).then(response => response.data)

export const exportProjectHoursReport = (params?: ProjectHoursReportQuery): Promise<Blob> =>
  api.get('/reports/project-hours/export', { params, responseType: 'blob' }).then(response => response.data as Blob)

export const deleteProject = (id: number): Promise<void> =>
  api.delete(`/projects/${id}`)

export const getProjectDAG = (id: number): Promise<DAGData> =>
  api.get<DAGData>(`/projects/${id}/dag`).then(r => r.data);

export interface DetectionTaskCreatePayload {
  code: string
  name: string
  client_name?: string
  priority: number
  manager_id?: number | null
  start_date: string
  end_date: string
  task_type: string
  est_duration_hours: number
  switchover_hours: number
  requires_instrument: boolean
  requires_human: boolean
  allow_split: boolean
  allow_transfer: boolean
  instrument_ids: number[]
  assignee_id: number
}

export const getDetectionTasks = (): Promise<DetectionTask[]> =>
  api.get<DetectionTask[]>('/detection-tasks').then(response => response.data)

export const createDetectionTask = (data: DetectionTaskCreatePayload): Promise<DetectionTask> =>
  api.post<DetectionTask>('/detection-tasks', data).then(response => response.data)

export const updateDetectionTask = (id: number, data: DetectionTaskCreatePayload): Promise<DetectionTask> =>
  api.put<DetectionTask>(`/detection-tasks/${id}`, data).then(response => response.data)

export const confirmDetectionTaskInsert = (id: number, previewToken: string): Promise<DetectionTask> =>
  api.post<DetectionTask>(`/detection-tasks/${id}/confirm-insert`, { preview_token: previewToken }).then(response => response.data)

export const deleteDetectionTask = (id: number): Promise<void> =>
  api.delete(`/detection-tasks/${id}`).then(() => undefined)

export const addTask = (projId: number, data: {
  name: string; task_type: string; requires_instrument: boolean;
  est_duration_hours: number | null; switchover_hours: number;
  predecessor_ids: number[]; instrument_ids: number[];
}): Promise<Task> =>
  api.post<Task>(`/projects/${projId}/tasks`, data).then(r => r.data);


export const deleteTask = (id: number): Promise<void> =>
  api.delete(`/projects/tasks/${id}`)

export interface TaskUpdatePayload {
  name?: string
  task_type?: string
  requires_instrument?: boolean
  requires_human?: boolean
  est_duration_hours?: number | null
  switchover_hours?: number
  allow_split?: boolean
  allow_transfer?: boolean
  milestone_id?: number | null
  priority_weight?: number
  predecessor_ids?: number[]
  instrument_ids?: number[]
  assignee_id?: number | null
  parent_id?: number | null
}

export const updateTask = (taskId: number, data: TaskUpdatePayload): Promise<Task> =>
  api.put<Task>(`/projects/tasks/${taskId}`, data).then(r => r.data);

export const reorderProjectTasks = (projectId: number, parentId: number | null, taskIds: number[]): Promise<void> =>
  api.post(`/projects/${projectId}/tasks/reorder`, { parent_id: parentId, task_ids: taskIds }).then(() => undefined)

export const importStandardProjectPlan = (projectId: number): Promise<StandardPlanImportResult> =>
  api.post<StandardPlanImportResult>(`/projects/${projectId}/import-standard-plan`).then(r => r.data)

export interface ProjectPlanDraftTaskPayload {
  client_id: number
  name: string
  task_type: string
  requires_instrument: boolean
  requires_human: boolean
  estimated_hours?: number | null
  switchover_hours: number
  assignee_id?: number | null
  parent_id?: number | null
  predecessor_ids: number[]
  instrument_ids: number[]
  is_external_gate: boolean
  plan_order: number
}

export const commitProjectPlanDrafts = (
  projectId: number,
  tasks: ProjectPlanDraftTaskPayload[],
): Promise<{ status: string; message: string; created: number; id_map: { client_id: number; task_id: number }[] }> =>
  api.post(`/projects/${projectId}/plan-drafts/commit`, { tasks }).then(r => r.data)

export const saveAndScheduleProjectPlan = (
  projectId: number,
  tasks: ProjectPlanDraftTaskPayload[],
): Promise<ProjectPlanApplyResult> =>
  api.post<ProjectPlanApplyResult>(`/projects/${projectId}/plan-drafts/save-and-schedule`, { tasks }).then(r => r.data)

export const getDeadlineRecommendation = (projectId: number, jobId: string) =>
  api.get<import('@/types').ScheduleRecommendationJob>(
    `/projects/${projectId}/plan-drafts/deadline-recommendations/${jobId}`,
  ).then(r => r.data)
