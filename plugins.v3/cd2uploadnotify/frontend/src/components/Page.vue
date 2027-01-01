<script setup lang="ts">
import { computed, onMounted, ref } from 'vue'

import logoUrl from '../assets/logo.png'
import type { ApiResponse, PluginApi, SummaryPayload } from '../config/schema'

interface DelayedJobItem {
  job_id: string
  source: string
  dest_dir: string
  due_at: string
  remaining_minutes: number
  delay_reason: string
  created_at: string
}

interface UploadHistoryItem {
  time: string
  finished_at?: string
  source: string
  dest_dir: string
  status: string
  success: boolean
  detail: string
}

interface CmsHistoryItem {
  time: string
  mode: string
  file_count: number
  sample: string
  success: boolean
  detail: string
}

interface DetailPayload {
  summary: SummaryPayload
  delayed_jobs: DelayedJobItem[]
  upload_history: UploadHistoryItem[]
  cms_history: CmsHistoryItem[]
  last_check?: { ok?: boolean; checked_at?: string; message?: string } | null
}

const props = defineProps<{
  api?: PluginApi
  show_switch?: boolean
}>()

const emit = defineEmits<{
  switch: []
  close: []
  layout: [{ maxWidth: string }]
}>()

emit('layout', { maxWidth: '68rem' })

const loading = ref(false)
const actionBusy = ref(false)
const activeLogTab = ref<'upload' | 'cms'>('upload')
const feedback = ref<{ type: 'success' | 'error'; text: string } | null>(null)
const detail = ref<DetailPayload | null>(null)

const summary = computed(() => detail.value?.summary ?? null)
const delayedJobs = computed(() => detail.value?.delayed_jobs ?? [])
const uploadHistory = computed(() => detail.value?.upload_history ?? [])
const cmsHistory = computed(() => detail.value?.cms_history ?? [])

const statusColor = (status: string, ok: boolean): string => {
  if (status === '秒传成功') return 'success'
  if (status === '流量上传') return 'info'
  if (status === '已跳过' || status === 'CD2跳过') return 'secondary'
  if (status === '上传失败' || status === '投递失败' || !ok) return 'error'
  return 'primary'
}

const splitPath = (raw: string): { name: string; dir: string } => {
  const s = String(raw || '').replace(/\\/g, '/').trim()
  if (!s) return { name: '-', dir: '' }
  const idx = s.lastIndexOf('/')
  if (idx === -1) return { name: s, dir: '' }
  return { name: s.slice(idx + 1) || s, dir: s.slice(0, idx) }
}

const formatDetail = (raw: string): string => {
  const s = String(raw || '').trim()
  if (!s) return '-'
  if (s.includes('_InactiveRpcError')) {
    const codeMatch = s.match(/status\s*=\s*StatusCode\.([A-Z_]+)/)
    const detailMatch = s.match(/details\s*=\s*"([^"]+)"/)
    if (codeMatch?.[1] === 'NOT_FOUND') {
      return 'CD2 未找到源文件（NOT_FOUND），可能缓存未刷新或文件已被替换/删除'
    }
    if (codeMatch && detailMatch) {
      return `CD2 RPC 错误（${codeMatch[1]}）：${detailMatch[1]}`
    }
    if (codeMatch) {
      return `CD2 RPC 错误（${codeMatch[1]}）`
    }
  }
  return s
}

const fetchDetail = async () => {
  if (!props.api) return
  loading.value = true
  try {
    const res = await props.api.get<ApiResponse<DetailPayload>>('plugin/CD2UploadNotify/detail')
    if (res?.success && res.data) {
      detail.value = res.data
    } else if (res?.message) {
      feedback.value = { type: 'error', text: res.message }
    }
  } catch {
    feedback.value = { type: 'error', text: '读取详情数据失败，请稍后重试' }
  } finally {
    loading.value = false
  }
}

