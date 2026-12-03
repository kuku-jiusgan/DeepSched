import http from './http'
import type { MonthlyPersonHoursReport } from '@/types/monthlyPersonHoursReport'

export const getMonthlyPersonHoursReport = (month: string): Promise<MonthlyPersonHoursReport> =>
  http.get<MonthlyPersonHoursReport>('/reports/monthly-person-hours', { params: { month } })
    .then(response => response.data)

export const exportMonthlyPersonHoursReport = (month: string): Promise<Blob> =>
  http.get<Blob>('/reports/monthly-person-hours/export', { params: { month }, responseType: 'blob' })
    .then(response => response.data)

export async function monthlyHoursErrorMessage(error: unknown, defaultMessage: string): Promise<string> {
  const response = (error as { response?: { data?: unknown } } | null)?.response
  let data = response?.data
  if (data instanceof Blob) {
    try { data = JSON.parse(await data.text()) as unknown }
    catch { return defaultMessage }
  }
  if (typeof data === 'object' && data !== null && 'detail' in data && typeof data.detail === 'string') {
    return data.detail
  }
  return defaultMessage
}
