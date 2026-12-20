<script setup lang="ts">
import { computed, onMounted, ref, watch } from 'vue'

import logoUrl from '../assets/logo.png'
import {
  DEFAULT_PREFERRED_TEAMS,
  DEFAULT_UPLOAD_EXTENSIONS,
  DEFAULT_UPLOAD_MAPPINGS,
  FIELD_LABELS,
  GROUPS,
  loadSummary,
  normalizeConfig,
  type ConfigKey,
  type GroupKey,
  type PluginApi,
  type PluginConfig,
  type SummaryPayload,
} from '../config/schema'

const props = defineProps<{
  initialConfig?: unknown
  api?: PluginApi
}>()

const emit = defineEmits<{
  save: [PluginConfig]
  close: []
  switch: []
  layout: [{ maxWidth: string }]
}>()

emit('layout', { maxWidth: '68rem' })

const REPO_URL = 'https://github.com/gctts/MoviePilot-Plugins'

const baseline = ref<PluginConfig>(normalizeConfig(props.initialConfig))
const draft = ref<PluginConfig>(normalizeConfig(props.initialConfig))
const activeGroup = ref<GroupKey>('global')
const summary = ref<SummaryPayload | null>(null)
const showCd2Token = ref(false)
const showCd2Pwd = ref(false)
const showEmbyKey = ref(false)
const showCmsToken = ref(false)

watch(
  () => props.initialConfig,
  val => {
    baseline.value = normalizeConfig(val)
    draft.value = normalizeConfig(val)
  },
)

const currentGroup = computed(() => GROUPS.find(g => g.key === activeGroup.value) ?? GROUPS[0])

const changedKeys = computed<ConfigKey[]>(() => {
  const keys = Object.keys(draft.value) as ConfigKey[]
  return keys.filter(k => draft.value[k] !== baseline.value[k])
})

const hasTypoP4 = computed(() => {
  const exts = (draft.value.upload_extensions || '')
    .toLowerCase()
    .split(/[,;\s\n]+/)
    .map(s => s.replace(/^\./, '').trim())
    .filter(Boolean)
  return exts.includes('p4') && !exts.includes('mp4')
})

const enabledCapabilities = computed(() => {
  let count = 0
  if (draft.value.enabled) count += 1
  if (draft.value.auto_upload_enabled) count += 1
  if (draft.value.delay_upload_enabled) count += 1
  if (draft.value.emby_check_enabled) count += 1
  if (draft.value.cms_domain && draft.value.cms_api_token) count += 1
  return count
})

const delayModeItems = [
  { title: '仅新发布全集包（推荐）', value: 'fresh_full_pack' },
  { title: '所有全集包', value: 'all_full_pack' },
  { title: '所有新发布资源（含电影单集）', value: 'fresh_all' },
]

const delayModeShort = computed(() => {
  if (!draft.value.delay_upload_enabled) return '未启用'
  const m = draft.value.delay_upload_minutes
  if (draft.value.delay_upload_mode === 'all_full_pack') return `全集延迟 ${m} 分钟`
  if (draft.value.delay_upload_mode === 'fresh_all') return `新资源延迟 ${m} 分钟`
  return `≤${draft.value.delay_fresh_hours}h 延迟 ${m} 分钟`
})

const conflictItems = [
  { title: '跳过 (Skip)', value: 'skip' },
  { title: '覆盖 (Overwrite)', value: 'overwrite' },
  { title: '重命名 (Rename)', value: 'rename' },
]

const notifyTypeItems = [
  { title: '自动整理 + 增量同步', value: 'auto_organize' },
  { title: '仅增量同步', value: 'incremental' },
]

const extPreset = () => {
  draft.value.upload_extensions = DEFAULT_UPLOAD_EXTENSIONS
}

const teamPreset = () => {
  draft.value.preferred_teams = DEFAULT_PREFERRED_TEAMS
}

const handleSave = () => {
  const payload: PluginConfig = {
    ...draft.value,
    delay_upload_minutes: Math.min(1440, Math.max(1, Number(draft.value.delay_upload_minutes) || 60)),
    delay_fresh_hours: Math.min(168, Math.max(1, Number(draft.value.delay_fresh_hours) || 6)),
    debounce_seconds: Math.min(1800, Math.max(1, Number(draft.value.debounce_seconds) || 10)),
    multi_debounce_seconds: Math.min(3600, Math.max(1, Number(draft.value.multi_debounce_seconds) || 120)),
    poll_interval: Math.min(300, Math.max(1, Number(draft.value.poll_interval) || 3)),
  }
  emit('save', payload)
}

onMounted(async () => {
  summary.value = await loadSummary(props.api)
})
</script>

