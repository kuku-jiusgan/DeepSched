import api from './http'
import type { PendingApprovalSnapshot } from '@/types/pendingApprovalForecast'

const endpoint = '/approval-gates/pending-forecast'

export const getPendingApprovalSnapshot = (): Promise<PendingApprovalSnapshot> =>
  api.get<PendingApprovalSnapshot>(`${endpoint}/snapshot`, { timeout: 5000 }).then(response => response.data)

export const refreshPendingApprovalSnapshot = (): Promise<PendingApprovalSnapshot> =>
  api.post<PendingApprovalSnapshot>(`${endpoint}/refresh`, undefined, { timeout: 5000 }).then(response => response.data)
