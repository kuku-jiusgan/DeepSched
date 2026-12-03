import { computed, h, type Component, type VNode } from 'vue'
import { canViewPage, permissionState } from '@/services/permissions'
import {
  FundOutlined, AppstoreOutlined, CheckSquareOutlined,
  ProjectOutlined, ScheduleOutlined, SettingOutlined,
  FileTextOutlined, DesktopOutlined,
  BarChartOutlined, UserOutlined, MessageOutlined,
  WarningOutlined, DatabaseOutlined, PartitionOutlined,
  ApartmentOutlined, TableOutlined, ToolOutlined,
  ThunderboltOutlined, SwapOutlined, DollarOutlined,
  BellOutlined, TeamOutlined, CalendarOutlined, LogoutOutlined,
  MenuFoldOutlined, MenuUnfoldOutlined, MenuOutlined, HomeOutlined,
  SafetyCertificateOutlined, RightOutlined,
} from '@ant-design/icons-vue'

interface AppMenuItem {
  key: string
  icon: () => VNode
  label: string
  mobile?: boolean
  mobileLabel?: string
  hidden?: boolean
  adminOnly?: boolean
  children?: AppMenuItem[]
}

const iconMap: Record<string, Component> = {
  FundOutlined, AppstoreOutlined, CheckSquareOutlined,
  ProjectOutlined, ScheduleOutlined, SettingOutlined,
  FileTextOutlined, DesktopOutlined,
  BarChartOutlined, UserOutlined, MessageOutlined,
  WarningOutlined, DatabaseOutlined, PartitionOutlined,
  ApartmentOutlined, TableOutlined, ToolOutlined,
  ThunderboltOutlined, SwapOutlined, DollarOutlined,
  BellOutlined, TeamOutlined, CalendarOutlined, LogoutOutlined,
  HomeOutlined,
  SafetyCertificateOutlined, RightOutlined,
}

function icon(name: string) {
  return () => h(iconMap[name])
}

const baseMenuItems: AppMenuItem[] = [
  { key: '/operations/cockpit', icon: icon('HomeOutlined'), label: '首页', mobile: false },
  { key: '/operations', icon: icon('FundOutlined'), label: '运营数据中台', hidden: true, children: [
    { key: '/operations/lab-status', icon: icon('DesktopOutlined'), label: '实验室状态大屏' },
  ]},
  { key: '/kanban', icon: icon('AppstoreOutlined'), label: '资源看板', mobile: false, children: [
    { key: '/kanban/instrument-gantt', icon: icon('BarChartOutlined'), label: '仪器甘特图' },
  ]},
  { key: '/tasks', icon: icon('CheckSquareOutlined'), label: '任务管理', mobile: true, mobileLabel: '工作', children: [
    { key: '/tasks/workspace', icon: icon('UserOutlined'), label: '个人工作台', mobile: true },
    { key: '/tasks/agenda', icon: icon('CalendarOutlined'), label: '我的安排', mobile: true },
    { key: '/tasks/weekend-runs', icon: icon('ScheduleOutlined'), label: '周末运行', mobile: true },
    { key: '/tasks/faults', icon: icon('ToolOutlined'), label: '故障提报', mobile: true },
  ]},
  { key: '/projects', icon: icon('ProjectOutlined'), label: '项目管理', mobile: true, mobileLabel: '管理查看', children: [
    { key: '/projects/detection-tasks', icon: icon('CheckSquareOutlined'), label: '检测任务管理', mobile: true },
    { key: '/projects/ledger', icon: icon('DatabaseOutlined'), label: '项目台账管理', mobile: true },
    { key: '/projects/plan-breakdown', icon: icon('PartitionOutlined'), label: '项目计划拆解' },
    { key: '/projects/process-dag', icon: icon('ApartmentOutlined'), label: '标准工序依赖配置' },
    { key: '/projects/resource-ledger', icon: icon('TableOutlined'), label: '仪器基础信息' },
  ]},
  { key: '/reports', icon: icon('BarChartOutlined'), label: '报表中心', mobile: true, mobileLabel: '管理查看', children: [
    { key: '/operations/reports', icon: icon('FileTextOutlined'), label: '项目工时统计报表', mobile: true },
    { key: '/operations/monthly-person-hours', icon: icon('TeamOutlined'), label: '月度人员工时报表', mobile: true },
    { key: '/operations/instrument-utilization', icon: icon('BarChartOutlined'), label: '仪器利用率报表', mobile: true },
  ]},
  { key: '/schedule', icon: icon('ScheduleOutlined'), label: '排程管理', children: [
    { key: '/schedule/rules', icon: icon('ToolOutlined'), label: '排程规则配置' },
    { key: '/schedule/engine', icon: icon('ThunderboltOutlined'), label: '自动排程引擎', adminOnly: true },
    { key: '/schedule/insert-order', icon: icon('DollarOutlined'), label: '插单代价计算' },
  ]},
  { key: '/system', icon: icon('SettingOutlined'), label: '系统管理', children: [
    { key: '/system/alerts', icon: icon('BellOutlined'), label: '智能预警推送' },
    { key: '/system/audit-logs', icon: icon('FileTextOutlined'), label: '操作日志' },
    { key: '/system/users', icon: icon('TeamOutlined'), label: '用户管理' },
    { key: '/system/roles', icon: icon('SafetyCertificateOutlined'), label: '角色管理' },
    { key: '/system/basic', icon: icon('SettingOutlined'), label: '标准任务类型' },
    { key: '/system/calendar', icon: icon('CalendarOutlined'), label: '工作日历管理' },
  ]},
]

export const menuItems = computed(() => {
  permissionState.permissions
  return filterMenuItems(baseMenuItems)
})

// 手机端菜单 = 「常用」（mobile 标记的入口）+ 桌面端同一套完整菜单。
// 只给白名单会让手机端能去的地方远少于账号实际权限，这里补齐其余分组。
export const mobileVisibleMenuItems = computed(() => {
  permissionState.permissions
  const quickEntries = baseMenuItems
    .filter(item => item.mobile && !item.hidden)
    .flatMap(item => (item.children ?? [item]).filter(
      entry => entry.mobile && canViewPage(entry.key),
    ))
  const quickKeys = new Set(quickEntries.map(entry => entry.key))
  const remaining = filterMenuItems(baseMenuItems)
    .map(item => ({
      ...item,
      children: item.children?.filter(child => !quickKeys.has(child.key)),
    }))
    .filter(item => (item.children ? item.children.length > 0 : !quickKeys.has(item.key)))
  return [
    ...(quickEntries.length ? [{ key: '__quick', icon: icon('AppstoreOutlined'), label: '常用', mobileLabel: '常用', children: quickEntries }] : []),
    ...remaining,
  ]
})

function filterMenuItems(items: typeof baseMenuItems) {
  return items
    .filter(item => !item.hidden)
    .map(item => ({
      ...item,
      children: item.children?.filter(child => canViewPage(child.key)),
    }))
    .filter(item => item.children ? item.children.length > 0 : canViewPage(item.key))
}
