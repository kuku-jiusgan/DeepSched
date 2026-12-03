/** 暂停切换的结题日期、窗口内约束冲突及未判定诊断。 */

export interface PauseSwitchParty {
  task_name: string
  project_label: string
  assignee_name: string
}

export interface PauseSwitchOverrun {
  project_id: number
  project_label: string
  deadline: string
  projected_completion: string
  delay_days: number
  blocking_task_name: string
  blocking_task_assignee: string
  suggested_deadline: string
}

export interface PauseSwitchFailure {
  title: string
  kind: 'project_deadline_overrun' | 'scheduling_conflict' | 'undetermined'
  summary: string
  reason: string
  planning_end_at?: string
  switch_time: string
  source: PauseSwitchParty
  target: PauseSwitchParty
  overruns: PauseSwitchOverrun[]
  /** 求解器的原话，只在没能归结到结题日期时有值，供排查用。 */
  solver_message?: string | null
}

export interface PauseSwitchFailureResult {
  message?: string
  pause_switch_failure?: PauseSwitchFailure | null
}
