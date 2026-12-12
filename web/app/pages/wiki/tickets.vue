<script setup lang="ts">
import type { TableColumn } from '@nuxt/ui'
import { useQuery } from '@pinia/colada'
import type { TicketDraftDetail, WikiTicketDetail, WikiTicketSummary } from '~/client'
import {
  cancelWikiTicket,
  commitWikiDraft,
  getWikiTicket,
  rejectWikiTicket,
  retryWikiTicket,
  tellWikiTicket,
} from '~/client'
import { listWikiTicketsQuery } from '~/client/@pinia/colada.gen'

const ALL = '__all__'
const PAGE_SIZE = 30
const page = ref(1)
const statusFilter = ref<string>(ALL)
const siteFilter = ref<string>(ALL)

watch([statusFilter, siteFilter], () => {
  page.value = 1
})

const { data, error, isLoading, asyncStatus, refetch } = useQuery(() => listWikiTicketsQuery({
  query: {
    status: statusFilter.value === ALL ? undefined : (statusFilter.value as 'open' | 'ended'),
    site: siteFilter.value === ALL ? undefined : siteFilter.value,
    limit: PAGE_SIZE,
    offset: (page.value - 1) * PAGE_SIZE,
  },
}))

const { run, pending } = useAction()
const toast = useToast()

const detailOpen = ref(false)
const openingId = ref<number | null>(null)
const detail = ref<WikiTicketDetail | null>(null)
const tellText = ref('')
const editDraftId = ref<number | null>(null)
const editText = ref('')
const editSummary = ref('')

// 订阅服务端 SSE，工单状态变化时自动刷新列表和当前详情
let sse: EventSource | null = null
onMounted(() => {
  if (!import.meta.client) return
  try {
    sse = new EventSource('/admin/api/wiki/events')
    sse.onmessage = () => {
      void refetch()
      if (detailOpen.value && detail.value) {
        void reloadDetail(detail.value.id)
      }
    }
  }
  catch {
    // 忽略浏览器不支持或代理禁 SSE 的场景，用户仍可手动刷新
  }
})
onBeforeUnmount(() => {
  sse?.close()
  sse = null
})

function stageColor(stage: string): 'warning' | 'info' | 'error' | 'success' | 'neutral' {
  switch (stage) {
    case 'waiting_approval':
    case 'waiting_answer':
    case 'working_stalled':
      return 'warning'
    case 'working':
    case 'queued':
      return 'info'
    case 'failed':
      return 'error'
    case 'ready_to_deliver':
      return 'success'
    default:
      return 'neutral'
  }
}

function diffLineClass(line: string): string {
  if (line.startsWith('@@')) return 'bg-info/10 text-info font-semibold'
  if (line.startsWith('+') && !line.startsWith('+++')) return 'bg-success/10 text-success'
  if (line.startsWith('-') && !line.startsWith('---')) return 'bg-error/10 text-error'
  return 'text-default'
}

async function reloadDetail(ticketId: number) {
  const result = await run(() => getWikiTicket({ path: { ticket_id: ticketId }, throwOnError: true }))
  if (result) detail.value = result.data
}

async function openDetail(row: WikiTicketSummary) {
  openingId.value = row.id
  const result = await run(() => getWikiTicket({ path: { ticket_id: row.id }, throwOnError: true }))
  openingId.value = null
  if (!result) return
  detail.value = result.data
  tellText.value = ''
  editDraftId.value = null
  detailOpen.value = true
}

function beginEditDraft(draft: TicketDraftDetail) {
  editDraftId.value = draft.id
  editText.value = draft.proposed_text
  editSummary.value = draft.edit_summary
}

async function approveDraft(draft: TicketDraftDetail) {
  const isEditing = editDraftId.value === draft.id
  const body = isEditing
    ? { override_text: editText.value, override_summary: editSummary.value }
    : {}
  const result = await run(
    () => commitWikiDraft({ path: { draft_id: draft.id }, body, throwOnError: true }),
    `已写入 ${draft.page_title}`,
  )
  if (!result) return
  editDraftId.value = null
  if (detail.value) await reloadDetail(detail.value.id)
  await refetch()
}