const runDelayedAction = async (endpoint: 'flush_delayed' | 'cancel_delayed', jobId = '') => {
  if (!props.api?.post) return
  actionBusy.value = true
  feedback.value = null
  try {
    const res = await props.api.post<ApiResponse<unknown>>(`plugin/CD2UploadNotify/${endpoint}`, {
      job_id: jobId,
    })
    feedback.value = {
      type: res?.success ? 'success' : 'error',
      text: res?.message || (res?.success ? '操作成功' : '操作失败'),
    }
    await fetchDetail()
  } catch {
    feedback.value = { type: 'error', text: '请求失败，请检查插件运行状态' }
  } finally {
    actionBusy.value = false
  }
}

onMounted(() => {
  fetchDetail()
})
</script>

<template>
  <div class="cd2p-shell">
    <header class="cd2p-header">
      <div class="cd2p-brand">
        <img :src="logoUrl" alt="洗版上传云盘" class="cd2p-logo" />
        <div>
          <div class="cd2p-breadcrumb">MoviePilot › 插件 › 运行详情</div>
          <div class="cd2p-title-row">
            <span class="cd2p-title">洗版上传云盘</span>
            <span class="cd2p-badge">v1.6.5</span>
          </div>
        </div>
      </div>

      <div class="cd2p-actions">
        <v-btn
          variant="tonal"
          color="primary"
          size="small"
          prepend-icon="mdi-refresh"
          :loading="loading"
          @click="fetchDetail"
        >
          刷新
        </v-btn>
        <v-btn
          variant="tonal"
          size="small"
          prepend-icon="mdi-cog-outline"
          @click="emit('switch')"
        >
          插件配置
        </v-btn>
        <v-btn variant="outlined" size="small" prepend-icon="mdi-close" @click="emit('close')">
          关闭
        </v-btn>
      </div>
    </header>

    <main class="cd2p-main">
      <v-alert
        v-if="feedback"
        :type="feedback.type"
        variant="tonal"
        density="compact"
        closable
        class="mb-4"
        @click:close="feedback = null"
      >
        {{ feedback.text }}
      </v-alert>

      <!-- 顶部状态概览卡 -->
      <div class="cd2p-stats">
        <div class="cd2p-stat">
          <div class="cd2p-stat-label">监控模式</div>
          <div class="cd2p-stat-value">{{ summary?.mode || '读取中…' }}</div>
          <div class="cd2p-stat-sub">{{ summary?.auth_mode || '-' }}</div>
        </div>
        <div class="cd2p-stat">
          <div class="cd2p-stat-label">活跃上传任务</div>
          <div class="cd2p-stat-value">{{ summary?.active_count ?? 0 }}</div>
          <div class="cd2p-stat-sub">待通知文件 {{ summary?.pending_count ?? 0 }} 个</div>
        </div>
        <div class="cd2p-stat">
          <div class="cd2p-stat-label">延迟待投递</div>
          <div class="cd2p-stat-value">{{ summary?.delayed_count ?? 0 }}</div>
          <div class="cd2p-stat-sub">即时队列 {{ summary?.queue_size ?? 0 }} 个</div>
        </div>
        <div class="cd2p-stat">
          <div class="cd2p-stat-label">防抖与洗版</div>
          <div class="cd2p-stat-value">
            {{ summary?.debounce_seconds ?? 10 }}s / {{ summary?.multi_debounce_seconds ?? 120 }}s
          </div>
          <div class="cd2p-stat-sub">
            Emby 洗版去重：{{ summary?.emby_check_enabled ? '已开启' : '未开启' }}
          </div>
        </div>
      </div>

      <v-alert
        v-if="detail?.last_check?.message"
        :type="detail.last_check.ok ? 'success' : 'warning'"
        variant="tonal"
        density="compact"
        class="mb-4"
      >
        上次自检（{{ detail.last_check.checked_at || '-' }}）：{{ detail.last_check.message }}
      </v-alert>

      <!-- 延迟待投递队列 -->
      <section v-if="delayedJobs.length > 0" class="cd2p-card">
        <div class="cd2p-card-head">
          <div>
            <div class="cd2p-card-title">延迟待投递队列（{{ delayedJobs.length }}）</div>
            <div class="cd2p-card-sub">到期自动重跑 Emby 洗版去重，再提交至 CloudDrive2</div>
          </div>
          <div class="d-flex ga-2">
            <v-btn
              size="x-small"
              color="primary"
              variant="tonal"
              :disabled="actionBusy"
              @click="runDelayedAction('flush_delayed')"
            >
              全部立即投递
            </v-btn>
            <v-btn
              size="x-small"
              color="error"
              variant="text"
              :disabled="actionBusy"
              @click="runDelayedAction('cancel_delayed')"
            >
              全部取消
            </v-btn>
          </div>
        </div>
        <v-table density="compact" hover class="cd2p-table">
          <colgroup>
            <col style="width: 42%" />
            <col style="width: 22%" />
            <col style="width: 20%" />
            <col style="width: 16%" />
          </colgroup>
          <thead>
            <tr>
              <th>CD2 源文件</th>
              <th>延迟原因</th>
              <th class="text-no-wrap">预计投递时间</th>
              <th class="text-no-wrap">操作</th>
            </tr>
          </thead>
          <tbody>
            <tr v-for="item in delayedJobs" :key="item.job_id">
              <td class="cd2p-cell-path" :title="item.source">
                <div class="cd2p-file-name">{{ splitPath(item.source).name }}</div>
                <div v-if="splitPath(item.source).dir" class="cd2p-file-dir">
                  {{ splitPath(item.source).dir }}
                </div>
              </td>
              <td class="cd2p-cell-detail">{{ item.delay_reason }}</td>
              <td class="text-no-wrap">{{ item.due_at }}（剩 {{ item.remaining_minutes }} 分）</td>
              <td class="text-no-wrap">
                <v-btn
                  size="x-small"
                  color="primary"
                  variant="tonal"
                  class="mr-1"
                  :disabled="actionBusy"
                  @click="runDelayedAction('flush_delayed', item.job_id)"
                >
                  立即投递
                </v-btn>
                <v-btn
                  size="x-small"
                  color="error"
                  variant="text"
                  :disabled="actionBusy"
                  @click="runDelayedAction('cancel_delayed', item.job_id)"
                >
                  取消
                </v-btn>
              </td>
            </tr>
          </tbody>
        </v-table>
      </section>

      <!-- 插件上传日志 / CMS 通知日志 切换卡片 -->
      <section class="cd2p-card">
        <div class="cd2p-card-head">
          <div class="cd2p-tab-bar" role="tablist" aria-label="日志视图切换">
            <button
              type="button"
              role="tab"
              :aria-selected="activeLogTab === 'upload'"
              class="cd2p-tab-btn"
              :class="{ 'is-active': activeLogTab === 'upload' }"
              @click="activeLogTab = 'upload'"
            >
              <span>MP 自动投递与上传结果</span>
              <span class="cd2p-tab-count">{{ uploadHistory.length }}</span>
            </button>
            <button
              type="button"
              role="tab"
              :aria-selected="activeLogTab === 'cms'"
              class="cd2p-tab-btn"
              :class="{ 'is-active': activeLogTab === 'cms' }"
              @click="activeLogTab = 'cms'"
            >
              <span>CMS 通知日志</span>
              <span class="cd2p-tab-count">{{ cmsHistory.length }}</span>
            </button>
          </div>
          <div class="cd2p-card-sub">
            {{
              activeLogTab === 'upload'
                ? '自动回填秒传成功 / 流量上传 / 已跳过 / 上传失败'
                : '上传静默防抖完成后自动通知 CMS 执行整理与增量同步'
            }}
          </div>
        </div>

        <template v-if="activeLogTab === 'upload'">
          <v-table v-if="uploadHistory.length > 0" density="compact" hover class="cd2p-table">
            <colgroup>
              <col style="width: 148px" />
              <col style="width: 39%" />
              <col style="width: 88px" />
              <col />
            </colgroup>
            <thead>
              <tr>
                <th class="text-no-wrap">时间（投递 / 完成）</th>
                <th>CD2 源文件</th>
                <th class="text-no-wrap">结果</th>
                <th>详情</th>
              </tr>
            </thead>
            <tbody>
              <tr v-for="(item, idx) in uploadHistory" :key="idx">
                <td class="cd2p-cell-time">
                  <div>{{ item.time }}</div>
                  <div v-if="item.finished_at" class="cd2p-time-sub">
                    完成 {{ item.finished_at }}
                  </div>
                </td>
                <td class="cd2p-cell-path" :title="item.source">
                  <div class="cd2p-file-name">{{ splitPath(item.source).name }}</div>
                  <div v-if="splitPath(item.source).dir" class="cd2p-file-dir">
                    {{ splitPath(item.source).dir }}
                  </div>
                </td>
                <td class="cd2p-cell-status">
                  <v-chip
                    size="x-small"
                    variant="tonal"
                    :color="statusColor(item.status, item.success)"
                  >
                    {{ item.status || (item.success ? '成功' : '失败') }}
                  </v-chip>
                </td>
                <td class="cd2p-cell-detail" :title="item.detail">
                  {{ formatDetail(item.detail) }}
                </td>
              </tr>
            </tbody>
          </v-table>
          <div v-else class="cd2p-empty">暂无投递与上传记录</div>
        </template>

        <template v-else>
          <v-table v-if="cmsHistory.length > 0" density="compact" hover class="cd2p-table">
            <colgroup>
              <col style="width: 148px" />
              <col style="width: 82px" />
              <col style="width: 64px" />
              <col style="width: 36%" />
              <col style="width: 72px" />
              <col />
            </colgroup>
            <thead>
              <tr>
                <th class="text-no-wrap">时间</th>
                <th class="text-no-wrap">方式</th>
                <th class="text-no-wrap">文件数</th>
                <th>样例路径</th>
                <th class="text-no-wrap">结果</th>
                <th>详情</th>
              </tr>
            </thead>
            <tbody>
              <tr v-for="(item, idx) in cmsHistory" :key="idx">
                <td class="cd2p-cell-time">{{ item.time }}</td>
                <td class="text-no-wrap">{{ item.mode }}</td>
                <td class="text-no-wrap">{{ item.file_count }}</td>
                <td class="cd2p-cell-path" :title="item.sample">
                  <div class="cd2p-file-name">{{ splitPath(item.sample).name }}</div>
                  <div v-if="splitPath(item.sample).dir" class="cd2p-file-dir">
                    {{ splitPath(item.sample).dir }}
                  </div>
                </td>
                <td class="cd2p-cell-status">
                  <v-chip
                    size="x-small"
                    variant="tonal"
                    :color="item.success ? 'success' : 'error'"
                  >
                    {{ item.success ? '成功' : '失败' }}
                  </v-chip>
                </td>
                <td class="cd2p-cell-detail" :title="item.detail">
                  {{ formatDetail(item.detail) }}
                </td>
              </tr>
            </tbody>
          </v-table>
          <div v-else class="cd2p-empty">暂无 CMS 触发记录</div>
        </template>
      </section>
    </main>
  </div>