<template>
  <div class="cd2u-shell">
    <!-- 顶部栏 -->
    <header class="cd2u-header">
      <div class="cd2u-brand">
        <img :src="logoUrl" alt="洗版上传云盘" class="cd2u-logo" />
        <div class="cd2u-brand-meta">
          <div class="cd2u-breadcrumb">MoviePilot › 插件</div>
          <div class="cd2u-title-row">
            <span class="cd2u-title">洗版上传云盘</span>
            <span class="cd2u-badge">v1.6.2</span>
          </div>
        </div>
      </div>

      <div class="cd2u-header-actions">
        <v-btn variant="tonal" color="primary" size="small" prepend-icon="mdi-database-eye-outline" @click="emit('switch')">
          查看数据
        </v-btn>
        <v-btn
          variant="elevated"
          color="primary"
          size="small"
          prepend-icon="mdi-content-save-outline"
          @click="handleSave"
        >
          保存修改
          <span v-if="changedKeys.length > 0" class="cd2u-dot-count">{{ changedKeys.length }}</span>
        </v-btn>
        <v-btn variant="outlined" size="small" prepend-icon="mdi-close" @click="emit('close')">
          关闭
        </v-btn>
      </div>
    </header>

    <!-- 移动端横向分组切换 -->
    <nav class="cd2u-mobile-tabs">
      <button
        v-for="g in GROUPS"
        :key="g.key"
        type="button"
        class="cd2u-mobile-tab"
        :class="{ active: activeGroup === g.key }"
        @click="activeGroup = g.key"
      >
        <v-icon :icon="g.icon" size="16" class="mr-1" />
        {{ g.title }}
      </button>
    </nav>

    <!-- 三栏主体 -->
    <div class="cd2u-body">
      <!-- 左侧导航栏 -->
      <aside class="cd2u-nav">
        <div class="cd2u-nav-label">插件设置</div>
        <button
          v-for="g in GROUPS"
          :key="g.key"
          type="button"
          class="cd2u-nav-item"
          :class="{ active: activeGroup === g.key }"
          @click="activeGroup = g.key"
        >
          <v-icon :icon="g.icon" size="18" class="cd2u-nav-icon" />
          <span>{{ g.title }}</span>
        </button>

        <div class="cd2u-about-card">
          <div class="cd2u-about-title">关于插件</div>
          <div class="cd2u-about-desc">
            MP 硬链接后按 Emby Cloud 洗版去重投递 CloudDrive2，区分秒传与流量上传并通知 CMS。
          </div>
          <a :href="REPO_URL" target="_blank" rel="noopener" class="cd2u-about-link">
            查看仓库 <v-icon icon="mdi-open-in-new" size="13" />
          </a>
        </div>
      </aside>

      <!-- 中间配置面板 -->
      <main class="cd2u-main">
        <div class="cd2u-section-head">
          <div class="cd2u-section-title">
            <v-icon :icon="currentGroup.icon" color="primary" size="20" class="mr-2" />
            <span>{{ currentGroup.title }}</span>
          </div>
          <div class="cd2u-section-sub">{{ currentGroup.subtitle }}</div>
        </div>

        <v-alert v-if="hasTypoP4" type="warning" variant="tonal" density="compact" class="mb-4">
          检测到后缀白名单包含 <code>p4</code> 且缺少 <code>mp4</code>，可能导致 MP4 视频被跳过，请检查「自动上传」设置。
        </v-alert>

        <!-- 1. 全局运行 -->
        <template v-if="activeGroup === 'global'">
          <section class="cd2u-card">
            <div class="cd2u-card-title">1. 运行状态</div>
            <div class="cd2u-row">
              <div class="cd2u-row-info">
                <div class="cd2u-row-label">启用插件</div>
                <div class="cd2u-row-desc">开启后监听 MP 整理事件与 CloudDrive2 上传状态</div>
              </div>
              <v-switch v-model="draft.enabled" color="primary" hide-details density="compact" />
            </div>
            <div class="cd2u-divider" />
            <div class="cd2u-row">
              <div class="cd2u-row-info">
                <div class="cd2u-row-label">发送 MP 通知</div>
                <div class="cd2u-row-desc">在通知 CMS 整理/同步时同步推送 MoviePilot 系统消息</div>
              </div>
              <v-switch v-model="draft.send_notify" color="primary" hide-details density="compact" />
            </div>
          </section>

          <section class="cd2u-card">
            <div class="cd2u-card-title">2. 一次性动作（保存后自动复位）</div>
            <div class="cd2u-row">
              <div class="cd2u-row-info">
                <div class="cd2u-row-label">保存后测试连接</div>
                <div class="cd2u-row-desc">校验 CloudDrive2 连通性、队列查询及实时推送权限</div>
              </div>
              <v-switch v-model="draft.test_connection" color="primary" hide-details density="compact" />
            </div>
            <div class="cd2u-divider" />
            <div class="cd2u-row">
              <div class="cd2u-row-info">
                <div class="cd2u-row-label">保存后立即触发 CMS</div>
                <div class="cd2u-row-desc">立刻调用一次 CMS 接口测试增量同步/自动整理链路</div>
              </div>
              <v-switch v-model="draft.trigger_now" color="primary" hide-details density="compact" />
            </div>
          </section>
        </template>

        <!-- 2. CloudDrive2 -->
        <template v-else-if="activeGroup === 'cd2'">
          <section class="cd2u-card">
            <div class="cd2u-card-title">1. 连接地址</div>
            <div class="cd2u-row">
              <div class="cd2u-row-info">
                <div class="cd2u-row-label">CloudDrive2 地址</div>
                <div class="cd2u-row-desc">内网 IP 或容器地址，不含协议头</div>
              </div>
              <v-text-field
                v-model="draft.cd2_host"
                variant="outlined"
                density="compact"
                hide-details
                placeholder="10.10.10.40"
                class="cd2u-input"
              />
            </div>
            <div class="cd2u-divider" />
            <div class="cd2u-row">
              <div class="cd2u-row-info">
                <div class="cd2u-row-label">gRPC 端口</div>
                <div class="cd2u-row-desc">默认 19798</div>
              </div>
              <v-text-field
                v-model="draft.cd2_port"
                variant="outlined"
                density="compact"
                hide-details
                placeholder="19798"
                class="cd2u-input-sm"
              />
            </div>
          </section>

          <section class="cd2u-card">
            <div class="cd2u-card-title">2. 认证方式（推荐本地 API 令牌）</div>
            <div class="cd2u-row">
              <div class="cd2u-row-info">
                <div class="cd2u-row-label">API 令牌</div>
                <div class="cd2u-row-desc">纯内网离线鉴权，不依赖公网验证；需开启读/写/复制/传输任务/推送权限</div>
              </div>
              <v-text-field
                v-model="draft.cd2_api_token"
                :type="showCd2Token ? 'text' : 'password'"
                :append-inner-icon="showCd2Token ? 'mdi-eye-off-outline' : 'mdi-eye-outline'"
                variant="outlined"
                density="compact"
                hide-details
                class="cd2u-input-lg"
                @click:append-inner="showCd2Token = !showCd2Token"
              />
            </div>
            <div class="cd2u-divider" />
            <div class="cd2u-row">
              <div class="cd2u-row-info">
                <div class="cd2u-row-label">用户名（兜底可选）</div>
                <div class="cd2u-row-desc">仅未填写 API 令牌时使用</div>
              </div>
              <v-text-field
                v-model="draft.cd2_username"
                variant="outlined"
                density="compact"
                hide-details
                placeholder="可选"
                class="cd2u-input"
              />
            </div>
            <div class="cd2u-divider" />
            <div class="cd2u-row">
              <div class="cd2u-row-info">
                <div class="cd2u-row-label">密码（兜底可选）</div>
                <div class="cd2u-row-desc">仅未填写 API 令牌时使用</div>
              </div>
              <v-text-field
                v-model="draft.cd2_password"
                :type="showCd2Pwd ? 'text' : 'password'"
                :append-inner-icon="showCd2Pwd ? 'mdi-eye-off-outline' : 'mdi-eye-outline'"
                variant="outlined"
                density="compact"
                hide-details
                placeholder="可选"
                class="cd2u-input"
                @click:append-inner="showCd2Pwd = !showCd2Pwd"
              />
            </div>
          </section>
        </template>

        <!-- 3. 自动上传 -->
        <template v-else-if="activeGroup === 'upload'">
          <section class="cd2u-card">
            <div class="cd2u-card-title">1. 上传行为</div>
            <div class="cd2u-row">
              <div class="cd2u-row-info">
                <div class="cd2u-row-label">整理硬链接后自动上传</div>
                <div class="cd2u-row-desc">监听 MP TransferComplete，调用 CD2 原生 CopyFile（优先秒传，失败走流量）</div>
              </div>
              <v-switch v-model="draft.auto_upload_enabled" color="primary" hide-details density="compact" />
            </div>
            <div class="cd2u-divider" />
            <div class="cd2u-row">
              <div class="cd2u-row-info">
                <div class="cd2u-row-label">重名冲突策略</div>
                <div class="cd2u-row-desc">目标目录已存在同名文件时的处理方式</div>
              </div>
              <v-select
                v-model="draft.copy_conflict_policy"
                :items="conflictItems"
                variant="outlined"
                density="compact"
                hide-details
                class="cd2u-input"
              />
            </div>
          </section>

          <section class="cd2u-card">
            <div class="cd2u-card-title">2. 文件过滤与路径映射</div>
            <div class="cd2u-block">
              <div class="cd2u-block-head">
                <div>
                  <div class="cd2u-row-label">后缀白名单（自动硬拦截 BDMV / CERTIFICATE / VIDEO_TS 原盘目录）</div>
                  <div class="cd2u-row-desc">逗号分隔；单文件 .iso 与独立 .ts 正常放行</div>
                </div>
                <v-btn size="x-small" variant="text" color="primary" @click="extPreset">恢复默认</v-btn>
              </div>
              <v-text-field
                v-model="draft.upload_extensions"
                variant="outlined"
                density="compact"
                hide-details
                :placeholder="DEFAULT_UPLOAD_EXTENSIONS"
                class="mt-2"
              />
            </div>
            <div class="cd2u-divider" />
            <div class="cd2u-block">
              <div class="cd2u-row-label">路径映射规则（每行一条）</div>
              <div class="cd2u-row-desc mb-2">格式：<code>MP本地路径|CD2源路径|CD2目标目录</code>，自动保留相对子目录结构</div>
              <v-textarea
                v-model="draft.upload_mappings"
                variant="outlined"
                density="compact"
                rows="3"
                hide-details
                :placeholder="DEFAULT_UPLOAD_MAPPINGS"
              />
            </div>
          </section>
        </template>

        <!-- 4. 延迟上传 -->
        <template v-else-if="activeGroup === 'delay'">
          <section class="cd2u-card">
            <div class="cd2u-card-title">1. 延迟秒传策略</div>
            <div class="cd2u-row">
              <div class="cd2u-row-info">
                <div class="cd2u-row-label">启用延迟上传</div>
                <div class="cd2u-row-desc">替代 MP 延迟下载：本地立即入库观看，云盘延后投递等别人先传完命中秒传</div>
              </div>
              <v-switch v-model="draft.delay_upload_enabled" color="primary" hide-details density="compact" />
            </div>
            <div class="cd2u-divider" />
            <div class="cd2u-row">
              <div class="cd2u-row-info">
                <div class="cd2u-row-label">延迟对象</div>
                <div class="cd2u-row-desc">已精确排除连载「第13-14集 / 更新至14集」误判，不会耽误追更</div>
              </div>
              <v-select
                v-model="draft.delay_upload_mode"
                :items="delayModeItems"
                variant="outlined"
                density="compact"
                hide-details
                class="cd2u-input-lg"
              />
            </div>
            <div class="cd2u-divider" />
            <div class="cd2u-row">
              <div class="cd2u-row-info">
                <div class="cd2u-row-label">延迟分钟数</div>
                <div class="cd2u-row-desc">入库后等待多少分钟再投递 CD2（推荐 60 分钟）</div>
              </div>
              <v-text-field
                v-model.number="draft.delay_upload_minutes"
                type="number"
                variant="outlined"
                density="compact"
                hide-details
                suffix="分钟"
                class="cd2u-input-sm"
              />
            </div>
            <div class="cd2u-divider" />
            <div class="cd2u-row">
              <div class="cd2u-row-info">
                <div class="cd2u-row-label">新发布阈值</div>
                <div class="cd2u-row-desc">仅发布时间距今 ≤ 该小时数的资源才延迟；老资源直接立刻上传</div>
              </div>
              <v-text-field
                v-model.number="draft.delay_fresh_hours"
                type="number"
                variant="outlined"
                density="compact"
                hide-details
                suffix="小时"
                class="cd2u-input-sm"
              />
            </div>
            <div class="cd2u-divider" />
            <div class="cd2u-row">
              <div class="cd2u-row-info">
                <div class="cd2u-row-label">无发布时间仍延迟</div>
                <div class="cd2u-row-desc">少数站点未返回 pubdate 时，保守先延迟等待以防误耗上传流量</div>
              </div>
              <v-switch v-model="draft.delay_when_no_pubdate" color="primary" hide-details density="compact" />
            </div>
          </section>

          <v-alert type="info" variant="tonal" density="compact">
            延迟队列会自动持久化，重启 MoviePilot 容器不会丢任务；到期投递前会<strong>重新执行 Emby Cloud 洗版去重</strong>，等待期间若已手动转存则自动跳过。
          </v-alert>
        </template>

        <!-- 5. Emby 洗版 -->
        <template v-else-if="activeGroup === 'emby'">
          <section class="cd2u-card">
            <div class="cd2u-card-title">1. 洗版去重规则（对齐 CMS tidy.yaml）</div>
            <div class="cd2u-row">
              <div class="cd2u-row-info">
                <div class="cd2u-row-label">上传前检查 Emby Cloud 库</div>
                <div class="cd2u-row-desc">按 4K Remux › BluRay › WEB-DL、DV › HDR › SDR 判定，避免低配覆盖高配</div>
              </div>
              <v-switch v-model="draft.emby_check_enabled" color="primary" hide-details density="compact" />
            </div>
            <div class="cd2u-divider" />
            <div class="cd2u-row">
              <div class="cd2u-row-info">
                <div class="cd2u-row-label">同级版本跳过上传</div>
                <div class="cd2u-row-desc">Cloud 已有同等规格与同档制作组时直接跳过</div>
              </div>
              <v-switch v-model="draft.emby_skip_equal" color="primary" hide-details density="compact" />
            </div>
          </section>

          <section class="cd2u-card">
            <div class="cd2u-card-title">2. Emby 连接与白名单</div>
            <div class="cd2u-row">
              <div class="cd2u-row-info">
                <div class="cd2u-row-label">Emby 地址</div>
                <div class="cd2u-row-desc">包含 http:// 与端口</div>
              </div>
              <v-text-field
                v-model="draft.emby_host"
                variant="outlined"
                density="compact"
                hide-details
                placeholder="http://10.10.10.40:8096"
                class="cd2u-input-lg"
              />
            </div>
            <div class="cd2u-divider" />
            <div class="cd2u-row">
              <div class="cd2u-row-info">
                <div class="cd2u-row-label">Emby API Key</div>
                <div class="cd2u-row-desc">仅用于只读查询 Cloud 媒体库版本</div>
              </div>
              <v-text-field
                v-model="draft.emby_api_key"
                :type="showEmbyKey ? 'text' : 'password'"
                :append-inner-icon="showEmbyKey ? 'mdi-eye-off-outline' : 'mdi-eye-outline'"
                variant="outlined"
                density="compact"
                hide-details
                class="cd2u-input-lg"
                @click:append-inner="showEmbyKey = !showEmbyKey"
              />
            </div>
            <div class="cd2u-divider" />
            <div class="cd2u-row">
              <div class="cd2u-row-info">
                <div class="cd2u-row-label">Cloud 库路径前缀</div>
                <div class="cd2u-row-desc">只比对该前缀下的库，自动排除 Local 库</div>
              </div>
              <v-text-field
                v-model="draft.emby_cloud_dirs"
                variant="outlined"
                density="compact"
                hide-details
                placeholder="/Cloud"
                class="cd2u-input"
              />
            </div>
            <div class="cd2u-divider" />
            <div class="cd2u-block">
              <div class="cd2u-block-head">
                <div>
                  <div class="cd2u-row-label">优质制作组白名单</div>
                  <div class="cd2u-row-desc">同规格内命中的制作组优先加分</div>
                </div>
                <v-btn size="x-small" variant="text" color="primary" @click="teamPreset">恢复默认</v-btn>
              </div>
              <v-textarea
                v-model="draft.preferred_teams"
                variant="outlined"
                density="compact"
                rows="3"
                hide-details
                class="mt-2"
              />
            </div>
          </section>
        </template>

        <!-- 6. 监控与 CMS -->
        <template v-else-if="activeGroup === 'cms'">
          <section class="cd2u-card">
            <div class="cd2u-card-title">1. 上传监控与静默防抖</div>
            <div class="cd2u-block">
              <div class="cd2u-row-label">监控目标目录（每行一个）</div>
              <div class="cd2u-row-desc mb-2">仅当上传落入这些目录时触发 CMS；需与「自动上传」目标目录保持一致</div>
              <v-textarea
                v-model="draft.watch_dirs"
                variant="outlined"
                density="compact"
                rows="2"
                hide-details
                placeholder="/459T/Cloud-Media-SynC/转存文件夹"
              />
            </div>
            <div class="cd2u-divider" />
            <div class="cd2u-row">
              <div class="cd2u-row-info">
                <div class="cd2u-row-label">电影 / 单集防抖</div>
                <div class="cd2u-row-desc">上传完成后静默多久触发 CMS</div>
              </div>
              <v-text-field
                v-model.number="draft.debounce_seconds"
                type="number"
                variant="outlined"
                density="compact"
                hide-details
                suffix="秒"
                class="cd2u-input-sm"
              />
            </div>
            <div class="cd2u-divider" />
            <div class="cd2u-row">
              <div class="cd2u-row-info">
                <div class="cd2u-row-label">多集 / 整季防抖</div>
                <div class="cd2u-row-desc">批量上传时延长静默窗口，防止中途反复触发 CMS</div>
              </div>
              <v-text-field
                v-model.number="draft.multi_debounce_seconds"
                type="number"
                variant="outlined"
                density="compact"
                hide-details
                suffix="秒"
                class="cd2u-input-sm"
              />
            </div>
            <div class="cd2u-divider" />
            <div class="cd2u-row">
              <div class="cd2u-row-info">
                <div class="cd2u-row-label">降级轮询间隔</div>
                <div class="cd2u-row-desc">无推送权限时自动降级轮询的周期</div>
              </div>
              <v-text-field
                v-model.number="draft.poll_interval"
                type="number"
                variant="outlined"
                density="compact"
                hide-details
                suffix="秒"
                class="cd2u-input-sm"
              />
            </div>
            <div class="cd2u-divider" />
            <div class="cd2u-row">
              <div class="cd2u-row-info">
                <div class="cd2u-row-label">捕获目录秒传事件</div>
                <div class="cd2u-row-desc">监听 FileSystemChange 防止极速秒传绕过任务列表漏检</div>
              </div>
              <v-switch v-model="draft.watch_fs_change" color="primary" hide-details density="compact" />
            </div>
            <div class="cd2u-divider" />
            <div class="cd2u-row">
              <div class="cd2u-row-info">
                <div class="cd2u-row-label">仅监听备份任务</div>
                <div class="cd2u-row-desc">关闭后同时监听 CopyFile 自动上传任务（推荐保持关闭）</div>
              </div>
              <v-switch v-model="draft.only_backup" color="primary" hide-details density="compact" />
            </div>
          </section>

          <section class="cd2u-card">
            <div class="cd2u-card-title">2. CMS 通知接口</div>
            <div class="cd2u-row">
              <div class="cd2u-row-info">
                <div class="cd2u-row-label">CMS 地址</div>
                <div class="cd2u-row-desc">Cloud-Media-Sync 容器访问地址</div>
              </div>
              <v-text-field
                v-model="draft.cms_domain"
                variant="outlined"
                density="compact"
                hide-details
                placeholder="http://10.10.10.40:9526"
                class="cd2u-input-lg"
              />
            </div>
            <div class="cd2u-divider" />
            <div class="cd2u-row">
              <div class="cd2u-row-info">
                <div class="cd2u-row-label">CMS API Token</div>
                <div class="cd2u-row-desc">用于调用 <code>/api/sync/lift_by_token</code></div>
              </div>
              <v-text-field
                v-model="draft.cms_api_token"
                :type="showCmsToken ? 'text' : 'password'"
                :append-inner-icon="showCmsToken ? 'mdi-eye-off-outline' : 'mdi-eye-outline'"
                variant="outlined"
                density="compact"
                hide-details
                class="cd2u-input"
                @click:append-inner="showCmsToken = !showCmsToken"
              />
            </div>
            <div class="cd2u-divider" />
            <div class="cd2u-row">
              <div class="cd2u-row-info">
                <div class="cd2u-row-label">触发动作类型</div>
                <div class="cd2u-row-desc">上传到转存文件夹时推荐「自动整理 + 增量同步」</div>
              </div>
              <v-select
                v-model="draft.cms_notify_type"
                :items="notifyTypeItems"
                variant="outlined"
                density="compact"
                hide-details
                class="cd2u-input-lg"
              />
            </div>
          </section>
        </template>
      </main>

      <!-- 右侧状态概览栏 -->
      <aside class="cd2u-summary">
        <div class="cd2u-summary-card">
          <div class="cd2u-summary-head">
            <v-icon icon="mdi-clock-outline" color="primary" size="18" class="mr-2" />
            <span>运行节奏</span>
          </div>
          <div class="cd2u-kv">
            <span>单集防抖</span>
            <strong>{{ draft.debounce_seconds }} 秒</strong>
          </div>
          <div class="cd2u-kv">
            <span>多集防抖</span>
            <strong>{{ draft.multi_debounce_seconds }} 秒</strong>
          </div>
          <div class="cd2u-kv">
            <span>延迟上传</span>
            <strong>{{ delayModeShort }}</strong>
          </div>
          <div class="cd2u-kv">
            <span>洗版去重</span>
            <strong>{{ draft.emby_check_enabled ? '已开启' : '未开启' }}</strong>
          </div>

          <div class="cd2u-summary-head mt-5">
            <v-icon icon="mdi-chart-box-outline" color="primary" size="18" class="mr-2" />
            <span>运行概况</span>
          </div>
          <div class="cd2u-kv">
            <span>监控模式</span>
            <strong>{{ summary?.mode || '未读取' }}</strong>
          </div>
          <div class="cd2u-kv">
            <span>活跃上传</span>
            <strong>{{ summary?.active_count ?? 0 }}</strong>
          </div>
          <div class="cd2u-kv">
            <span>延迟待投递</span>
            <strong>{{ summary?.delayed_count ?? 0 }}</strong>
          </div>
          <div class="cd2u-kv">
            <span>已启用能力</span>
            <strong>{{ enabledCapabilities }} / 5</strong>
          </div>

          <template v-if="changedKeys.length > 0">
            <div class="cd2u-summary-head mt-5">
              <v-icon icon="mdi-pencil-outline" color="warning" size="18" class="mr-2" />
              <span>未保存变更 ({{ changedKeys.length }})</span>
            </div>
            <div class="cd2u-changes">
              <span v-for="k in changedKeys.slice(0, 6)" :key="k" class="cd2u-chip">
                {{ FIELD_LABELS[k] }}
              </span>
              <span v-if="changedKeys.length > 6" class="cd2u-chip">
                +{{ changedKeys.length - 6 }}
              </span>
            </div>
          </template>
        </div>
      </aside>
    </div>
  </div>
