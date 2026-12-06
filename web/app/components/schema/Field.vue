<script setup lang="ts">
import type { JsonSchema } from '~/utils/schema'

const props = withDefaults(defineProps<{
  name: string
  path: string
  schema: JsonSchema
  root: JsonSchema
  modelValue: unknown
  errors: Record<string, string>
  disabled?: boolean
}>(), {
  disabled: false,
})
const emit = defineEmits<{ 'update:modelValue': [value: unknown] }>()

const resolved = computed(() => resolveSchema(props.schema, props.root))
const field = computed(() => resolved.value[0])
const nullable = computed(() => resolved.value[1])
const kind = computed(() => fieldKind(field.value))
const description = computed(() => field.value.description ?? props.schema.description)

function update(value: unknown) {
  emit('update:modelValue', value)
}

// 数字：空着且可为 null 时提交 null
const numberText = computed({
  get: () => (props.modelValue === null || props.modelValue === undefined ? '' : String(props.modelValue)),
  set: (text: string) => {
    if (text === '') return update(nullable.value ? null : props.modelValue)
    const value = Number(text)
    if (!Number.isNaN(value)) update(kind.value === 'integer' ? Math.trunc(value) : value)
  },
})

// 密钥：打码的原值不显示，留空就是不改，点「清除」才真的清掉
const originalMasked = ref<string | null>(isMasked(props.modelValue) ? String(props.modelValue) : null)
const cleared = ref(false)
const revealSecret = ref(false)
watch(() => props.modelValue, (value) => {
  if (isMasked(value)) {
    originalMasked.value = String(value)
    cleared.value = false
  }
})
const hasOriginal = computed(() => Boolean(originalMasked.value))
const secretText = computed({
  get: () => (isMasked(props.modelValue) ? '' : String(props.modelValue ?? '')),
  set: (text: string) => update(text === '' && hasOriginal.value && !cleared.value ? originalMasked.value : text),
})
function clearSecret() {
  cleared.value = true
  update(nullable.value ? null : '')
}

const enumItems = computed(() => {
  const items = (field.value.enum ?? []).map(v => ({ label: String(v), value: String(v) }))
  return nullable.value ? [{ label: '（不设置）', value: '__null__' }, ...items] : items
})
const enumValue = computed({
  get: () => (props.modelValue === null || props.modelValue === undefined ? '__null__' : String(props.modelValue)),
  set: (value: string) => update(value === '__null__' ? null : field.value.enum?.find(v => String(v) === value)),
})

// 其余复杂类型：JSON 文本，失焦时解析
const jsonText = ref('')
const jsonError = ref('')
watch(() => props.modelValue, (value) => {
  if (kind.value === 'json') jsonText.value = JSON.stringify(value ?? null, null, 2)
}, { immediate: true })
function commitJson() {
  try {
    const parsed = JSON.parse(jsonText.value)
    update(parsed)
    jsonError.value = ''
  }
  catch {
    jsonError.value = '不是合法的 JSON'
  }
}
function formatJsonField() {
  try {
    const parsed = JSON.parse(jsonText.value)
    jsonText.value = JSON.stringify(parsed, null, 2)
    update(parsed)
    jsonError.value = ''
  }
  catch {
    jsonError.value = '不是合法的 JSON'
  }
}

const childValue = (key: string) => (isPlainObject(props.modelValue) ? props.modelValue[key] : undefined)
function updateChild(key: string, value: unknown) {
  update({ ...(isPlainObject(props.modelValue) ? props.modelValue : {}), [key]: value })
}
</script>

