export interface PluginApi {
  get<T = unknown>(url: string, config?: unknown): Promise<T>
  post?<T = unknown>(url: string, data?: unknown, config?: unknown): Promise<T>
}

export interface ApiResponse<T> {
  success: boolean
  message: string
  data: T | null
}

export interface SummaryPayload {
  mode: string
  auth_mode: string
  active_count: number
  pending_count: number
  delayed_count: number
  queue_size: number
  debounce_seconds: number
  multi_debounce_seconds: number
  delay_upload_enabled: boolean
  delay_upload_mode: string
  delay_upload_minutes: number
  delay_fresh_hours: number
  auto_upload_enabled: boolean
  emby_check_enabled: boolean
  enabled: boolean
  last_error: string
  last_check_ok: boolean | null
  last_check_at: string
}

export const DEFAULT_PREFERRED_TEAMS =
  'MWeb,NGB,HiveWeb,HHWEB,HDSWEB,CHDWEB,ADWeb,NTb,FFans,OurTV,UBWEB,AY,CHD,CHDBits,HDSky,WiKi,OurBits,CMCT,CMCTV,BHDstudio,DreamHD,MTeam,Audies,ADE,BeiTai,SSD,PTer,LemonHD,DON,CtrlHD,SA89,D-Z0N3,FLUX,HDU,U2,QHstudio,UBits,HDHIVE,DBTV'

export const DEFAULT_UPLOAD_EXTENSIONS = 'mp4,mkv,iso,avi,wmv,rmvb,flac,ts'

export const DEFAULT_UPLOAD_MAPPINGS =
  '/Media/Emby/电影|/Emby/电影|/459T/Cloud-Media-SynC/转存文件夹\n/Media/Emby/电视剧|/Emby/电视剧|/459T/Cloud-Media-SynC/转存文件夹'

export interface PluginConfig {
  enabled: boolean
  send_notify: boolean
  test_connection: boolean
  trigger_now: boolean
  cd2_host: string
  cd2_port: string
  cd2_api_token: string
  cd2_username: string
  cd2_password: string
  auto_upload_enabled: boolean
  copy_conflict_policy: string
  upload_extensions: string
  upload_mappings: string
  delay_upload_enabled: boolean
  delay_upload_mode: string
  delay_upload_minutes: number
  delay_fresh_hours: number
  delay_when_no_pubdate: boolean
  emby_check_enabled: boolean
  emby_skip_equal: boolean
  emby_host: string
  emby_api_key: string
  emby_cloud_dirs: string
  preferred_teams: string
  watch_dirs: string
  debounce_seconds: number
  multi_debounce_seconds: number
  poll_interval: number
  only_backup: boolean
  watch_fs_change: boolean
  cms_domain: string
  cms_api_token: string
  cms_notify_type: string
}

export type ConfigKey = keyof PluginConfig

export const DEFAULT_CONFIG: PluginConfig = {
  enabled: false,
  send_notify: false,
  test_connection: false,
  trigger_now: false,
  cd2_host: '10.10.10.40',
  cd2_port: '19798',
  cd2_api_token: '',
  cd2_username: '',
  cd2_password: '',
  auto_upload_enabled: false,
  copy_conflict_policy: 'skip',
  upload_extensions: DEFAULT_UPLOAD_EXTENSIONS,
  upload_mappings: DEFAULT_UPLOAD_MAPPINGS,
  delay_upload_enabled: false,
  delay_upload_mode: 'fresh_full_pack',
  delay_upload_minutes: 60,
  delay_fresh_hours: 6,
  delay_when_no_pubdate: true,
  emby_check_enabled: false,
  emby_skip_equal: true,
  emby_host: 'http://10.10.10.40:8096',
  emby_api_key: '',
  emby_cloud_dirs: '/Cloud',
  preferred_teams: DEFAULT_PREFERRED_TEAMS,
  watch_dirs: '/459T/Cloud-Media-SynC/转存文件夹',
  debounce_seconds: 10,
  multi_debounce_seconds: 120,
  poll_interval: 3,
  only_backup: false,
  watch_fs_change: true,
  cms_domain: 'http://10.10.10.40:9526',
  cms_api_token: 'cloud_media_sync',
  cms_notify_type: 'auto_organize',
}

export type GroupKey = 'global' | 'cd2' | 'upload' | 'delay' | 'emby' | 'cms'

export interface GroupMeta {
  key: GroupKey
  title: string
  subtitle: string
  icon: string
}

export const GROUPS: GroupMeta[] = [
  { key: 'global', title: '全局运行', subtitle: '插件总开关、通知与一次性动作', icon: 'mdi-tune-variant' },
  { key: 'cd2', title: 'CloudDrive2', subtitle: '内网地址与本地 API 令牌认证', icon: 'mdi-cloud-outline' },
  { key: 'upload', title: '自动上传', subtitle: '整理硬链接后投递 CD2 原生复制', icon: 'mdi-cloud-upload-outline' },
  { key: 'delay', title: '延迟上传', subtitle: '新发布全集包延后投递以命中秒传', icon: 'mdi-timer-sand' },
  { key: 'emby', title: 'Emby 洗版', subtitle: '上传前比对 Cloud 库版本避免降级', icon: 'mdi-auto-fix' },
  { key: 'cms', title: '监控与 CMS', subtitle: '目录监控、防抖策略与 CMS 触发接口', icon: 'mdi-bell-ring-outline' },
]

