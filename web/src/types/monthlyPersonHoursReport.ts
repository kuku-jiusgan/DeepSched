export interface MonthlyHoursEntry {
  task_id: number
  task_name: string
  actual_start: string
  actual_end: string | null
  actual_hours: number
}

export interface MonthlyDailyHours {
  date: string
  actual_hours: number
  entries: MonthlyHoursEntry[]
}

export interface MonthlyProjectHours {
  project_key: string
  project_id: number | null
  project_kind: 'project' | 'detection'
  project_code: string | null
  project_name: string
  actual_hours: number
  days: MonthlyDailyHours[]
}

export interface MonthlyPersonHours {
  operator_id: number | null
  operator_name: string
  actual_hours: number
  projects: MonthlyProjectHours[]
}

export interface MonthlyPersonHoursReport {
  month: string
  start_date: string
  end_date: string
  generated_at: string
  person_count: number
  actual_hours: number
  items: MonthlyPersonHours[]
}
