<script setup lang="ts">
import type { DailyStat } from '~/client'

const props = defineProps<{ days: DailyStat[] }>()

type ViewMode = 'calls' | 'tokens' | 'table'
const mode = ref<ViewMode>('calls')

// 纵轴取一个整齐的上限：1 / 2 / 5 × 10^n
function niceMax(value: number): number {
  const power = 10 ** Math.floor(Math.log10(Math.max(value, 1)))
  const step = [1, 2, 5, 10].find(s => s * power >= value) ?? 10
  return step * power
}

const totalCalls = computed(() => props.days.reduce((sum, d) => sum + d.ok + d.error, 0))
const totalErrors = computed(() => props.days.reduce((sum, d) => sum + d.error, 0))
const totalTokens = computed(() => props.days.reduce((sum, d) => sum + d.input_tokens + d.output_tokens, 0))

const isEmpty = computed(() => (mode.value === 'tokens' ? totalTokens.value === 0 : totalCalls.value === 0))

const max = computed(() => {
  const values = props.days.map(d =>
    mode.value === 'tokens' ? d.input_tokens + d.output_tokens : d.ok + d.error,
  )
  return niceMax(Math.max(...values, 1))
})

const ticks = computed(() => [max.value, Math.round(max.value / 2), 0])
const CHART_HEIGHT = 176 // 与 h-44 一致

const px = (n: number) => `${Math.max(3, (n / max.value) * CHART_HEIGHT)}px`
const shortDate = (date: string) => date.slice(5)

const labelStep = computed(() => {
  const len = props.days.length
  if (len <= 8) return 1
  if (len <= 16) return 2
  return Math.ceil(len / 7)
})

function showAxisDate(index: number): boolean {
  const len = props.days.length
  if (index === len - 1) return true
  if (len - 1 - index < Math.ceil(labelStep.value * 0.6)) return false
  return index % labelStep.value === 0
}

const ariaLabel = (d: DailyStat) =>
  `${d.date}：成功 ${d.ok} 次，失败 ${d.error} 次，输入 ${d.input_tokens.toLocaleString()} / 输出 ${d.output_tokens.toLocaleString()} token`
</script>