</template>

<style scoped>
.cd2p-shell {
  display: flex;
  flex-direction: column;
  min-height: 70vh;
  max-height: 86vh;
  background: rgb(var(--v-theme-surface));
  color: rgb(var(--v-theme-on-surface));
  overflow: hidden;
}

.cd2p-header {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  padding: 14px 20px;
  border-bottom: 1px solid rgba(var(--v-border-color), var(--v-border-opacity));
  flex-shrink: 0;
  flex-wrap: wrap;
}

.cd2p-brand {
  display: flex;
  align-items: center;
  gap: 12px;
}

.cd2p-logo {
  width: 38px;
  height: 38px;
  border-radius: 10px;
  object-fit: cover;
}

.cd2p-breadcrumb {
  font-size: 11px;
  opacity: 0.6;
}

.cd2p-title-row {
  display: flex;
  align-items: center;
  gap: 8px;
  margin-top: 2px;
}

.cd2p-title {
  font-size: 17px;
  font-weight: 700;
}

.cd2p-badge {
  font-size: 11px;
  font-weight: 600;
  padding: 2px 8px;
  border-radius: 999px;
  background: rgba(var(--v-theme-primary), 0.12);
  color: rgb(var(--v-theme-primary));
}

.cd2p-actions {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
}

.cd2p-main {
  padding: 18px 20px;
  overflow-y: auto;
  flex: 1;
}

