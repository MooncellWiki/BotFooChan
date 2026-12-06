<script setup lang="ts">
import type { BadgeProps } from '@nuxt/ui'
import { useQuery } from '@pinia/colada'
import { getInvocationQuery } from '~/client/@pinia/colada.gen'

const route = useRoute()
const id = computed(() => Number(route.params.id))
const { copy } = useCopy()

const { data, error, isLoading } = useQuery(() => getInvocationQuery({ path: { invocation_id: id.value } }))

const STATUS_BADGE: Record<string, { label: string, color: BadgeProps['color'] }> = {
  ok: { label: '成功', color: 'success' },
  error: { label: '失败', color: 'error' },
  cancelled: { label: '取消', color: 'neutral' },
}

const SECTION: Record<string, { label: string, icon: string, accent: string }> = {
  user: { label: '提问', icon: 'i-lucide-user', accent: 'border-s-3 border-s-primary/70' },
  thinking: { label: '思考过程', icon: 'i-lucide-brain', accent: 'border-s-3 border-s-neutral-400/60 bg-elevated/35' },
  tool: { label: '工具调用', icon: 'i-lucide-wrench', accent: 'border-s-3 border-s-info/70' },
  answer: { label: '回答', icon: 'i-lucide-bot', accent: 'border-s-3 border-s-success/70' },
  note: { label: '备注', icon: 'i-lucide-info', accent: 'border-s-3 border-s-warning/70' },
}
const str = (v: unknown) => (typeof v === 'string' ? v : '')
const sources = (v: unknown) => (Array.isArray(v) ? (v as { url: string, title?: string }[]) : [])

const cacheRatio = computed(() => {
  const d = data.value
  if (!d || !d.input_tokens || !d.cache_read_tokens) return null
  return Math.round((d.cache_read_tokens / d.input_tokens) * 100)
})
</script>