async function sendTell() {
  if (!detail.value || !tellText.value.trim()) return
  const result = await run(
    () => tellWikiTicket({ path: { ticket_id: detail.value!.id }, body: { message: tellText.value.trim() }, throwOnError: true }),
    '已将指示交给 Worker',
  )
  if (result) {
    detail.value = result.data
    tellText.value = ''
    await refetch()
  }
}

async function retryCurrent() {
  if (!detail.value) return
  const result = await run(
    () => retryWikiTicket({
      path: { ticket_id: detail.value!.id },
      body: { instruction: tellText.value.trim() || null },
      throwOnError: true,
    }),
    '已使用保留槽接续工单',
  )
  if (result) {
    detail.value = result.data
    tellText.value = ''
    await refetch()
  }
}

async function cancelCurrent() {
  if (!detail.value) return
  const result = await run(
    () => cancelWikiTicket({ path: { ticket_id: detail.value!.id }, body: { reason: '' }, throwOnError: true }),
    '工单已取消',
  )
  if (result) {
    detail.value = result.data
    await refetch()
  }
}

async function rejectCurrent() {
  if (!detail.value) return
  const result = await run(
    () => rejectWikiTicket({
      path: { ticket_id: detail.value!.id },
      body: { reason: tellText.value.trim() },
      throwOnError: true,
    }),
    '已驳回待审草稿',
  )
  if (result) {
    detail.value = result.data
    tellText.value = ''
    await refetch()
  }
}

function copyText(text: string, label: string) {
  if (!import.meta.client) return
  void navigator.clipboard.writeText(text)
  toast.add({ title: `已复制 ${label}`, color: 'success' })
}

const statusItems = [
  { label: '全部状态', value: ALL },
  { label: '进行中', value: 'open' },
  { label: '已结束', value: 'ended' },
]

const siteItems = [
  { label: '全部站点', value: ALL },
  { label: 'Mooncell', value: 'mooncell' },
  { label: 'PRTS', value: 'prts' },
]

const columns: TableColumn<WikiTicketSummary>[] = [
  { accessorKey: 'id', header: '#' },
  { accessorKey: 'stage', header: '阶段' },
  { accessorKey: 'site', header: '站点' },
  { accessorKey: 'title', header: '任务与最新进展' },
  { accessorKey: 'requester_name', header: '发起人' },
  { accessorKey: 'updated_at', header: '更新时间' },
  { id: 'arrow', header: '' },
]
</script>