.cd2p-stats {
  display: grid;
  grid-template-columns: repeat(4, minmax(0, 1fr));
  gap: 12px;
  margin-bottom: 16px;
}

.cd2p-stat {
  border: 1px solid rgba(var(--v-border-color), var(--v-border-opacity));
  border-radius: 14px;
  padding: 12px 14px;
  background: rgba(var(--v-theme-on-surface), 0.015);
}

.cd2p-stat-label {
  font-size: 12px;
  opacity: 0.65;
}

.cd2p-stat-value {
  font-size: 18px;
  font-weight: 700;
  margin-top: 4px;
}

.cd2p-stat-sub {
  font-size: 11.5px;
  opacity: 0.6;
  margin-top: 2px;
}

.cd2p-card {
  border: 1px solid rgba(var(--v-border-color), var(--v-border-opacity));
  border-radius: 14px;
  padding: 14px 16px;
  margin-bottom: 16px;
  background: rgb(var(--v-theme-surface));
}

.cd2p-card-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  margin-bottom: 10px;
  flex-wrap: wrap;
}

.cd2p-card-title {
  font-size: 14px;
  font-weight: 700;
}

.cd2p-card-sub {
  font-size: 12px;
  opacity: 0.62;
}

.cd2p-tab-bar {
  display: inline-flex;
  align-items: center;
  gap: 4px;
  padding: 3px;
  border-radius: 10px;
  background: rgba(var(--v-theme-on-surface), 0.05);
}