<template>
  <AppPage
    :title="`调用 #${id}`"
    back-to="/llm/invocations"
    :badge="data ? (STATUS_BADGE[data.status]?.label ?? data.status) : undefined"
    :badge-color="data ? (STATUS_BADGE[data.status]?.color ?? 'neutral') : 'neutral'"
  >
    <UAlert v-if="error" color="error" variant="subtle" icon="i-lucide-circle-alert" title="加载失败" :description="errorMessage(error)" />
    <USkeleton v-if="isLoading && !data" class="h-64 rounded-lg" />

    <template v-if="data">
      <UAlert
        v-if="data.status !== 'ok'"
        color="error"
        variant="subtle"
        icon="i-lucide-circle-alert"
        :title="data.status === 'cancelled' ? '调用被取消' : '调用失败'"
        :description="data.error ?? undefined"
      />

      <!-- 核心指标卡 -->
      <div class="grid gap-3 sm:grid-cols-2 xl:grid-cols-4">
        <UCard :ui="{ body: 'p-4 sm:p-4' }">
          <p class="text-xs text-muted">
            耗时
          </p>
          <p class="mt-1 font-mono text-xl font-semibold tabular-nums text-highlighted">
            {{ formatLatency(data.latency_ms) }}
          </p>
          <p class="mt-0.5 text-xs text-dimmed">
            {{ data.requests }} 次模型请求
          </p>
        </UCard>

        <UCard :ui="{ body: 'p-4 sm:p-4' }">
          <p class="text-xs text-muted">
            输入 Token
          </p>
          <p class="mt-1 font-mono text-xl font-semibold tabular-nums text-highlighted">
            {{ data.input_tokens.toLocaleString() }}
          </p>
          <p class="mt-0.5 text-xs tabular-nums text-dimmed">
            缓存命中 {{ data.cache_read_tokens.toLocaleString() }}<template v-if="cacheRatio !== null">（{{ cacheRatio }}%）</template>
          </p>
        </UCard>

        <UCard :ui="{ body: 'p-4 sm:p-4' }">
          <p class="text-xs text-muted">
            输出 Token
          </p>
          <p class="mt-1 font-mono text-xl font-semibold tabular-nums text-highlighted">
            {{ data.output_tokens.toLocaleString() }}
          </p>
          <p class="mt-0.5 text-xs tabular-nums text-dimmed">
            合计 {{ (data.input_tokens + data.output_tokens).toLocaleString() }}
          </p>
        </UCard>

        <UCard :ui="{ body: 'p-4 sm:p-4' }">
          <p class="text-xs text-muted">
            工具调用
          </p>
          <div class="mt-1 flex items-center gap-2">
            <p class="font-mono text-xl font-semibold tabular-nums text-highlighted">
              {{ data.tool_calls }}
            </p>
            <UBadge v-if="data.web_search" label="联网" icon="i-lucide-globe" color="info" variant="subtle" size="xs" />
          </div>
        </UCard>
      </div>

      <!-- 元信息 -->
      <UCard>
        <dl class="grid gap-x-6 gap-y-3 text-sm sm:grid-cols-2 lg:grid-cols-3">
          <div>
            <dt class="text-xs text-muted">
              时间
            </dt>
            <dd class="mt-0.5 font-mono text-xs tabular-nums text-highlighted">
              {{ formatDateTime(data.created_at) }}
            </dd>
          </div>
          <div>
            <dt class="text-xs text-muted">
              功能
            </dt>
            <dd class="mt-0.5">
              <ULink :to="{ path: '/llm/invocations', query: { task: data.task } }" class="font-mono text-xs text-primary hover:underline">
                {{ data.task }}
              </ULink>
            </dd>
          </div>
          <div>
            <dt class="text-xs text-muted">
              模型
            </dt>
            <dd class="mt-0.5 break-words text-xs text-highlighted">
              <span class="font-medium">{{ data.model_alias ?? '—' }}</span>
              <span class="ms-1 font-mono text-muted">({{ data.provider ?? '?' }} / {{ data.model_name }} / {{ data.api_type }})</span>
            </dd>
          </div>
          <div>
            <dt class="text-xs text-muted">
              会话
            </dt>
            <dd class="mt-0.5 break-all font-mono text-xs">
              <ULink
                v-if="data.session_id"
                :to="{ path: '/llm/invocations', query: { session: data.session_id } }"
                class="text-primary hover:underline"
              >
                {{ data.session_id }}
              </ULink>
              <span v-else class="text-dimmed">—</span>
            </dd>
          </div>
          <div>
            <dt class="text-xs text-muted">
              用户
            </dt>
            <dd class="mt-0.5 break-all font-mono text-xs text-highlighted">
              {{ data.user_id ?? '—' }}
            </dd>
          </div>
          <div>
            <dt class="text-xs text-muted">
              适配器
            </dt>
            <dd class="mt-0.5 break-all font-mono text-xs text-highlighted">
              {{ data.adapter ? `${data.adapter} ${data.bot_id ?? ''}`.trim() : '—' }}
            </dd>
          </div>
        </dl>
      </UCard>

      <UAlert v-if="data.sections_error" color="warning" variant="subtle" icon="i-lucide-triangle-alert" :title="data.sections_error" />
      <UEmpty
        v-if="!data.has_messages"
        icon="i-lucide-archive"
        title="没有对话内容"
      />

      <div v-if="data.sections.length" class="grid gap-3">
        <UCard
          v-for="(section, i) in data.sections"
          :key="i"
          :class="SECTION[section.kind]?.accent"
          :ui="{ body: 'p-4 sm:p-4' }"
        >
          <div class="mb-2 flex items-center justify-between gap-2 text-xs text-muted">
            <div class="flex min-w-0 items-center gap-2">
              <UIcon :name="SECTION[section.kind]?.icon ?? 'i-lucide-dot'" class="size-4 shrink-0" />
              <span class="font-medium text-highlighted">{{ SECTION[section.kind]?.label ?? section.kind }}</span>
              <UBadge v-if="section.kind === 'tool' && str(section.data.name)" :label="str(section.data.name)" color="info" variant="subtle" size="xs" />
              <span v-if="section.kind === 'note'" class="truncate">{{ str(section.data.label) }}</span>
            </div>
            <UButton
              v-if="section.kind === 'answer' || section.kind === 'user'"
              label="复制"
              icon="i-lucide-copy"
              size="xs"
              color="neutral"
              variant="ghost"
              @click="copy(str(section.data.text), '已复制文本')"
            />
          </div>

          <template v-if="section.kind === 'tool'">
            <p v-if="str(section.data.query)" class="mb-2 text-sm text-highlighted">
              查询：{{ str(section.data.query) }}
            </p>
            <UCollapsible v-if="str(section.data.args)" class="mb-2">
              <UButton label="查看参数" icon="i-lucide-braces" size="xs" color="neutral" variant="ghost" trailing-icon="i-lucide-chevron-down" />
              <template #content>
                <pre class="mt-1.5 max-h-64 overflow-auto rounded-md border border-default bg-elevated/60 p-2.5 text-xs whitespace-pre-wrap">{{ prettyJson(str(section.data.args)) }}</pre>
              </template>
            </UCollapsible>
            <ul v-if="sources(section.data.sources).length" class="mb-2 grid gap-1 text-xs">
              <li v-for="s in sources(section.data.sources)" :key="s.url" class="flex items-center gap-1.5 truncate">
                <UIcon name="i-lucide-external-link" class="size-3 shrink-0 text-dimmed" />
                <a :href="safeUrl(s.url)" target="_blank" rel="noopener noreferrer" class="truncate text-primary hover:underline">{{ s.title || s.url }}</a>
              </li>
            </ul>
            <UCollapsible v-if="str(section.data.result)">
              <UButton label="查看返回结果" icon="i-lucide-file-output" size="xs" color="neutral" variant="ghost" trailing-icon="i-lucide-chevron-down" />
              <template #content>
                <pre class="mt-1.5 max-h-96 overflow-auto rounded-md border border-default bg-elevated/60 p-2.5 text-xs whitespace-pre-wrap">{{ prettyJson(str(section.data.result)) }}</pre>
              </template>
            </UCollapsible>
          </template>

          <UCollapsible v-else-if="section.kind === 'thinking'">
            <UButton
              :label="`展开思考内容（${str(section.data.text).length} 字）`"
              size="xs"
              color="neutral"
              variant="ghost"
              trailing-icon="i-lucide-chevron-down"
            />
            <template #content>
              <pre class="mt-2 max-h-[28rem] overflow-auto text-sm leading-relaxed whitespace-pre-wrap text-muted">{{ str(section.data.text) }}</pre>
            </template>
          </UCollapsible>

          <pre
            v-else
            class="max-h-[36rem] overflow-auto font-sans text-sm leading-relaxed whitespace-pre-wrap text-highlighted"
          >{{ str(section.data.text) }}</pre>
        </UCard>
      </div>
    </template>
  </AppPage>
</template>
