<script setup>
import { ref, computed } from 'vue'
import { marked } from 'marked'
import DOMPurify from 'dompurify'
import hljs from 'highlight.js'
import 'highlight.js/styles/github.css'
import ToolCall from './ToolCall.vue'

marked.setOptions({
  highlight(code, lang) {
    if (lang && hljs.getLanguage(lang)) {
      return hljs.highlight(code, { language: lang }).value
    }
    return hljs.highlightAuto(code).value
  },
  breaks: true,
})

const props = defineProps({
  message: { type: Object, required: true },
})

/* 思考内容卡片 — 默认折叠 */
const reasoningExpanded = ref(false)

const hasReasoning = computed(() => !!(props.message.reasoning && props.message.reasoning.trim()))

const reasoningPreview = computed(() => {
  const text = props.message.reasoning || ''
  if (!text) return ''
  // 预览取首行或前 80 字符
  const firstLine = text.split('\n').find(l => l.trim()) || ''
  return firstLine.length > 80 ? firstLine.slice(0, 80) + '…' : firstLine
})

/* 打字机效果 */
const typedContent = ref('')
const isTyping = ref(false)
let typeTimer = null

const fullContent = computed(() => props.message.content || '')

// 当新文本到来时追加到打字机缓冲区
const lastFullContent = ref('')
const typeBuffer = ref('')
const typeIndex = ref(0)

function startTyping() {
  if (isTyping.value) return
  isTyping.value = true
  typeNext()
}

function typeNext() {
  if (typeIndex.value >= typeBuffer.value.length) {
    isTyping.value = false
    return
  }
  typedContent.value += typeBuffer.value[typeIndex.value]
  typeIndex.value++
  typeTimer = setTimeout(typeNext, 4 + Math.random() * 8)
}

// 监听 content 变化——增量打字
import { watch } from 'vue'
watch(() => props.message.content, (newVal, oldVal) => {
  if (!newVal) { typedContent.value = ''; typeIndex.value = 0; typeBuffer.value = ''; isTyping.value = false; return }
  if (!oldVal) {
    // 初始化（历史恢复或新对话第一条）
    if (newVal.length > 50) {
      // 历史恢复：跳过打字机，直接显示完整内容
      typeBuffer.value = ''
      typeIndex.value = newVal.length
      typedContent.value = newVal
      isTyping.value = false
    } else {
      // 新对话流式：正常打字机
      typeBuffer.value = newVal
      typeIndex.value = 0
      typedContent.value = ''
      if (!isTyping.value) startTyping()
    }
    return
  }
  // 检测是否是切换对话（newVal 不以 oldVal 开头 → 完全替换而非增量追加）
  if (!newVal.startsWith(oldVal)) {
    // 切换对话：直接替换，不走走打字机
    typeBuffer.value = ''
    typeIndex.value = newVal.length
    typedContent.value = newVal
    isTyping.value = false
    return
  }
  // 正常流式增量追加
  if (newVal.length > oldVal.length) {
    const delta = newVal.slice(oldVal.length)
    typeBuffer.value += delta
    if (!isTyping.value) startTyping()
  }
}, { immediate: true })

const renderedContent = computed(() => {
  const text = typedContent.value
  if (!text) return ''
  try {
    // XSS 防护：marked 输出后经 DOMPurify 净化，剥离脚本/事件处理器/危险 URL
    return DOMPurify.sanitize(marked.parse(text))
  } catch { return text }
})

// P2-1：本次对话 token 用量页脚（仅在 done 事件带回 tokens 时显示）
const tokenSummary = computed(() => {
  const t = props.message.tokens
  if (!t || !t.total) return ''
  const fmt = (n) => (n || 0).toLocaleString('en-US')
  const detail = (t.prompt || t.completion)
    ? `（提示 ${fmt(t.prompt)} / 补全 ${fmt(t.completion)}）`
    : ''
  return `本次消耗 ${fmt(t.total)} tokens${detail}`
})
</script>