</template>

<style scoped>
.cd2u-shell {
  display: flex;
  flex-direction: column;
  min-height: 76vh;
  max-height: 86vh;
  background: rgb(var(--v-theme-surface));
  color: rgb(var(--v-theme-on-surface));
  font-size: 14px;
  overflow: hidden;
}

.cd2u-header {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  padding: 14px 20px;
  border-bottom: 1px solid rgba(var(--v-border-color), var(--v-border-opacity));
  flex-shrink: 0;
  flex-wrap: wrap;
}

.cd2u-brand {
  display: flex;
  align-items: center;
  gap: 12px;
}

.cd2u-logo {
  width: 38px;
  height: 38px;
  border-radius: 10px;
  object-fit: cover;
  box-shadow: 0 2px 8px rgba(0, 0, 0, 0.08);
}

.cd2u-breadcrumb {
  font-size: 11px;
  opacity: 0.6;
  line-height: 1.2;
}

.cd2u-title-row {
  display: flex;
  align-items: center;
  gap: 8px;
  margin-top: 2px;
}

.cd2u-title {
  font-size: 17px;
  font-weight: 700;
  line-height: 1.2;
}

.cd2u-badge {
  font-size: 11px;
  font-weight: 600;
  padding: 2px 8px;
  border-radius: 999px;
  background: rgba(var(--v-theme-primary), 0.12);
  color: rgb(var(--v-theme-primary));
}