<template>
  <div class="invocation-chart">
    <div class="mb-4 flex flex-wrap items-center justify-between gap-2 text-xs">
      <div class="flex flex-wrap items-center gap-x-4 gap-y-1 text-muted">
        <template v-if="mode === 'tokens'">
          <span class="flex items-center gap-1.5"><span class="swatch primary" />输入</span>
          <span class="flex items-center gap-1.5"><span class="swatch secondary" />输出</span>
          <span class="tabular-nums text-dimmed">{{ formatCompactNumber(totalTokens) }}</span>
        </template>
        <template v-else>
          <span class="flex items-center gap-1.5"><span class="swatch ok" />成功</span>
          <span class="flex items-center gap-1.5"><span class="swatch error" />失败</span>
          <span class="flex items-center gap-2 tabular-nums text-dimmed">
            <span>{{ totalCalls.toLocaleString() }} 次</span>
            <span v-if="totalErrors" class="text-error">{{ totalErrors.toLocaleString() }} 失败</span>
          </span>
        </template>
      </div>

      <div class="inline-flex items-center rounded-md border border-default bg-elevated/50 p-0.5">
        <UButton
          label="次数"
          size="xs"
          :color="mode === 'calls' ? 'primary' : 'neutral'"
          :variant="mode === 'calls' ? 'soft' : 'ghost'"
          @click="mode = 'calls'"
        />
        <UButton
          label="Token"
          size="xs"
          :color="mode === 'tokens' ? 'primary' : 'neutral'"
          :variant="mode === 'tokens' ? 'soft' : 'ghost'"
          @click="mode = 'tokens'"
        />
        <UButton
          label="表格"
          icon="i-lucide-table"
          size="xs"
          :color="mode === 'table' ? 'primary' : 'neutral'"
          :variant="mode === 'table' ? 'soft' : 'ghost'"
          @click="mode = 'table'"
        />
      </div>
    </div>

    <div v-if="mode === 'table'" class="max-h-56 overflow-auto rounded-md border border-default">
      <table class="w-full text-xs">
        <thead class="sticky top-0 bg-elevated/90 text-muted backdrop-blur">
          <tr>
            <th class="px-3 py-2 text-left font-medium">
              日期
            </th>
            <th class="px-3 py-2 text-right font-medium">
              成功
            </th>
            <th class="px-3 py-2 text-right font-medium">
              失败
            </th>
            <th class="px-3 py-2 text-right font-medium">
              输入
            </th>
            <th class="px-3 py-2 text-right font-medium">
              输出
            </th>
          </tr>
        </thead>
        <tbody class="divide-y divide-default">
          <tr v-for="d in [...days].reverse()" :key="d.date" class="transition-colors hover:bg-elevated/40">
            <td class="px-3 py-1.5 font-mono tabular-nums">
              {{ d.date }}
            </td>
            <td class="px-3 py-1.5 text-right font-mono tabular-nums">
              {{ d.ok.toLocaleString() }}
            </td>
            <td class="px-3 py-1.5 text-right font-mono tabular-nums" :class="d.error ? 'font-medium text-error' : 'text-dimmed'">
              {{ d.error.toLocaleString() }}
            </td>
            <td class="px-3 py-1.5 text-right font-mono tabular-nums text-muted">
              {{ d.input_tokens.toLocaleString() }}
            </td>
            <td class="px-3 py-1.5 text-right font-mono tabular-nums text-muted">
              {{ d.output_tokens.toLocaleString() }}
            </td>
          </tr>
        </tbody>
      </table>
    </div>

    <div v-else class="flex gap-2.5">
      <div class="relative h-44 w-10 shrink-0 text-right font-mono text-[10px] tabular-nums text-dimmed">
        <span
          v-for="t in ticks"
          :key="t"
          class="absolute right-0 -translate-y-1/2"
          :style="{ top: `${100 - (t / max) * 100}%` }"
        >{{ formatCompactNumber(t) }}</span>
      </div>

      <div class="min-w-0 flex-1">
        <div class="relative h-44">
          <div
            v-for="t in ticks"
            :key="t"
            class="absolute inset-x-0 border-t border-default"
            :class="t === 0 ? '' : 'border-dashed opacity-55'"
            :style="{ top: `${100 - (t / max) * 100}%` }"
          />

          <div v-if="isEmpty" class="pointer-events-none absolute inset-0 flex items-center justify-center">
            <span class="rounded-full bg-elevated/80 px-3 py-1 text-xs text-muted">暂无记录</span>
          </div>

          <div class="absolute inset-0 flex items-end gap-0.5">
            <UTooltip v-for="d in days" :key="d.date" :content="{ side: 'top', sideOffset: 6 }">
              <div
                class="group flex h-full flex-1 items-end justify-center rounded-t transition-colors hover:bg-elevated/60 focus-visible:bg-elevated/60 focus-visible:outline-none"
                tabindex="0"
                role="img"
                :aria-label="ariaLabel(d)"
              >
                <div class="flex w-full max-w-7 flex-col-reverse gap-0.5 px-0.5">
                  <template v-if="mode === 'tokens'">
                    <div v-if="d.input_tokens" class="bar primary" :class="{ top: !d.output_tokens }" :style="{ height: px(d.input_tokens) }" />
                    <div v-if="d.output_tokens" class="bar secondary top" :style="{ height: px(d.output_tokens) }" />
                  </template>
                  <template v-else>
                    <div v-if="d.ok" class="bar ok" :class="{ top: !d.error }" :style="{ height: px(d.ok) }" />
                    <div v-if="d.error" class="bar error top" :style="{ height: px(d.error) }" />
                  </template>
                </div>
              </div>

              <template #content>
                <div class="grid min-w-44 gap-1 py-0.5 text-xs">
                  <p class="font-mono font-semibold">
                    {{ d.date }}
                  </p>
                  <div class="flex items-center justify-between gap-4">
                    <span class="opacity-80">成功 / 失败</span>
                    <span class="font-mono tabular-nums">{{ d.ok }} / {{ d.error }}</span>
                  </div>
                  <div class="flex items-center justify-between gap-4">
                    <span class="opacity-80">输入</span>
                    <span class="font-mono tabular-nums">{{ d.input_tokens.toLocaleString() }}</span>
                  </div>
                  <div class="flex items-center justify-between gap-4">
                    <span class="opacity-80">输出</span>
                    <span class="font-mono tabular-nums">{{ d.output_tokens.toLocaleString() }}</span>
                  </div>
                </div>
              </template>
            </UTooltip>
          </div>
        </div>

        <div class="mt-1.5 flex font-mono text-[10px] tabular-nums text-dimmed">
          <span v-for="(d, i) in days" :key="d.date" class="flex-1 truncate text-center">
            {{ showAxisDate(i) ? shortDate(d.date) : '' }}
          </span>
        </div>
      </div>
    </div>
  </div>
</template>

<style scoped>
.invocation-chart {
  --series-ok: var(--color-sky-500, #0ea5e9);
  --series-error: var(--color-red-500, #ef4444);
  --series-primary: var(--color-sky-500, #0ea5e9);
  --series-secondary: var(--color-indigo-400, #818cf8);
}
:global(.dark) .invocation-chart {
  --series-ok: var(--color-sky-400, #38bdf8);
  --series-error: var(--color-red-400, #f87171);
  --series-primary: var(--color-sky-400, #38bdf8);
  --series-secondary: var(--color-indigo-400, #818cf8);
}
.swatch {
  display: inline-block;
  width: 9px;
  height: 9px;
  border-radius: 2px;
}
.swatch.ok, .bar.ok {
  background: var(--series-ok);
}
.swatch.error, .bar.error {
  background: var(--series-error);
}
.swatch.primary, .bar.primary {
  background: var(--series-primary);
}
.swatch.secondary, .bar.secondary {
  background: var(--series-secondary);
}
.bar {
  transition: height 200ms ease, opacity 150ms ease;
}
.bar.top {
  border-top-left-radius: 4px;
  border-top-right-radius: 4px;
}
</style>
