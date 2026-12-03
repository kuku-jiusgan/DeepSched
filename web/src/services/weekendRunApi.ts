import http from './http'
import type { WeekendRun, WeekendRunCalendarDay, WeekendRunInput, WeekendRunOptions } from '@/types/weekendRun'

export const getWeekendRuns = (): Promise<WeekendRun[]> =>
  http.get<WeekendRun[]>('/weekend-runs').then(response => response.data)

export const getWeekendRunOptions = (): Promise<WeekendRunOptions> =>
  http.get<WeekendRunOptions>('/weekend-runs/options').then(response => response.data)

export const getWeekendRunCalendar = (year: number): Promise<WeekendRunCalendarDay[]> =>
  http.get<WeekendRunCalendarDay[]>('/weekend-runs/calendar', { params: { year } }).then(response => response.data)

export const createWeekendRun = (data: WeekendRunInput): Promise<WeekendRun> =>
  http.post<WeekendRun>('/weekend-runs', data).then(response => response.data)

export const updateWeekendRun = (id: number, data: WeekendRunInput): Promise<WeekendRun> =>
  http.put<WeekendRun>(`/weekend-runs/${id}`, data).then(response => response.data)

export const deleteWeekendRun = (id: number): Promise<void> =>
  http.delete<void>(`/weekend-runs/${id}`).then(() => undefined)

export function weekendRunErrorMessage(error: unknown, defaultMessage: string): string {
  const data = (error as { response?: { data?: { detail?: unknown } } } | null)?.response?.data
  return typeof data?.detail === 'string' ? data.detail : defaultMessage
}