.cd2u-header-actions {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
}

.cd2u-dot-count {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  min-width: 18px;
  height: 18px;
  margin-left: 6px;
  padding: 0 5px;
  font-size: 11px;
  border-radius: 999px;
  background: rgba(255, 255, 255, 0.25);
}

.cd2u-mobile-tabs {
  display: none;
  gap: 6px;
  padding: 8px 14px;
  overflow-x: auto;
  border-bottom: 1px solid rgba(var(--v-border-color), var(--v-border-opacity));
  flex-shrink: 0;
}

.cd2u-mobile-tab {
  display: inline-flex;
  align-items: center;
  white-space: nowrap;
  padding: 6px 12px;
  border-radius: 999px;
  border: 1px solid rgba(var(--v-border-color), var(--v-border-opacity));
  background: transparent;
  color: inherit;
  font-size: 13px;
  cursor: pointer;
}

.cd2u-mobile-tab.active {
  background: rgba(var(--v-theme-primary), 0.14);
  border-color: rgba(var(--v-theme-primary), 0.35);
  color: rgb(var(--v-theme-primary));
  font-weight: 600;
}

.cd2u-body {
  display: grid;
  grid-template-columns: 196px minmax(0, 1fr) 232px;
  gap: 0;
  flex: 1;
  min-height: 0;
  overflow: hidden;
}

