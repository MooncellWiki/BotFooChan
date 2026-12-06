<script setup lang="ts">
import type { BadgeProps } from '@nuxt/ui'
import type { LogLine } from '~/client'
import { getLogs } from '~/client'

const MAX_LINES = 2000
const POLL_INTERVAL = 2000
const LEVELS = ['INFO', 'SUCCESS', 'WARNING', 'ERROR', 'CRITICAL'] as const
const RANK: Record<string, number> = { INFO: 20, SUCCESS: 25, WARNING: 30, ERROR: 40, CRITICAL: 50 }
const LEVEL_STYLE: Record<string, { badge: BadgeProps['color'], text: string }> = {
  INFO: { badge: 'neutral', text: '' },
  SUCCESS: { badge: 'success', text: 'text-success' },
  WARNING: { badge: 'warning', text: 'text-warning' },
  ERROR: { badge: 'error', text: 'text-error' },
  CRITICAL: { badge: 'error', text: 'text-error font-semibold' },
}

const { copy } = useCopy()

const lines = ref<LogLine[]>([])
const lastId = ref(0)
const level = ref<(typeof LEVELS)[number]>('INFO')
const search = ref('')
const paused = ref(false)
const follow = ref(true)
const wrap = ref(true)
const failed = ref('')
const box = ref<HTMLElement | null>(null)
const atBottom = ref(true)

function scrollToBottom() {
  if (!box.value) return
  box.value.scrollTop = box.value.scrollHeight
  atBottom.value = true
  follow.value = true
}

function handleScroll() {
  if (!box.value) return
  const distance = box.value.scrollHeight - box.value.scrollTop - box.value.clientHeight
  atBottom.value = distance < 24
  if (!atBottom.value && follow.value) {
    follow.value = false
  }
}

async function poll() {
  if (paused.value) return
  const { data, error } = await getLogs({ query: { after: lastId.value, limit: 2000 } })
  if (error || !data) {
    failed.value = errorMessage(error)
    return
  }
  failed.value = ''
  lastId.value = data.last_id
  if (!data.items.length) return
  lines.value = [...lines.value, ...data.items].slice(-MAX_LINES)
  if (follow.value) {
    await nextTick()
    scrollToBottom()
  }
}

let timer: ReturnType<typeof setInterval> | undefined
onMounted(() => {
  poll()
  timer = setInterval(poll, POLL_INTERVAL)
})
onBeforeUnmount(() => clearInterval(timer))

watch(follow, async (val) => {
  if (val) {
    await nextTick()
    scrollToBottom()
  }
})

const counts = computed(() => {
  let warn = 0
  let err = 0
  for (const l of lines.value) {
    if (l.level === 'WARNING') warn++
    else if (l.level === 'ERROR' || l.level === 'CRITICAL') err++
  }
  return { warn, err }
})

const shown = computed(() => {
  const minimum = RANK[level.value] ?? 0
  const q = search.value.trim().toLowerCase()
  return lines.value.filter(l =>
    (RANK[l.level] ?? 0) >= minimum
    && (!q || l.message.toLowerCase().includes(q) || l.name.toLowerCase().includes(q)),
  )
})

function highlightParts(text: string): { text: string, match: boolean }[] {
  const q = search.value.trim()
  if (!q) return [{ text, match: false }]
  const lower = text.toLowerCase()
  const needle = q.toLowerCase()
  const out: { text: string, match: boolean }[] = []
  let start = 0
  while (start < text.length) {
    const idx = lower.indexOf(needle, start)
    if (idx === -1) {
      out.push({ text: text.slice(start), match: false })
      break
    }
    if (idx > start) out.push({ text: text.slice(start, idx), match: false })
    out.push({ text: text.slice(idx, idx + q.length), match: true })
    start = idx + q.length
  }
  return out
}

function copyVisible() {
  const text = shown.value
    .map(l => `${formatTime(l.time)} ${l.level.padEnd(8)} ${l.name} | ${l.message}`)
    .join('\n')
  copy(text, `已复制 ${shown.value.length} 条日志`)
}
</script>

