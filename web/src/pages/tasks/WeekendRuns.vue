<template>
  <div class="weekend-runs-page">
    <header class="page-header"><h2>周末运行</h2></header>
    <div class="run-toolbar">
      <a-button v-operation="'create'" type="primary" :disabled="isLoading || !!loadError || isFormOpen || isBusy" @click="openCreate">
        <PlusOutlined /> 登记运行
      </a-button>
      <a-button :loading="isLoading" :disabled="isBusy" @click="loadData">刷新</a-button>
    </div>

    <section v-if="isFormOpen" class="run-editor" aria-label="周末运行登记">
      <h3>{{ editingId === null ? '登记运行' : '编辑运行' }}</h3>
      <a-alert v-if="saveError" type="error" :message="saveError" show-icon class="run-error" />
      <a-alert v-if="calendarError" type="error" :message="calendarError" show-icon class="run-error">
        <template #action><a-button size="small" :loading="isCalendarLoading" @click="loadFormCalendar">重试</a-button></template>
      </a-alert>
      <a-form ref="formRef" :model="form" layout="vertical" :disabled="isSaving" @finish="saveRun">
        <div class="run-fields">
          <a-form-item label="仪器" name="instrumentId" :rules="[{ required: true, message: '请选择仪器' }]">
            <a-select v-model:value="form.instrumentId" :options="instrumentOptions" show-search option-filter-prop="label" placeholder="选择仪器" />
          </a-form-item>
          <a-form-item label="人员" name="operatorId" :rules="[{ required: true, message: '请选择人员' }]">
            <a-select v-model:value="form.operatorId" :options="operatorOptions" show-search option-filter-prop="label" placeholder="选择人员" />
          </a-form-item>
          <a-form-item label="开始时间" name="startedAt" :rules="[{ required: true, message: '请选择开始时间' }]">
            <a-date-picker v-model:value="form.startedAt" show-time :show-now="false" :disabled-date="disabledDate"
              format="YYYY-MM-DD HH:mm" value-format="YYYY-MM-DDTHH:mm:ss" placeholder="选择开始时间" @panel-change="loadCalendar" />
          </a-form-item>
          <a-form-item label="结束时间" name="endedAt" :rules="[{ required: true, message: '请选择结束时间' }]">
            <a-date-picker v-model:value="form.endedAt" show-time :show-now="false" :disabled-date="disabledDate"
              format="YYYY-MM-DD HH:mm" value-format="YYYY-MM-DDTHH:mm:ss" placeholder="选择结束时间" @panel-change="loadCalendar" />
          </a-form-item>
        </div>
        <a-space>
          <a-button type="primary" html-type="submit" :loading="isSaving || isCalendarLoading" :disabled="!!calendarError || isCalendarLoading">保存</a-button>
          <a-button :disabled="isSaving" @click="closeEditor">取消</a-button>
        </a-space>
      </a-form>
    </section>

    <a-alert v-if="loadError" type="error" :message="loadError" show-icon class="run-error">
      <template #action><a-button size="small" :loading="isLoading" @click="loadData">重试</a-button></template>
    </a-alert>
    <a-skeleton v-if="isLoading && !runs.length" active :paragraph="{ rows: 5 }" />
    <a-empty v-else-if="!loadError && !runs.length" description="暂无周末运行记录" />
    <a-table v-else-if="!loadError" :data-source="runs" :columns="columns" :loading="isLoading" row-key="id"
      :pagination="{ pageSize: 12, showSizeChanger: true }" :scroll="{ x: 1080 }" size="middle" class="runs-table">
      <template #bodyCell="{ column, record }">
        <template v-if="column.key === 'instrument'">
          <strong>{{ record.instrument_code }}</strong><div>{{ record.instrument_name }}</div>
        </template>
        <template v-else-if="column.key === 'started_at'">{{ formatDateTime(record.started_at) }}</template>
        <template v-else-if="column.key === 'ended_at'">{{ formatDateTime(record.ended_at) }}</template>
        <template v-else-if="column.key === 'status'">
          <a-tag :color="taskStatusColor(record.status)">{{ taskStatusLabel(record.status) }}</a-tag>
        </template>
        <template v-else-if="column.key === 'actions'">
          <a-space>
            <a-button v-operation="'edit'" type="link" size="small" :disabled="isBusy || isFormOpen" @click="openEdit(record)">编辑</a-button>
            <a-popconfirm title="删除这条周末运行记录？" ok-text="删除" cancel-text="取消" :disabled="isBusy || isFormOpen" @confirm="removeRun(record.id)">
              <a-button v-operation="'delete'" type="link" danger size="small" :loading="deletingId === record.id" :disabled="isBusy || isFormOpen">删除</a-button>
            </a-popconfirm>
          </a-space>
        </template>
      </template>
      <template #emptyText><a-empty description="暂无周末运行记录" /></template>
    </a-table>
  </div>
</template>

<script setup lang="ts">
import { computed, nextTick, onMounted, reactive, ref, watch } from 'vue'
import { message, type FormInstance, type TableColumnsType } from 'ant-design-vue'
import { PlusOutlined } from '@ant-design/icons-vue'
import dayjs from 'dayjs'
import {
  createWeekendRun, deleteWeekendRun, getWeekendRunOptions, getWeekendRuns,
  updateWeekendRun, weekendRunErrorMessage,
} from '@/services/weekendRunApi'
import type { WeekendRun, WeekendRunOptions } from '@/types/weekendRun'
import { taskStatusColor, taskStatusLabel } from '@/utils/statusMeta'
import { useWeekendRunCalendar } from './useWeekendRunCalendar'