.cd2u-nav {
  display: flex;
  flex-direction: column;
  padding: 16px 12px;
  border-right: 1px solid rgba(var(--v-border-color), var(--v-border-opacity));
  overflow-y: auto;
}

.cd2u-nav-label {
  font-size: 11px;
  font-weight: 600;
  opacity: 0.55;
  padding: 0 10px 8px;
}

.cd2u-nav-item {
  display: flex;
  align-items: center;
  gap: 10px;
  width: 100%;
  padding: 10px 12px;
  margin-bottom: 4px;
  border-radius: 10px;
  border: none;
  background: transparent;
  color: inherit;
  font-size: 13.5px;
  font-weight: 500;
  text-align: left;
  cursor: pointer;
  transition: background 0.15s ease, color 0.15s ease;
}

.cd2u-nav-item:hover {
  background: rgba(var(--v-theme-on-surface), 0.05);
}

.cd2u-nav-item.active {
  background: rgba(var(--v-theme-primary), 0.14);
  color: rgb(var(--v-theme-primary));
  font-weight: 600;
}

.cd2u-nav-icon {
  opacity: 0.85;
}

.cd2u-about-card {
  margin-top: auto;
  padding: 12px;
  border-radius: 12px;
  border: 1px solid rgba(var(--v-border-color), var(--v-border-opacity));
  background: rgba(var(--v-theme-on-surface), 0.02);
}