<template>
  <AppPage title="日志" fluid>
    <template #actions>
      <UBadge
        :label="paused ? '已暂停' : '实时监听'"
        :color="paused ? 'warning' : 'success'"
        variant="subtle"
        size="sm"
      >
        <template #leading>
          <span
            class="size-1.5 rounded-full"
            :class="paused ? 'bg-warning' : 'animate-pulse bg-success'"
          />
        </template>
      </UBadge>
      <UButton
        :label="paused ? '继续' : '暂停'"
        :icon="paused ? 'i-lucide-play' : 'i-lucide-pause'"
        color="neutral"
        variant="ghost"
        size="sm"
        @click="paused = !paused"
      />
      <UButton
        label="复制"
        icon="i-lucide-copy"
        color="neutral"
        variant="ghost"
        size="sm"
        :disabled="!shown.length"
        @click="copyVisible"
      />
      <UButton
        label="清屏"
        icon="i-lucide-eraser"
        color="neutral"
        variant="ghost"
        size="sm"
        :disabled="!lines.length"
        @click="lines = []"
      />
    </template>

    <div class="flex flex-wrap items-center gap-2.5">
      <div class="inline-flex flex-wrap items-center rounded-md border border-default bg-elevated/50 p-0.5">
        <UButton
          v-for="lv in LEVELS"
          :key="lv"
          :label="lv"
          size="xs"
          :color="level === lv ? (LEVEL_STYLE[lv]?.badge ?? 'primary') : 'neutral'"
          :variant="level === lv ? 'soft' : 'ghost'"
          @click="level = lv"
        />
      </div>

      <UInput
        v-model="search"
        placeholder="搜索…"
        icon="i-lucide-search"
        class="w-full sm:w-64"
      >
        <template v-if="search" #trailing>
          <UButton
            icon="i-lucide-x"
            color="neutral"
            variant="link"
            size="xs"
            aria-label="清空搜索"
            @click="search = ''"
          />
        </template>
      </UInput>

      <div class="flex flex-wrap items-center gap-4">
        <USwitch v-model="follow" label="自动滚底" size="sm" />
        <USwitch v-model="wrap" label="自动换行" size="sm" />
      </div>

      <div class="ms-auto flex items-center gap-2 text-xs tabular-nums text-muted">
        <UBadge v-if="counts.warn" :label="`${counts.warn} 警告`" color="warning" variant="subtle" size="xs" />
        <UBadge v-if="counts.err" :label="`${counts.err} 错误`" color="error" variant="subtle" size="xs" />
        <span>{{ shown.length }} / {{ lines.length }} 条</span>
      </div>
    </div>

    <UAlert v-if="failed" color="error" variant="subtle" icon="i-lucide-circle-alert" title="拉取失败" :description="failed" />

    <div class="relative">
      <div
        ref="box"
        class="h-[calc(100svh-14rem)] min-h-88 overflow-auto rounded-lg border border-default bg-elevated/45 p-2 font-mono text-xs leading-5"
        @scroll="handleScroll"
      >
        <div v-if="!shown.length" class="flex h-full min-h-40 flex-col items-center justify-center gap-2 text-muted">
          <UIcon name="i-lucide-terminal" class="size-6 text-dimmed" />
          <p class="font-sans text-sm">
            {{ lines.length ? '没有匹配的日志' : '暂无日志' }}
          </p>
        </div>
        <div
          v-for="line in shown"
          :key="line.id"
          class="rounded px-2 py-0.5 transition-colors hover:bg-elevated/80"
          :class="wrap ? 'whitespace-pre-wrap break-all' : 'whitespace-pre'"
        >
          <span class="tabular-nums text-dimmed">{{ formatTime(line.time) }}</span>
          <span
            class="mx-1.5 inline-block w-16 text-center font-semibold"
            :class="LEVEL_STYLE[line.level]?.text || 'text-muted'"
          >{{ line.level }}</span>
          <span class="text-primary/85">
            <template v-for="(part, idx) in highlightParts(line.name)" :key="idx">
              <mark v-if="part.match" class="rounded bg-warning/30 px-0.5 text-highlighted">{{ part.text }}</mark>
              <template v-else>{{ part.text }}</template>
            </template>
          </span>
          <span class="text-dimmed"> │ </span>
          <span :class="LEVEL_STYLE[line.level]?.text">
            <template v-for="(part, idx) in highlightParts(line.message)" :key="idx">
              <mark v-if="part.match" class="rounded bg-warning/30 px-0.5 text-highlighted">{{ part.text }}</mark>
              <template v-else>{{ part.text }}</template>
            </template>
          </span>
        </div>
      </div>

      <Transition
        enter-active-class="transition duration-150 ease-out"
        enter-from-class="translate-y-2 opacity-0"
        leave-active-class="transition duration-150 ease-in"
        leave-to-class="translate-y-2 opacity-0"
      >
        <UButton
          v-if="!atBottom && shown.length"
          label="回到底部"
          icon="i-lucide-arrow-down"
          size="xs"
          color="primary"
          variant="solid"
          class="absolute right-4 bottom-4 shadow-md"
          @click="scrollToBottom"
        />
      </Transition>
    </div>
  </AppPage>
</template>