interface RunForm {
  instrumentId?: number
  operatorId?: number
  startedAt: string
  endedAt: string
}

const runs = ref<WeekendRun[]>([])
const options = ref<WeekendRunOptions>({ instruments: [], operators: [] })
const isLoading = ref(false)
const isSaving = ref(false)
const isFormOpen = ref(false)
const editingId = ref<number | null>(null)
const deletingId = ref<number | null>(null)
const loadError = ref('')
const saveError = ref('')
const formRef = ref<FormInstance>()
const form = reactive<RunForm>({ startedAt: '', endedAt: '' })
const { isCalendarLoading, calendarError, loadCalendar, disabledDate } = useWeekendRunCalendar()
const isBusy = computed(() => isLoading.value || isSaving.value || deletingId.value !== null)
const instrumentOptions = computed(() => options.value.instruments.map(row => ({ value: row.id, label: `${row.code} · ${row.name}` })))
const operatorOptions = computed(() => options.value.operators.map(row => ({ value: row.id, label: row.display_name })))
const columns: TableColumnsType<WeekendRun> = [
  { title: '仪器', key: 'instrument', width: 230 },
  { title: '人员', dataIndex: 'operator_name', width: 100 },
  { title: '开始时间', key: 'started_at', width: 170 },
  { title: '结束时间', key: 'ended_at', width: 170 },
  { title: '运行时长(h)', dataIndex: 'duration_hours', width: 120, align: 'right' },
  { title: '状态', key: 'status', width: 100 },
  { title: '操作', key: 'actions', width: 150 },
]

function formatDateTime(value: string) { return dayjs(value).format('YYYY-MM-DD HH:mm') }

async function loadFormCalendar() {
  await Promise.all([loadCalendar(dayjs(form.startedAt || undefined)), loadCalendar(dayjs(form.endedAt || undefined))])
}

watch(() => [isFormOpen.value, form.startedAt, form.endedAt], () => {
  if (isFormOpen.value) void loadFormCalendar()
})

async function loadData() {
  if (isBusy.value) return
  isLoading.value = true
  loadError.value = ''
  try {
    const [rows, reference] = await Promise.all([getWeekendRuns(), getWeekendRunOptions()])
    runs.value = rows
    options.value = reference
  } catch (error: unknown) {
    loadError.value = weekendRunErrorMessage(error, '周末运行加载失败，请重试')
    console.error('周末运行加载失败', loadError.value)
  } finally {
    isLoading.value = false
  }
}

async function focusEditor() {
  await nextTick()
  document.querySelector<HTMLInputElement>('.run-editor input')?.focus()
}

function openCreate() {
  editingId.value = null
  Object.assign(form, { instrumentId: undefined, operatorId: undefined, startedAt: '', endedAt: '' })
  saveError.value = ''
  isFormOpen.value = true
  void focusEditor()
}

function openEdit(run: WeekendRun) {
  editingId.value = run.id
  Object.assign(form, { instrumentId: run.instrument_id, operatorId: run.operator_id, startedAt: run.started_at, endedAt: run.ended_at })
  saveError.value = ''
  isFormOpen.value = true
  void focusEditor()
}

function closeEditor() {
  isFormOpen.value = false
  saveError.value = ''
  formRef.value?.clearValidate()
}

async function saveRun() {
  if (isBusy.value || isCalendarLoading.value || calendarError.value || form.instrumentId === undefined || form.operatorId === undefined) return
  isSaving.value = true
  saveError.value = ''
  try {
    const data = { instrument_id: form.instrumentId, operator_id: form.operatorId, started_at: form.startedAt, ended_at: form.endedAt }
    if (editingId.value === null) await createWeekendRun(data)
    else await updateWeekendRun(editingId.value, data)
    closeEditor()
    message.success('周末运行已保存')
  } catch (error: unknown) {
    saveError.value = weekendRunErrorMessage(error, '周末运行保存失败，请重试')
    console.error('周末运行保存失败', saveError.value)
    return
  } finally {
    isSaving.value = false
  }
  await loadData()
}

async function removeRun(id: number) {
  if (isBusy.value) return
  deletingId.value = id
  try {
    await deleteWeekendRun(id)
    message.success('周末运行已删除')
  } catch (error: unknown) {
    const detail = weekendRunErrorMessage(error, '周末运行删除失败，请重试')
    console.error('周末运行删除失败', detail)
    message.error(detail)
    return
  } finally {
    deletingId.value = null
  }
  await loadData()
}

onMounted(loadData)
</script>

<style scoped>
.weekend-runs-page { min-width: 0; }
.run-toolbar { display: flex; flex-wrap: wrap; gap: 8px; margin-bottom: 16px; }
.run-editor { margin-bottom: 20px; padding: 20px; border: 1px solid #d9d9d9; border-radius: 8px; background: #fff; }
.run-editor h3 { margin: 0 0 16px; font-size: 16px; }
.run-fields { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 0 20px; }
.run-fields :deep(.ant-picker) { width: 100%; }
.run-error { margin-bottom: 16px; }
.runs-table { min-width: 0; }
@media (max-width: 640px) {
  .run-fields { grid-template-columns: minmax(0, 1fr); }
  .run-editor { padding: 16px; }
}
</style>