.cd2p-tab-btn {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  padding: 5px 12px;
  border: none;
  border-radius: 8px;
  background: transparent;
  color: rgb(var(--v-theme-on-surface));
  font-size: 13px;
  font-weight: 600;
  opacity: 0.68;
  cursor: pointer;
  transition: all 0.16s ease;
  white-space: nowrap;
}

.cd2p-tab-btn:hover {
  opacity: 0.95;
}

.cd2p-tab-btn.is-active {
  background: rgb(var(--v-theme-surface));
  color: rgb(var(--v-theme-primary));
  opacity: 1;
  box-shadow: 0 1px 3px rgba(0, 0, 0, 0.08);
}

.cd2p-tab-count {
  font-size: 11px;
  font-weight: 700;
  padding: 1px 6px;
  border-radius: 999px;
  background: rgba(var(--v-theme-on-surface), 0.08);
}

.cd2p-tab-btn.is-active .cd2p-tab-count {
  background: rgba(var(--v-theme-primary), 0.12);
  color: rgb(var(--v-theme-primary));
}

.cd2p-table :deep(table) {
  table-layout: fixed;
  width: 100%;
  min-width: 680px;
}

.cd2p-table :deep(td),
.cd2p-table :deep(th) {
  vertical-align: top;
  padding-top: 9px !important;
  padding-bottom: 9px !important;
}

.cd2p-cell-time {
  white-space: nowrap;
  font-size: 12px;
  font-variant-numeric: tabular-nums;
}

.cd2p-cell-status {
  white-space: nowrap;
}

.cd2p-cell-path {
  white-space: normal;
  overflow-wrap: anywhere;
  word-break: break-word;
}

.cd2p-file-name {
  font-size: 12.5px;
  font-weight: 600;
  line-height: 1.4;
}

.cd2p-file-dir {
  font-size: 11px;
  opacity: 0.58;
  line-height: 1.35;
  margin-top: 2px;
}

.cd2p-cell-detail {
  white-space: normal;
  overflow-wrap: anywhere;
  word-break: break-word;
  font-size: 12.5px;
  line-height: 1.45;
}

.cd2p-time-sub {
  font-size: 11px;
  opacity: 0.6;
  margin-top: 2px;
}

.cd2p-empty {
  font-size: 13px;
  opacity: 0.6;
  text-align: center;
  padding: 18px 0;
}

@media (max-width: 900px) {
  .cd2p-stats {
    grid-template-columns: repeat(2, minmax(0, 1fr));
  }
}
</style>
