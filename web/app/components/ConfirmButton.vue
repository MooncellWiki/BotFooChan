<script setup lang="ts">
import type { ButtonProps } from '@nuxt/ui'

const props = withDefaults(defineProps<{
  message: string
  label?: string
  icon?: string
  confirmLabel?: string
  color?: ButtonProps['color']
  variant?: ButtonProps['variant']
  confirmColor?: ButtonProps['color']
  size?: ButtonProps['size']
  loading?: boolean
  disabled?: boolean
  tooltip?: string
}>(), {
  label: undefined,
  icon: 'i-lucide-trash-2',
  confirmLabel: '确定',
  color: 'error',
  variant: 'ghost',
  confirmColor: undefined,
  size: 'sm',
  loading: false,
  disabled: false,
  tooltip: undefined,
})
const emit = defineEmits<{ confirm: [] }>()
const open = ref(false)

const resolvedConfirmColor = computed(() => props.confirmColor ?? props.color)

function confirm() {
  open.value = false
  emit('confirm')
}
</script>

<template>
  <UPopover v-model:open="open">
    <UTooltip v-if="tooltip && !label" :text="tooltip">
      <UButton
        :icon="icon"
        :loading="loading"
        :disabled="disabled"
        :color="color"
        :variant="variant"
        :size="size"
        :aria-label="tooltip"
      />
    </UTooltip>
    <UButton
      v-else
      :label="label"
      :icon="icon"
      :loading="loading"
      :disabled="disabled"
      :color="color"
      :variant="variant"
      :size="size"
      :aria-label="label ?? '删除'"
    />
    <template #content>
      <div class="flex max-w-76 flex-col gap-3 p-3.5">
        <div class="flex items-start gap-2.5">
          <UIcon
            :name="resolvedConfirmColor === 'error' ? 'i-lucide-triangle-alert' : 'i-lucide-circle-help'"
            class="mt-0.5 size-4 shrink-0"
            :class="resolvedConfirmColor === 'error' ? 'text-error' : 'text-primary'"
          />
          <p class="text-sm leading-snug text-highlighted">
            {{ message }}
          </p>
        </div>
        <div class="flex justify-end gap-2">
          <UButton label="取消" size="xs" color="neutral" variant="ghost" @click="open = false" />
          <UButton :label="confirmLabel" size="xs" :color="resolvedConfirmColor" @click="confirm" />
        </div>
      </div>
    </template>
  </UPopover>
</template>