.cd2u-about-title {
  font-size: 12px;
  font-weight: 600;
  margin-bottom: 6px;
}

.cd2u-about-desc {
  font-size: 11.5px;
  line-height: 1.5;
  opacity: 0.68;
  margin-bottom: 8px;
}

.cd2u-about-link {
  display: inline-flex;
  align-items: center;
  gap: 4px;
  font-size: 12px;
  font-weight: 500;
  color: rgb(var(--v-theme-primary));
  text-decoration: none;
}

.cd2u-main {
  padding: 20px 24px;
  overflow-y: auto;
  min-width: 0;
}

.cd2u-section-head {
  margin-bottom: 16px;
}

.cd2u-section-title {
  display: flex;
  align-items: center;
  font-size: 17px;
  font-weight: 700;
}

.cd2u-section-sub {
  font-size: 12.5px;
  opacity: 0.65;
  margin-top: 3px;
  margin-left: 28px;
}

.cd2u-card {
  border: 1px solid rgba(var(--v-border-color), var(--v-border-opacity));
  border-radius: 14px;
  padding: 14px 18px;
  margin-bottom: 16px;
  background: rgb(var(--v-theme-surface));
}

.cd2u-card-title {
  font-size: 14px;
  font-weight: 700;
  margin-bottom: 12px;
}

