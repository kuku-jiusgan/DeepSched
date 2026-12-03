import api from './http'

export { getCalendar, type CalendarDay } from './api'

export interface CalendarYearSyncResult {
  year: number
  status: 'success' | 'failed'
  detail: string
}

export interface CalendarSyncResult {
  detail: string
  years: number[]
  results: CalendarYearSyncResult[]
}

export const syncCalendarHolidays = (): Promise<CalendarSyncResult> =>
  api.post<CalendarSyncResult>('/calendar/sync-holidays').then(response => response.data)