<template>
  <div v-if="kind === 'object'" class="grid min-w-0 gap-4 rounded-lg border border-default bg-elevated/25 p-3.5 sm:p-4">
    <div class="border-b border-default/60 pb-2">
      <p class="font-mono text-sm font-semibold text-highlighted [overflow-wrap:anywhere]">
        {{ name }}
      </p>
      <p v-if="description" class="mt-0.5 whitespace-pre-line text-xs text-muted [overflow-wrap:anywhere]">
        {{ description }}
      </p>
    </div>
    <SchemaField
      v-for="(child, key) in field.properties"
      :key="key"
      :name="String(key)"
      :path="`${path}.${key}`"
      :schema="child"
      :root="root"
      :model-value="childValue(String(key))"
      :errors="errors"
      :disabled="disabled"
      @update:model-value="updateChild(String(key), $event)"
    />
  </div>

  <UFormField
    v-else
    :error="errors[path] || jsonError || undefined"
    :ui="{ label: 'font-mono text-highlighted', description: 'whitespace-pre-line' }"
    :label="name"
    :description="description"
  >
    <template #hint>
      <div class="flex flex-wrap items-center gap-1">
        <UBadge v-if="field.restart || schema.restart" label="重启后生效" icon="i-lucide-rotate-cw" color="warning" variant="subtle" size="xs" />
        <UBadge v-if="field.secret || schema.secret" label="密钥" icon="i-lucide-lock" color="neutral" variant="subtle" size="xs" />
        <ULink v-if="field.model_ref || schema.model_ref" to="/llm/routes" title="也可在模型路由页统一配置">
          <UBadge label="模型引用" icon="i-lucide-route" color="primary" variant="subtle" size="xs" class="hover:opacity-80" />
        </ULink>
      </div>
    </template>

    <USwitch v-if="kind === 'boolean'" :model-value="Boolean(modelValue)" :disabled="disabled" @update:model-value="update" />

    <UInput
      v-else-if="kind === 'integer' || kind === 'number'"
      v-model="numberText"
      type="number"
      :disabled="disabled"
      :placeholder="nullable ? '不设置' : undefined"
      class="w-full max-w-full sm:w-48"
    />

    <USelect v-else-if="kind === 'enum'" v-model="enumValue" :items="enumItems" :disabled="disabled" class="w-full max-w-full sm:w-64" />

    <UInputTags
      v-else-if="kind === 'tags'"
      :model-value="Array.isArray(modelValue) ? modelValue.map(String) : []"
      :disabled="disabled"
      placeholder="回车添加"
      class="w-full"
      @update:model-value="update"
    />

    <div v-else-if="kind === 'string' && (field.secret || schema.secret)" class="flex items-center gap-2">
      <UInput
        v-model="secretText"
        :type="revealSecret ? 'text' : 'password'"
        autocomplete="new-password"
        :disabled="disabled"
        :placeholder="hasOriginal && !cleared ? '已设置，留空表示不改' : '未设置'"
        class="min-w-0 max-w-md flex-1"
      >
        <template v-if="secretText" #trailing>
          <UButton
            :icon="revealSecret ? 'i-lucide-eye-off' : 'i-lucide-eye'"
            color="neutral"
            variant="link"
            size="xs"
            :aria-label="revealSecret ? '隐藏' : '显示'"
            @click="revealSecret = !revealSecret"
          />
        </template>
      </UInput>
      <UButton v-if="hasOriginal && !cleared && !disabled" label="清除" color="neutral" variant="ghost" size="sm" @click="clearSecret" />
    </div>

    <UTextarea
      v-else-if="kind === 'string' && (field.multiline || schema.multiline)"
      :model-value="String(modelValue ?? '')"
      :disabled="disabled"
      autoresize
      :rows="3"
      class="w-full"
      @update:model-value="update"
    />

    <UInput
      v-else-if="kind === 'string'"
      :model-value="String(modelValue ?? '')"
      :disabled="disabled"
      :placeholder="nullable ? '不设置' : undefined"
      class="w-full max-w-xl"
      @update:model-value="(v: string) => update(v === '' && nullable ? null : v)"
    />

    <div v-else class="grid gap-1.5">
      <UTextarea
        v-model="jsonText"
        :disabled="disabled"
        autoresize
        :rows="4"
        class="w-full font-mono text-xs"
        @blur="commitJson"
      />
      <div v-if="!disabled" class="flex justify-end">
        <UButton label="格式化 JSON" icon="i-lucide-wand-sparkles" size="xs" color="neutral" variant="ghost" @click="formatJsonField" />
      </div>
    </div>
  </UFormField>
</template>
