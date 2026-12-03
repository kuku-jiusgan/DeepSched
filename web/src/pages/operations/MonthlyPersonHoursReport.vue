<template>
  <div class="monthly-hours-page">
    <header class="page-header"><h2>月度人员工时报表</h2></header>

    <div class="report-toolbar">
      <label for="report-month">统计月份</label>
      <a-date-picker
        id="report-month"
        v-model:value="selectedMonth"
        picker="month"
        format="YYYY-MM"
        :allow-clear="false"
        :disabled-date="disabledFutureMonth"
        :disabled="isLoading || isExporting"
      />
      <a-button type="primary" :loading="isLoading" :disabled="isExporting" @click="loadReport">查询</a-button>
      <a-button :disabled="isLoading || isExporting" @click="resetMonth">本月</a-button>
      <a-button class="export-button" :loading="isExporting" :disabled="!report || isLoading" @click="exportExcel">
        <DownloadOutlined /> 导出 Excel
      </a-button>
    </div>

    <div v-if="report" class="report-meta">
      <span>{{ report.month }}</span>
      <span>{{ report.person_count }} 人</span>
      <span>合计 <strong>{{ formatHours(report.actual_hours) }}</strong> h</span>
    </div>

    <a-alert v-if="errorMessage" type="error" :message="errorMessage" show-icon class="report-error">
      <template #action><a-button size="small" :loading="isLoading" @click="loadReport">重试</a-button></template>
    </a-alert>
    <a-skeleton v-if="isLoading && !report" active :paragraph="{ rows: 6 }" />
    <a-table
      v-else-if="report"
      :data-source="rows"
      :columns="columns"
      :loading="isLoading"
      :pagination="false"
      :scroll="{ x: 760 }"
      v-model:expanded-row-keys="expandedRowKeys"
      :show-expand-column="false"
      row-key="row_key"
      bordered
      size="middle"
      class="hours-table"
    >
      <template #expandedRowRender="{ record }">
        <MonthlyPersonHoursDetails :days="record.days" :operator-name="record.operator_name" />
      </template>
      <template #bodyCell="{ column, record }">
        <template v-if="column.key === 'actual_hours'">{{ formatHours(record.actual_hours) }}</template>
        <template v-else-if="column.key === 'person_hours'"><span>{{ record.isPersonFirst ? formatHours(record.person_hours) : '' }}</span></template>
        <template v-else-if="column.key === 'project_code'">
          <span class="project-code">
            <button
              type="button"
              class="detail-toggle"
              :aria-expanded="expandedRowKeys.includes(record.row_key)"
              :aria-label="`${expandedRowKeys.includes(record.row_key) ? '收起' : '展开'}${record.operator_name}的${record.project_name}每日明细`"
              @click="toggleRow(record.row_key)"
            ><MinusOutlined v-if="expandedRowKeys.includes(record.row_key)" /><PlusOutlined v-else /></button>
            {{ record.project_code ?? '—' }}
          </span>
        </template>
      </template>
      <template #summary>
        <a-table-summary v-if="rows.length">
          <a-table-summary-row>
            <a-table-summary-cell :index="0" :col-span="3" align="center">合计</a-table-summary-cell>
            <a-table-summary-cell :index="3" align="center">{{ formatHours(report.actual_hours) }}</a-table-summary-cell>
            <a-table-summary-cell :index="4" />
          </a-table-summary-row>
        </a-table-summary>
      </template>
      <template #emptyText><a-empty description="本月暂无实际工时" /></template>
    </a-table>
  </div>
</template>

<script setup lang="ts">
import { computed, onMounted, ref } from 'vue'
import dayjs, { type Dayjs } from 'dayjs'
import { message, type TableColumnsType } from 'ant-design-vue'
import { DownloadOutlined, MinusOutlined, PlusOutlined } from '@ant-design/icons-vue'
import MonthlyPersonHoursDetails from './MonthlyPersonHoursDetails.vue'
import {
  exportMonthlyPersonHoursReport,
  getMonthlyPersonHoursReport,
  monthlyHoursErrorMessage,
} from '@/services/monthlyPersonHoursReport'
import type { MonthlyPersonHoursReport, MonthlyProjectHours } from '@/types/monthlyPersonHoursReport'

interface HoursRow extends MonthlyProjectHours {
  row_key: string
  operator_name: string
  person_hours: number
  row_span: number
  isPersonFirst: boolean
}

const selectedMonth = ref<Dayjs>(dayjs().startOf('month'))
const report = ref<MonthlyPersonHoursReport | null>(null)
const isLoading = ref(false)
const isExporting = ref(false)
const errorMessage = ref('')
const expandedRowKeys = ref<string[]>([])
const rows = computed<HoursRow[]>(() => (report.value?.items ?? []).flatMap(person => {
  const hasExpandedProject = person.projects.some(project => expandedRowKeys.value.includes(`${person.operator_id}:${project.project_key}`))
  return person.projects.map((project, index) => ({
    ...project,
    row_key: `${person.operator_id}:${project.project_key}`,
    operator_name: person.operator_name,
    person_hours: person.actual_hours,
    row_span: hasExpandedProject ? 1 : index === 0 ? person.projects.length : 0,
    isPersonFirst: index === 0,
  }))
}))
const columns: TableColumnsType<HoursRow> = [
  { title: '人员', dataIndex: 'operator_name', key: 'operator_name', width: 120, align: 'center', className: 'person-name-cell', customCell: row => ({ rowSpan: row.row_span }) },
  { title: '项目编号', dataIndex: 'project_code', key: 'project_code', width: 180, align: 'center' },
  { title: '项目名称', dataIndex: 'project_name', key: 'project_name', width: 260, align: 'center' },
  { title: '实际工时(h)', dataIndex: 'actual_hours', key: 'actual_hours', width: 140, align: 'center' },
  { title: '人员合计(h)', dataIndex: 'person_hours', key: 'person_hours', width: 140, align: 'center', className: 'person-total-cell', customCell: row => ({ rowSpan: row.row_span }) },
]