<template>
  <div class="message" :class="message.role">
    <div v-if="message.role === 'user'" class="user-bubble">
      <div class="user-label">
        <svg width="14" height="14" viewBox="0 0 24 24" fill="none"><circle cx="12" cy="8" r="4" stroke="currentColor" stroke-width="2"/><path d="M4 20c0-4 4-6 8-6s8 2 8 6" stroke="currentColor" stroke-width="2" stroke-linecap="round"/></svg>
        <span>你</span>
      </div>
      <div v-if="message.images && message.images.length" class="user-images">
        <img v-for="(img, i) in message.images" :key="i" :src="img.preview" alt="附带的图片" />
      </div>
      <div class="user-content">{{ message.content }}</div>
    </div>

    <div v-else class="assistant-block">
      <div class="assistant-label">
        <div class="avatar">
          <svg width="14" height="14" viewBox="0 0 24 24" fill="none"><path d="M12 2L2 7l10 5 10-5-10-5z" stroke="currentColor" stroke-width="2" stroke-linejoin="round"/><path d="M2 12l10 5 10-5" stroke="currentColor" stroke-width="2" stroke-linejoin="round"/></svg>
        </div>
        <span>Sage</span>
      </div>

      <!-- 思考内容卡片（默认折叠） -->
      <div v-if="hasReasoning" class="reasoning-card" :class="{ expanded: reasoningExpanded }">
        <div class="reasoning-header" @click="reasoningExpanded = !reasoningExpanded">
          <div class="reasoning-badge">
            <svg width="12" height="12" viewBox="0 0 24 24" fill="none">
              <path d="M9 21h6M10 17.5v3.5M14 17.5v3.5M12 3a6 6 0 0 0-4 10.5c.5.5 1 1.5 1 2.5h6c0-1 .5-2 1-2.5A6 6 0 0 0 12 3z" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"/>
            </svg>
          </div>
          <span class="reasoning-title">思考过程</span>
          <span v-if="!reasoningExpanded && reasoningPreview" class="reasoning-preview">{{ reasoningPreview }}</span>
          <div class="reasoning-right">
            <svg class="chevron" :class="{ rotated: reasoningExpanded }" width="12" height="12" viewBox="0 0 24 24" fill="none">
              <path d="M6 9l6 6 6-6" stroke="currentColor" stroke-width="2" stroke-linecap="round"/>
            </svg>
          </div>
        </div>
        <transition name="fade">
          <div v-if="reasoningExpanded" class="reasoning-body">
            <pre class="reasoning-content">{{ message.reasoning }}</pre>
          </div>
        </transition>
      </div>

      <ToolCall v-for="(tool, i) in message.tools" :key="i" :tool="tool" />

      <div v-if="renderedContent" class="assistant-content markdown" v-html="renderedContent"></div>

      <div v-if="(!message.content || isTyping) && message.tools.length === 0 && !typedContent && !hasReasoning" class="typing">
        <span></span><span></span><span></span>
      </div>

      <div v-if="tokenSummary" class="token-footer">{{ tokenSummary }}</div>
    </div>
  </div>
</template>

<style scoped>
.message { animation: fadeIn 0.3s var(--ease-out-expo) forwards; opacity: 0; }

.user-bubble {
  max-width: 76%; margin-left: auto;
  background: var(--bg-card);
  border: 1px solid var(--border);
  border-radius: 14px 14px 4px 14px;
  padding: 9px 14px;
  box-shadow: var(--shadow-sm);
}
.user-label {
  display: flex; align-items: center; gap: 4px;
  font-size: 9.5px; font-weight: 600; color: var(--text-faint);
  margin-bottom: 3px; letter-spacing: 0.04em; text-transform: uppercase;
}
.user-content {
  font-size: 12.5px; color: var(--text-primary); line-height: 1.65;
}
.user-images {
  display: flex; flex-wrap: wrap; gap: 6px;
  margin-bottom: 6px;
}
.user-images img {
  max-width: 190px; max-height: 150px;
  border-radius: 8px; border: 1px solid var(--border);
  display: block; object-fit: cover; cursor: zoom-in;
}

.assistant-block { width: 100%; }
.assistant-label {
  display: flex; align-items: center; gap: 7px; margin-bottom: 6px;
}
.avatar {
  width: 19px; height: 19px;
  background: linear-gradient(135deg, var(--accent), var(--accent-secondary));
  border-radius: 4.5px;
  display: flex; align-items: center; justify-content: center;
  color: white;
  box-shadow: 0 1px 4px var(--accent-glow);
}
.assistant-label span {
  font-size: 10.5px; font-weight: 600; color: var(--accent);
  letter-spacing: 0.02em;
}
.assistant-content {
  font-size: 12.5px; line-height: 1.72; color: var(--text-secondary);
  padding-left: 26px;
}