.cd2u-row {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 16px;
  min-height: 46px;
  padding: 6px 0;
}

.cd2u-row-info {
  flex: 1;
  min-width: 0;
}

.cd2u-row-label {
  font-size: 13.5px;
  font-weight: 600;
  line-height: 1.35;
}

.cd2u-row-desc {
  font-size: 12px;
  opacity: 0.62;
  line-height: 1.45;
  margin-top: 2px;
}

.cd2u-block {
  padding: 6px 0;
}

.cd2u-block-head {
  display: flex;
  align-items: flex-start;
  justify-content: space-between;
  gap: 8px;
}

.cd2u-divider {
  height: 1px;
  background: rgba(var(--v-border-color), var(--v-border-opacity));
  opacity: 0.55;
  margin: 4px 0;
}

.cd2u-input {
  width: 210px;
  max-width: 100%;
  flex-shrink: 0;
}

.cd2u-input-lg {
  width: 255px;
  max-width: 100%;
  flex-shrink: 0;
}

.cd2u-input-sm {
  width: 140px;
  max-width: 100%;
  flex-shrink: 0;
}

.cd2u-summary {
  padding: 16px 14px;
  border-left: 1px solid rgba(var(--v-border-color), var(--v-border-opacity));
  overflow-y: auto;
}

