import { describe, expect, it, vi } from 'vitest'
import dayjs from 'dayjs'
import { getWeekendRunCalendar } from '@/services/weekendRunApi'
import { useWeekendRunCalendar } from './useWeekendRunCalendar'

vi.mock('@/services/weekendRunApi', () => ({
  getWeekendRunCalendar: vi.fn(),
  weekendRunErrorMessage: (_error: unknown, defaultMessage: string) => defaultMessage,
}))

describe('周末运行日期选择', () => {
  it('仅使用后端日期元数据，允许节假日并禁用补班日和未加载日期', async () => {
    vi.mocked(getWeekendRunCalendar).mockImplementation(async year => year === 2026 ? [
      { date: '2026-11-07', is_selectable: true },
      { date: '2026-11-08', is_selectable: false },
      { date: '2026-11-09', is_selectable: true },
      { date: '2026-11-10', is_selectable: false },
    ] : [])
    const calendar = useWeekendRunCalendar()
    expect(calendar.disabledDate(dayjs('2026-11-07'))).toBe(true)
    await calendar.loadCalendar(dayjs('2026-11-07'))
    expect(calendar.disabledDate(dayjs('2026-11-07'))).toBe(false)
    expect(calendar.disabledDate(dayjs('2026-11-08'))).toBe(true)
    expect(calendar.disabledDate(dayjs('2026-11-09'))).toBe(false)
    expect(calendar.disabledDate(dayjs('2026-11-10'))).toBe(true)
    expect(calendar.disabledDate(dayjs('2030-11-09'))).toBe(true)
  })

  it('加载失败时保留错误并禁用日期，重试成功后恢复选择', async () => {
    const consoleError = vi.spyOn(console, 'error').mockImplementation(() => undefined)
    vi.mocked(getWeekendRunCalendar).mockRejectedValue(new Error('calendar unavailable'))
    const calendar = useWeekendRunCalendar()
    await calendar.loadCalendar(dayjs('2026-11-07'))
    expect(calendar.calendarError.value).toContain('工作日历加载失败')
    expect(calendar.disabledDate(dayjs('2026-11-07'))).toBe(true)
    expect(calendar.isCalendarLoading.value).toBe(false)
    vi.mocked(getWeekendRunCalendar).mockImplementation(async year => year === 2026
      ? [{ date: '2026-11-07', is_selectable: true }] : [])
    await calendar.loadCalendar(dayjs('2026-11-07'))
    expect(calendar.calendarError.value).toBe('')
    expect(calendar.disabledDate(dayjs('2026-11-07'))).toBe(false)
    consoleError.mockRestore()
  })

  it('跨年切换时加载新年份并合并相同年份的请求', async () => {
    vi.mocked(getWeekendRunCalendar).mockClear()
    vi.mocked(getWeekendRunCalendar).mockImplementation(async year => [{ date: `${year}-01-01`, is_selectable: true }])
    const calendar = useWeekendRunCalendar()
    await Promise.all([calendar.loadCalendar(dayjs('2026-12-31')), calendar.loadCalendar(dayjs('2027-01-01'))])
    expect(vi.mocked(getWeekendRunCalendar).mock.calls.map(([year]) => year).sort()).toEqual([2025, 2026, 2027, 2028])
    expect(calendar.disabledDate(dayjs('2027-01-01'))).toBe(false)
  })
})