<template>
  <AppPage title="Wiki 工单与 Diff 审阅" description="查看后台 Wiki Worker 任务、审阅 Wikitext Diff 并批准提交写入">
    <template #actions>
      <USelect v-model="statusFilter" :items="statusItems" class="w-28" />
      <USelect v-model="siteFilter" :items="siteItems" class="w-32" />
      <UButton
        icon="i-lucide-refresh-cw"
        color="neutral"
        variant="ghost"
        size="sm"
        aria-label="刷新"
        :loading="asyncStatus === 'loading'"
        @click="refetch()"
      />
    </template>

    <div v-if="data" class="grid gap-3 sm:grid-cols-3">
      <UCard>
        <p class="text-xs text-muted">
          Worker 并发池
        </p>
        <p class="mt-1 font-mono text-lg font-semibold text-highlighted">
          {{ data.pool.active }} / {{ data.pool.max_workers }}
          <span class="ml-1 text-xs font-normal text-muted">（排队 {{ data.pool.queued }}）</span>
        </p>
      </UCard>
      <UCard v-for="s in data.sites" :key="s.key">
        <div class="flex items-center justify-between gap-2">
          <p class="text-xs font-medium text-highlighted">
            {{ s.name }} ({{ s.key }})
          </p>
          <UBadge :color="s.has_credentials ? 'success' : 'warning'" variant="subtle" size="xs">
            {{ s.has_credentials ? '可写入' : '仅只读' }}
          </UBadge>
        </div>
        <p class="mt-1 truncate font-mono text-xs text-muted">
          {{ s.api_url }}
        </p>
      </UCard>
    </div>

    <UAlert v-if="error" color="error" variant="subtle" icon="i-lucide-circle-alert" title="加载失败" :description="errorMessage(error)" />
    <USkeleton v-if="isLoading && !data" class="h-64 rounded-lg" />

    <UCard v-if="data" :ui="{ body: 'p-0 sm:p-0' }">
      <UTable
        :data="data.items"
        :columns="columns"
        :loading="asyncStatus === 'loading'"
        empty="还没有 Wiki 后台工单，在群里 @ 机器人委派任务即可生成"
        :ui="{ tr: 'cursor-pointer transition-colors hover:bg-elevated/50' }"
        @select="(_e: Event, row: { original: WikiTicketSummary }) => openDetail(row.original)"
      >
        <template #id-cell="{ row }">
          <span class="font-mono text-xs font-semibold text-highlighted">#{{ row.original.id }}</span>
        </template>
        <template #stage-cell="{ row }">
          <div class="flex items-center gap-1.5">
            <UBadge :color="stageColor(row.original.stage)" variant="subtle" size="xs">
              {{ row.original.stage_label }}
            </UBadge>
            <UBadge v-if="row.original.pending_draft_count > 0" color="warning" variant="outline" size="xs">
              {{ row.original.pending_draft_count }} 草稿
            </UBadge>
          </div>
        </template>
        <template #site-cell="{ row }">
          <span class="font-mono text-xs uppercase text-muted">{{ row.original.site || '—' }}</span>
        </template>
        <template #title-cell="{ row }">
          <div class="max-w-xl">
            <p class="truncate text-sm font-medium text-highlighted">
              {{ row.original.title }}
            </p>
            <p v-if="row.original.latest_report" class="line-clamp-1 text-xs text-muted">
              {{ row.original.latest_report }}
            </p>
          </div>
        </template>
        <template #requester_name-cell="{ row }">
          <span class="text-xs text-default">{{ row.original.requester_name || row.original.requester_id }}</span>
        </template>
        <template #updated_at-cell="{ row }">
          <UTooltip :text="formatRelativeTime(row.original.updated_at)">
            <span class="whitespace-nowrap font-mono text-xs tabular-nums text-muted">{{ formatDateTime(row.original.updated_at) }}</span>
          </UTooltip>
        </template>
        <template #arrow-cell="{ row }">
          <UIcon
            :name="openingId === row.original.id ? 'i-lucide-loader-circle' : 'i-lucide-chevron-right'"
            class="size-4 text-dimmed"
            :class="openingId === row.original.id ? 'animate-spin' : ''"
          />
        </template>
      </UTable>
      <template #footer>
        <div class="flex flex-wrap items-center justify-between gap-3">
          <span class="text-xs tabular-nums text-muted">共 {{ data.total }} 张工单</span>
          <UPagination v-model:page="page" :total="data.total" :items-per-page="PAGE_SIZE" :sibling-count="1" :show-edges="false" size="sm" />
        </div>
      </template>
    </UCard>

    <UModal v-model:open="detailOpen" :title="detail ? `工单 #${detail.id} · ${detail.title}` : '工单详情'" :ui="{ content: 'sm:max-w-4xl' }">
      <template #body>
        <div v-if="detail" class="space-y-4">
          <div class="flex flex-wrap items-center gap-2 text-xs text-muted">
            <UBadge :color="stageColor(detail.stage)" variant="subtle">
              {{ detail.stage_label }}
            </UBadge>
            <span class="font-mono">站点: {{ detail.site || '未定' }}</span>
            <span class="font-mono">作用域: {{ detail.scope_id }}</span>
            <span class="font-mono">步数: {{ detail.worker_step_cursor }}</span>
            <span>发起人: {{ detail.requester_name }}</span>
          </div>

          <div class="rounded-lg border border-default bg-elevated/40 p-3">
            <p class="text-xs font-medium text-muted">
              任务目标
            </p>
            <p class="mt-1 whitespace-pre-wrap text-sm text-highlighted">
              {{ detail.goal }}
            </p>
          </div>

          <!-- 草稿与 Diff 审阅 -->
          <div v-if="detail.draft_details.length" class="space-y-3">
            <h3 class="text-sm font-semibold text-highlighted">
              Wiki 编辑草稿（{{ detail.draft_details.length }}）
            </h3>
            <UCard v-for="draft in detail.draft_details" :key="draft.id" class="space-y-3">
              <div class="flex flex-wrap items-center justify-between gap-2">
                <div class="flex flex-wrap items-center gap-2">
                  <UBadge color="primary" variant="subtle" size="xs">
                    {{ draft.site }}
                  </UBadge>
                  <span class="font-semibold text-highlighted">{{ draft.page_title }}</span>
                  <span class="font-mono text-xs text-success">+{{ draft.added_lines }}</span>
                  <span class="font-mono text-xs text-error">-{{ draft.removed_lines }}</span>
                  <UBadge :color="draft.status === 'committed' ? 'success' : draft.status === 'conflict' ? 'error' : 'warning'" variant="outline" size="xs">
                    {{ draft.status }}
                  </UBadge>
                </div>
                <div class="flex items-center gap-2">
                  <UButton
                    v-if="draft.sandbox_url"
                    label="沙盒预览"
                    icon="i-lucide-external-link"
                    size="xs"
                    color="neutral"
                    variant="ghost"
                    :to="draft.sandbox_url"
                    target="_blank"
                  />
                  <UButton
                    v-if="draft.committed_url"
                    label="查看已写入版本"
                    icon="i-lucide-external-link"
                    size="xs"
                    color="success"
                    variant="subtle"
                    :to="draft.committed_url"
                    target="_blank"
                  />
                  <UButton
                    label="复制全文"
                    icon="i-lucide-copy"
                    size="xs"
                    color="neutral"
                    variant="ghost"
                    @click="copyText(draft.proposed_text, draft.page_title)"
                  />
                </div>
              </div>

              <UAlert
                v-if="draft.lua_errors.length"
                color="error"
                variant="subtle"
                title="MediaWiki action=parse 检测到错误"
                :description="draft.lua_errors.join('；')"
              />
              <UAlert
                v-else-if="draft.parse_warnings.length"
                color="warning"
                variant="subtle"
                title="解析警告"
                :description="draft.parse_warnings.join('；')"
              />
              <UAlert
                v-if="draft.commit_error"
                color="error"
                variant="subtle"
                title="上次提交报错"
                :description="draft.commit_error"
              />

              <div v-if="editDraftId === draft.id" class="space-y-2">
                <UInput v-model="editSummary" placeholder="编辑摘要" class="w-full" />
                <UTextarea v-model="editText" :rows="14" class="w-full font-mono text-xs" />
                <div class="flex justify-end gap-2">
                  <UButton label="取消编辑" color="neutral" variant="ghost" size="sm" @click="editDraftId = null" />
                  <ConfirmButton
                    label="保存微调并写入 Wiki"
                    color="primary"
                    :message="`确认将微调后的正文直接写入 [${draft.site}] ${draft.page_title}？`"
                    @confirm="approveDraft(draft)"
                  />
                </div>
              </div>
              <div v-else class="space-y-2">
                <div class="max-h-80 overflow-auto rounded-md border border-default bg-default/50 font-mono text-xs leading-relaxed">
                  <div
                    v-for="(line, idx) in (draft.unified_diff || '（无差异）').split('\n')"
                    :key="idx"
                    class="whitespace-pre-wrap break-all px-2.5 py-0.5"
                    :class="diffLineClass(line)"
                  >
                    {{ line }}
                  </div>
                </div>
                <div v-if="draft.status === 'pending' || draft.status === 'conflict'" class="flex flex-wrap justify-end gap-2">
                  <UButton label="微调正文" icon="i-lucide-pencil" size="sm" color="neutral" variant="soft" @click="beginEditDraft(draft)" />
                  <ConfirmButton
                    label="批准并写入 Wiki"
                    color="primary"
                    :message="`确认直接写入 [${draft.site}] ${draft.page_title}（基线 rev ${draft.base_rev_id ?? '新建'}）？`"
                    @confirm="approveDraft(draft)"
                  />
                </div>
              </div>
            </UCard>
          </div>

          <!-- 交互控制：补充指令 / 打回重改 / 重试 -->
          <div class="space-y-2 rounded-lg border border-default p-3">
            <p class="text-xs font-medium text-muted">
              向 Worker 补充指示或附修改意见打回重改
            </p>
            <UTextarea v-model="tellText" :rows="2" placeholder="例如：把技能 2 的倍率改成 240%，顺便补上强化前对比…" class="w-full" />
            <div class="flex flex-wrap items-center justify-between gap-2">
              <div class="flex items-center gap-2">
                <UButton label="发送指示 / 打回重改" icon="i-lucide-send" size="sm" :loading="pending" :disabled="!tellText.trim()" @click="sendTell" />
                <UButton label="接续重试" icon="i-lucide-rotate-cw" size="sm" color="neutral" variant="soft" :loading="pending" @click="retryCurrent" />
              </div>
              <div class="flex items-center gap-2">
                <ConfirmButton
                  v-if="detail.pending_draft_count > 0"
                  label="驳回草稿"
                  color="warning"
                  :message="`确认驳回工单 #${detail.id} 的待审草稿并关闭工单？`"
                  @confirm="rejectCurrent"
                />
                <ConfirmButton
                  v-if="detail.status === 'open'"
                  label="取消工单"
                  :message="`确认取消工单 #${detail.id}？（历史仍会保留，可随时接续）`"
                  @confirm="cancelCurrent"
                />
              </div>
            </div>
          </div>

          <!-- 汇报历史 -->
          <div class="space-y-1.5">
            <h3 class="text-sm font-semibold text-highlighted">
              进展与汇报（{{ detail.reports.length }}）
            </h3>
            <div class="max-h-52 space-y-1.5 overflow-auto">
              <div v-for="r in detail.reports" :key="r.id" class="rounded border border-default/60 px-3 py-2 text-xs">
                <div class="flex items-center justify-between text-muted">
                  <span class="font-mono font-semibold">{{ r.kind }} · {{ r.actor }}</span>
                  <span class="font-mono">{{ formatDateTime(r.created_at) }}</span>
                </div>
                <p class="mt-1 whitespace-pre-wrap text-default">
                  {{ r.summary }}
                </p>
                <p v-if="r.question" class="mt-1 font-medium text-warning">
                  待答问题：{{ r.question }}
                </p>
              </div>
            </div>
          </div>

          <!-- 工具调用轨迹 -->
          <div v-if="detail.worker_trace.length" class="space-y-1.5">
            <h3 class="text-sm font-semibold text-highlighted">
              Worker 最近工具轨迹（{{ detail.worker_trace.length }}）
            </h3>
            <div class="max-h-40 space-y-1 overflow-auto font-mono text-xs">
              <div v-for="(step, idx) in detail.worker_trace" :key="idx" class="rounded bg-elevated/40 px-2.5 py-1">
                <span class="font-semibold text-primary">{{ step.tool }}</span>
                <span class="ml-2 text-muted">{{ step.args }}</span>
              </div>
            </div>
          </div>
        </div>
      </template>
    </UModal>
  </AppPage>
</template>
