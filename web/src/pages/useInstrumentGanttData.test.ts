import { beforeEach, describe, expect, it, vi } from 'vitest'
import { ref } from 'vue'
import dayjs from 'dayjs'
import type { PendingApprovalSnapshot } from '@/types/pendingApprovalForecast'
import { getPendingApprovalSnapshot } from '@/services/pendingApprovalForecast'
import { useInstrumentGanttData } from './useInstrumentGanttData'

vi.mock('vue', async importOriginal => ({ ...await importOriginal<typeof import('vue')>(), provide: vi.fn() }))
vi.mock('@/services/api', () => ({
  getInstrumentFaults: vi.fn().mockResolvedValue([]),
  getInstrumentBridgeReservations: vi.fn().mockResolvedValue([]),
  getInstruments: vi.fn().mockResolvedValue([]),
  getTaskTypes: vi.fn().mockResolvedValue([]),
  getTimeslots: vi.fn().mockResolvedValue([]),
}))
vi.mock('@/services/pendingApprovalForecast', () => ({
  getPendingApprovalSnapshot: vi.fn(), refreshPendingApprovalSnapshot: vi.fn(),
}))

describe('甘特图预测读取', () => {
  beforeEach(() => vi.clearAllMocks())

  it('预测读取未返回时，正式甘特图已结束加载', async () => {
    let complete!: (value: PendingApprovalSnapshot) => void
    vi.mocked(getPendingApprovalSnapshot).mockReturnValue(new Promise(resolve => { complete = resolve }))
    const afterLoad = vi.fn()
    const gantt = useInstrumentGanttData({ viewMode: ref('week'), cursorDate: ref(dayjs()), afterLoad })
    const request = gantt.loadData()
    await vi.waitFor(() => expect(gantt.loading.value).toBe(false))
    expect(afterLoad).toHaveBeenCalled()
    complete({ status: 'ready', input_version: 1, result_version: 1, generated_at: null, error: null, segments: [] })
    await request
    expect(getPendingApprovalSnapshot).toHaveBeenCalledTimes(1)
  })
})
