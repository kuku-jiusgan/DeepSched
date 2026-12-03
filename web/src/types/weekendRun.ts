export interface WeekendRunInput {
  instrument_id: number
  operator_id: number
  started_at: string
  ended_at: string
}

export interface WeekendRun extends WeekendRunInput {
  id: number
  instrument_code: string
  instrument_name: string
  operator_name: string
  duration_hours: number
  actual_run_hours: number
  status: 'scheduled' | 'running' | 'completed'
  created_at: string
}

export interface WeekendRunOptions {
  instruments: { id: number; code: string; name: string }[]
  operators: { id: number; display_name: string }[]
}

export interface WeekendRunCalendarDay {
  date: string
  is_selectable: boolean
}