function disabledFutureMonth(current: Dayjs) { return current.isAfter(dayjs(), 'month') }
function formatHours(value: number) { return value.toFixed(2) }
function toggleRow(rowKey: string) {
  expandedRowKeys.value = expandedRowKeys.value.includes(rowKey)
    ? expandedRowKeys.value.filter(key => key !== rowKey)
    : [...expandedRowKeys.value, rowKey]
}
function resetMonth() {
  selectedMonth.value = dayjs().startOf('month')
  void loadReport()
}

async function loadReport() {
  if (isLoading.value) return
  isLoading.value = true
  errorMessage.value = ''
  report.value = null
  expandedRowKeys.value = []
  try {
    report.value = await getMonthlyPersonHoursReport(selectedMonth.value.format('YYYY-MM'))
  } catch (error: unknown) {
    errorMessage.value = await monthlyHoursErrorMessage(error, '月度人员工时报表加载失败，请稍后重试')
  } finally {
    isLoading.value = false
  }
}

async function exportExcel() {
  if (!report.value || isExporting.value) return
  const month = report.value.month
  isExporting.value = true
  try {
    const blob = await exportMonthlyPersonHoursReport(month)
    const url = URL.createObjectURL(blob)
    const link = document.createElement('a')
    link.href = url
    link.download = `月度人员工时报表-${month}.xlsx`
    link.click()
    URL.revokeObjectURL(url)
    message.success('Excel 报表已导出')
  } catch (error: unknown) {
    message.error(await monthlyHoursErrorMessage(error, '月度人员工时报表导出失败，请稍后重试'))
  } finally {
    isExporting.value = false
  }
}

onMounted(loadReport)
</script>

<style scoped>
.monthly-hours-page {
  --report-border: color-mix(in srgb, var(--color-border) 75%, var(--color-text-secondary));
  --report-border-strong: color-mix(in srgb, var(--color-border) 50%, var(--color-text-secondary));
  min-width: 0;
}
.page-header { margin-bottom: var(--space-lg); padding-right: 180px; }
.page-header h2 { margin: 0; color: var(--color-text-primary); font-size: 22px; font-weight: 650; }
.report-toolbar { display: flex; align-items: center; flex-wrap: wrap; gap: var(--space-sm); min-height: 48px; padding: var(--space-sm) 0; border-top: 1px solid var(--color-border); }
.report-toolbar label { color: var(--color-text-secondary); }
.export-button { margin-left: auto; }
.report-meta { display: flex; flex-wrap: wrap; gap: var(--space-lg); padding: var(--space-md) 0; color: var(--color-text-secondary); font-variant-numeric: tabular-nums; }
.report-meta strong { color: var(--color-text-primary); font-weight: 600; }
.report-error { margin: var(--space-md) 0; }
.hours-table { font-variant-numeric: tabular-nums; }
.project-code { display: inline-flex; align-items: center; gap: 8px; }
.detail-toggle { display: inline-flex; align-items: center; justify-content: center; width: 16px; height: 16px; padding: 0; border: 1px solid var(--report-border-strong); border-radius: 2px; background: var(--color-surface); color: var(--color-text-secondary); font-size: 10px; cursor: pointer; }
.detail-toggle:hover { color: var(--color-accent); border-color: var(--color-accent); }
.detail-toggle:active { background: var(--color-border-light); }
.detail-toggle:focus-visible { outline: 2px solid var(--color-accent); outline-offset: 2px; }
.hours-table :deep(.ant-table) { color: var(--color-text-primary); font-size: 14px !important; }
.hours-table :deep(.ant-table-container) { border-color: var(--report-border-strong) !important; }
.hours-table :deep(.ant-table-thead > tr > th) {
  height: 48px;
  color: var(--color-text-primary) !important;
  background: var(--color-border-light) !important;
  border-color: var(--report-border) !important;
  font-size: 13px !important;
  font-weight: 600 !important;
  letter-spacing: normal !important;
  text-transform: none !important;
  white-space: nowrap;
}
.hours-table :deep(.ant-table-cell) { padding: 12px var(--space-md); vertical-align: middle; }
.hours-table :deep(.ant-table-tbody > tr > td),
.hours-table :deep(.ant-table-summary > tr > td) { border-color: var(--report-border) !important; }
.hours-table :deep(.ant-table-tbody > tr > .person-name-cell),
.hours-table :deep(.ant-table-tbody > tr > .person-total-cell) { background: var(--color-bg); font-weight: 600; }
.hours-table :deep(.ant-table-summary) { font-weight: 600; }
.hours-table :deep(.ant-table-summary > tr > td) { background: var(--color-border-light); border-top: 1px solid var(--report-border-strong) !important; }
.hours-table :deep(.ant-table-expanded-row > td) { padding: var(--space-md); }
@media (max-width: 768px) {
  .page-header { padding-right: 0; }
  .report-toolbar { gap: var(--space-sm); }
  .report-toolbar label { flex-basis: 100%; }
  .report-toolbar :deep(.ant-picker) { flex: 1; min-width: 120px; }
  .export-button { flex-basis: 100%; margin-left: 0; }
  .report-meta { gap: var(--space-md); }
  .hours-table :deep(.ant-table-thead > tr > th) { font-size: 14px !important; }
}
</style>
