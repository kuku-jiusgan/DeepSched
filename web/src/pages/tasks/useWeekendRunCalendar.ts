import { computed, reactive, ref } from 'vue'
import type { Dayjs } from 'dayjs'
import { getWeekendRunCalendar, weekendRunErrorMessage } from '@/services/weekendRunApi'

export function useWeekendRunCalendar() {
  const selectableDates = ref<Record<string, boolean>>({})
  const loadedYears = new Set<number>()
  const pendingYears = new Map<number, Promise<void>>()
  const errors = reactive<Record<number, string>>({})
  const loadingCount = ref(0)
  const isCalendarLoading = computed(() => loadingCount.value > 0)
  const calendarError = computed(() => Object.values(errors).join('；'))

  async function fetchYear(year: number) {
    loadingCount.value += 1
    delete errors[year]
    try {
      const days = await getWeekendRunCalendar(year)
      const dates = Object.fromEntries(days.map(day => [day.date, day.is_selectable]))
      selectableDates.value = { ...selectableDates.value, ...dates }
      loadedYears.add(year)
    } catch (error: unknown) {
      errors[year] = weekendRunErrorMessage(error, `${year} 年工作日历加载失败，请重试`)
      console.error('周末运行工作日历加载失败', errors[year])
    } finally {
      pendingYears.delete(year)
      loadingCount.value -= 1
    }
  }

  function loadYear(year: number): Promise<void> {
    if (loadedYears.has(year)) return Promise.resolve()
    const existing = pendingYears.get(year)
    if (existing) return existing
    const request = fetchYear(year)
    pendingYears.set(year, request)
    return request
  }

  async function loadCalendar(date: Dayjs) {
    const year = date.year()
    const years = [year - 1, year, year + 1].filter(value => value >= 1 && value <= 9998)
    await Promise.all(years.map(loadYear))
  }

  function disabledDate(date: Dayjs) {
    return selectableDates.value[date.format('YYYY-MM-DD')] !== true
  }

  return { isCalendarLoading, calendarError, loadCalendar, disabledDate }
}