.cd2u-summary-card {
  border: 1px solid rgba(var(--v-border-color), var(--v-border-opacity));
  border-radius: 14px;
  padding: 16px 14px;
  background: rgba(var(--v-theme-on-surface), 0.015);
}

.cd2u-summary-head {
  display: flex;
  align-items: center;
  font-size: 13.5px;
  font-weight: 700;
  margin-bottom: 10px;
}

.cd2u-kv {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  font-size: 12.5px;
  padding: 5px 0;
}

.cd2u-kv span {
  opacity: 0.68;
  white-space: nowrap;
}

.cd2u-kv strong {
  font-weight: 600;
  text-align: right;
  word-break: break-word;
}

.cd2u-changes {
  display: flex;
  flex-wrap: wrap;
  gap: 6px;
}

.cd2u-chip {
  font-size: 11px;
  padding: 2px 8px;
  border-radius: 999px;
  background: rgba(var(--v-theme-warning), 0.14);
  color: rgb(var(--v-theme-warning));
  font-weight: 500;
}

@media (max-width: 960px) {
  .cd2u-body {
    grid-template-columns: 1fr;
  }
  .cd2u-nav,
  .cd2u-summary {
    display: none;
  }
  .cd2u-mobile-tabs {
    display: flex;
  }
  .cd2u-row {
    flex-direction: column;
    align-items: stretch;
    gap: 8px;
  }
  .cd2u-input,
  .cd2u-input-lg,
  .cd2u-input-sm {
    width: 100%;
  }
}
</style>
