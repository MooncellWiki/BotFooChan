/** 复制一段文本到剪贴板并弹出轻提示 */
export function useCopy() {
  const toast = useToast()

  async function copy(text: string, label = '已复制') {
    if (!text) return false
    try {
      await navigator.clipboard.writeText(text)
      toast.add({ title: label, color: 'success', icon: 'i-lucide-check', duration: 2000 })
      return true
    }
    catch {
      toast.add({ title: '复制失败', description: '浏览器未授予剪贴板权限', color: 'error', icon: 'i-lucide-circle-alert' })
      return false
    }
  }

  return { copy }
}