export function normalizeConfig(raw: unknown): PluginConfig {
  const src = raw && typeof raw === 'object' ? (raw as Record<string, unknown>) : {}
  const toBool = (v: unknown, fallback: boolean) => (typeof v === 'boolean' ? v : fallback)
  const toStr = (v: unknown, fallback: string) =>
    v === undefined || v === null ? fallback : String(v)
  const toNum = (v: unknown, fallback: number, min: number, max: number) => {
    const n = Number(v)
    if (!Number.isFinite(n)) return fallback
    return Math.min(max, Math.max(min, Math.round(n)))
  }

  return {
    enabled: toBool(src.enabled, DEFAULT_CONFIG.enabled),
    send_notify: toBool(src.send_notify, DEFAULT_CONFIG.send_notify),
    test_connection: false,
    trigger_now: false,
    cd2_host: toStr(src.cd2_host, DEFAULT_CONFIG.cd2_host),
    cd2_port: toStr(src.cd2_port, DEFAULT_CONFIG.cd2_port),
    cd2_api_token: toStr(src.cd2_api_token, DEFAULT_CONFIG.cd2_api_token),
    cd2_username: toStr(src.cd2_username, DEFAULT_CONFIG.cd2_username),
    cd2_password: toStr(src.cd2_password, DEFAULT_CONFIG.cd2_password),
    auto_upload_enabled: toBool(src.auto_upload_enabled, DEFAULT_CONFIG.auto_upload_enabled),
    copy_conflict_policy: toStr(src.copy_conflict_policy, DEFAULT_CONFIG.copy_conflict_policy) || 'skip',
    upload_extensions: toStr(src.upload_extensions, DEFAULT_CONFIG.upload_extensions),
    upload_mappings: toStr(src.upload_mappings, DEFAULT_CONFIG.upload_mappings),
    delay_upload_enabled: toBool(src.delay_upload_enabled, DEFAULT_CONFIG.delay_upload_enabled),
    delay_upload_mode: toStr(src.delay_upload_mode, DEFAULT_CONFIG.delay_upload_mode) || 'fresh_full_pack',
    delay_upload_minutes: toNum(src.delay_upload_minutes, DEFAULT_CONFIG.delay_upload_minutes, 1, 1440),
    delay_fresh_hours: toNum(src.delay_fresh_hours, DEFAULT_CONFIG.delay_fresh_hours, 1, 168),
    delay_when_no_pubdate: toBool(src.delay_when_no_pubdate, DEFAULT_CONFIG.delay_when_no_pubdate),
    emby_check_enabled: toBool(src.emby_check_enabled, DEFAULT_CONFIG.emby_check_enabled),
    emby_skip_equal: toBool(src.emby_skip_equal, DEFAULT_CONFIG.emby_skip_equal),
    emby_host: toStr(src.emby_host, DEFAULT_CONFIG.emby_host),
    emby_api_key: toStr(src.emby_api_key, DEFAULT_CONFIG.emby_api_key),
    emby_cloud_dirs: toStr(src.emby_cloud_dirs, DEFAULT_CONFIG.emby_cloud_dirs),
    preferred_teams: toStr(src.preferred_teams, DEFAULT_CONFIG.preferred_teams),
    watch_dirs: toStr(src.watch_dirs, DEFAULT_CONFIG.watch_dirs),
    debounce_seconds: toNum(src.debounce_seconds, DEFAULT_CONFIG.debounce_seconds, 1, 1800),
    multi_debounce_seconds: toNum(src.multi_debounce_seconds, DEFAULT_CONFIG.multi_debounce_seconds, 1, 3600),
    poll_interval: toNum(src.poll_interval, DEFAULT_CONFIG.poll_interval, 1, 300),
    only_backup: toBool(src.only_backup, DEFAULT_CONFIG.only_backup),
    watch_fs_change: toBool(src.watch_fs_change, DEFAULT_CONFIG.watch_fs_change),
    cms_domain: toStr(src.cms_domain, DEFAULT_CONFIG.cms_domain),
    cms_api_token: toStr(src.cms_api_token, DEFAULT_CONFIG.cms_api_token),
    cms_notify_type: toStr(src.cms_notify_type, DEFAULT_CONFIG.cms_notify_type) || 'auto_organize',
  }
}

export const FIELD_LABELS: Record<ConfigKey, string> = {
  enabled: '启用插件',
  send_notify: '发送MP通知',
  test_connection: '保存后测试连接',
  trigger_now: '保存后立即触发CMS',
  cd2_host: 'CloudDrive2 地址',
  cd2_port: '端口',
  cd2_api_token: 'API 令牌',
  cd2_username: '用户名',
  cd2_password: '密码',
  auto_upload_enabled: '自动触发上传',
  copy_conflict_policy: '冲突策略',
  upload_extensions: '后缀白名单',
  upload_mappings: '路径映射规则',
  delay_upload_enabled: '启用延迟上传',
  delay_upload_mode: '延迟对象',
  delay_upload_minutes: '延迟分钟',
  delay_fresh_hours: '新发布阈值',
  delay_when_no_pubdate: '无发布时间仍延迟',
  emby_check_enabled: '洗版去重检查',
  emby_skip_equal: '同级版本跳过',
  emby_host: 'Emby 地址',
  emby_api_key: 'Emby API Key',
  emby_cloud_dirs: 'Cloud 路径前缀',
  preferred_teams: '优质制作组',
  watch_dirs: '监控目标目录',
  debounce_seconds: '单集防抖',
  multi_debounce_seconds: '多集防抖',
  poll_interval: '轮询间隔',
  only_backup: '仅备份任务',
  watch_fs_change: '捕获秒传事件',
  cms_domain: 'CMS 地址',
  cms_api_token: 'CMS API Token',
  cms_notify_type: 'CMS 触发类型',
}

export async function loadSummary(api?: PluginApi): Promise<SummaryPayload | null> {
  if (!api) return null
  try {
    const res = await api.get<ApiResponse<SummaryPayload>>('plugin/CD2UploadNotify/summary')
    if (!res?.success || !res.data) return null
    return res.data
  } catch {
    return null
  }
}