/* Markdown */
.markdown :deep(h1),.markdown :deep(h2),.markdown :deep(h3) {
  color: var(--text-primary); font-weight: 600; margin: 14px 0 6px;
  letter-spacing: -0.01em;
}
.markdown :deep(h1) { font-size: 17px; padding-bottom: 4px; border-bottom: 1px solid var(--border); }
.markdown :deep(h2) { font-size: 14.5px; }
.markdown :deep(h3) { font-size: 13.5px; }
.markdown :deep(p) { margin: 5px 0; }
.markdown :deep(ul),.markdown :deep(ol) { margin: 5px 0; padding-left: 18px; }
.markdown :deep(li) { margin: 2px 0; }
.markdown :deep(strong) { color: var(--text-primary); font-weight: 600; }
.markdown :deep(pre) {
  background: var(--bg-code);
  border: 1px solid var(--border);
  border-radius: var(--radius-md);
  padding: 11px 13px; margin: 8px 0; overflow-x: auto;
  font-family: var(--font-mono); font-size: 11.5px; line-height: 1.62;
}
.markdown :deep(pre code) { background: none; padding: 0; color: var(--text-primary); }
.markdown :deep(code) {
  font-family: var(--font-mono); background: var(--bg-card);
  padding: 1px 5px; border-radius: 3px; font-size: 11px;
  color: var(--accent); border: 1px solid var(--border-light);
}
.markdown :deep(a) { color: var(--accent); text-decoration: none; }
.markdown :deep(a:hover) { text-decoration: underline; }
.markdown :deep(blockquote) {
  border-left: 2px solid var(--accent-border);
  padding-left: 10px; margin: 6px 0; color: var(--text-muted);
}
.markdown :deep(table) {
  border-collapse: collapse; width: 100%; margin: 8px 0; font-size: 12px;
}
.markdown :deep(th),.markdown :deep(td) {
  border: 1px solid var(--border); padding: 6px 10px; text-align: left;
}
.markdown :deep(th) {
  background: var(--bg-card); font-weight: 600; color: var(--text-primary);
}
.markdown :deep(td) { color: var(--text-secondary); }

/* 思考内容卡片 */
.reasoning-card {
  background: var(--bg-card);
  border: 1px solid var(--border);
  border-left: 2px solid #a78bfa;
  border-radius: var(--radius-md);
  margin: 4px 0 4px 26px;
  overflow: hidden;
  transition: all 0.16s var(--ease-out-expo);
  animation: slideInRight 0.22s var(--ease-out-expo);
}
.reasoning-card:hover { border-color: var(--border-strong); }
.reasoning-card.expanded {
  border-color: #a78bfa;
  box-shadow: 0 0 0 1px rgba(167, 139, 250, 0.18);
}
.reasoning-header {
  display: flex; align-items: center; gap: 8px;
  padding: 5px 9px; cursor: pointer; user-select: none;
}
.reasoning-header:hover { background: rgba(167, 139, 250, 0.06); }
.reasoning-badge {
  width: 19px; height: 19px; border-radius: 4px;
  display: flex; align-items: center; justify-content: center;
  color: white; background: #a78bfa; flex-shrink: 0;
}
.reasoning-title {
  font-size: 10.5px; font-weight: 600; color: #7c3aed;
  font-family: var(--font-mono); flex-shrink: 0;
  letter-spacing: 0.01em;
}
.reasoning-preview {
  font-size: 10px; color: var(--text-muted);
  overflow: hidden; text-overflow: ellipsis; white-space: nowrap; flex: 1;
}
.reasoning-right { display: flex; align-items: center; gap: 5px; flex-shrink: 0; }
.reasoning-body { padding: 0 9px 9px; }
.reasoning-content {
  background: rgba(167, 139, 250, 0.04);
  border: 1px solid var(--border-light);
  border-radius: var(--radius-sm);
  padding: 7px 9px;
  font-family: var(--font-mono); font-size: 10px;
  color: var(--text-muted);
  overflow-x: auto; max-height: 320px; overflow-y: auto;
  white-space: pre-wrap; word-break: break-all;
  line-height: 1.6;
}

/* 打字指示器 */
.typing {
  display: flex; align-items: center; gap: 4px;
  padding: 6px 26px;
}
.typing span {
  width: 5px; height: 5px; border-radius: 50%;
  background: var(--text-muted);
  animation: pulse 1.4s ease-in-out infinite;
}
.typing span:nth-child(2) { animation-delay: 0.2s; }
.typing span:nth-child(3) { animation-delay: 0.4s; }

/* P2-1：本次对话 token 用量页脚 */
.token-footer {
  margin: 6px 0 0 26px;
  font-family: var(--font-mono);
  font-size: 10px;
  color: var(--text-faint);
  letter-spacing: 0.01em;
}
</style>
