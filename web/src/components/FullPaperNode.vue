<script setup>
/**
 * 完整版论文的递归节点组件。
 *
 * 论文层级不固定（章 → 节 → 小节，甚至更深），
 * 用递归组件渲染可自然支持任意深度：
 *   - depth=1 → <h1> 章
 *   - depth=2 → <h2> 节
 *   - depth=3 → <h3> 小节
 *   - depth>=4 → <h4>…
 */
import { computed } from 'vue'

const props = defineProps({
  node: { type: Object, required: true },
  depth: { type: Number, default: 1 },
  // markdown 渲染函数（由父组件提供，内部含 HTML 转义与行内样式处理）
  render: { type: Function, required: true },
})

// 标题标签层级上限 h6
const tag = computed(() => 'h' + Math.min(props.depth, 6))
const sectionClass = computed(() => 'fp-section fp-lv-' + Math.min(props.depth, 6))
</script>

<template>
  <section :id="'full-' + node.key" :class="sectionClass">
    <component :is="tag" class="fp-title">{{ node.title }}</component>
    <div class="fp-body" v-html="render(node.content)"></div>
    <FullPaperNode
      v-for="child in (node.children || [])"
      :key="child.key"
      :node="child"
      :depth="depth + 1"
      :render="render"
    />
  </section>
</template>

<style scoped>
.fp-section { scroll-margin-top: 20px; }
.fp-lv-1 { margin-bottom: 34px; }
.fp-lv-1:last-child { margin-bottom: 0; }
.fp-lv-2 { margin: 22px 0 0 0; }
.fp-lv-3 { margin: 18px 0 0 0; }
.fp-lv-4, .fp-lv-5, .fp-lv-6 { margin: 14px 0 0 0; }

/* 标题：论文字体（宋体族），章带分隔线 */
.fp-title {
  font-family: 'Source Han Serif SC', 'Noto Serif CJK SC', 'Songti SC',
               'SimSun', Georgia, serif;
  color: var(--text-primary);
}
.fp-lv-1 > .fp-title {
  font-size: 22px; font-weight: 700; margin: 0 0 16px;
  padding-bottom: 10px; border-bottom: 2px solid var(--accent-border);
}
.fp-lv-2 > .fp-title { font-size: 16.5px; font-weight: 650; margin: 0 0 10px; }
.fp-lv-3 > .fp-title { font-size: 14.8px; font-weight: 650; margin: 0 0 8px; }
.fp-lv-4 > .fp-title,
.fp-lv-5 > .fp-title,
.fp-lv-6 > .fp-title { font-size: 14px; font-weight: 650; margin: 0 0 8px; }

/* 正文：论文字体、两端对齐、首行缩进 */
.fp-body {
  font-family: 'Source Han Serif SC', 'Noto Serif CJK SC', 'Songti SC',
               'SimSun', Georgia, serif;
  font-size: 14.5px; line-height: 2.05; color: var(--text-primary);
  text-align: justify; word-break: break-word;
}
.fp-body :deep(p) { margin: 0 0 14px; text-indent: 2em; }
.fp-body :deep(h1), .fp-body :deep(h2), .fp-body :deep(h3),
.fp-body :deep(h4), .fp-body :deep(h5), .fp-body :deep(h6) {
  font-family: 'Source Han Serif SC', 'Noto Serif CJK SC', 'Songti SC',
               'SimSun', Georgia, serif;
  font-weight: 650; margin: 18px 0 8px; text-indent: 0;
}
.fp-body :deep(h2) { font-size: 17px; }
.fp-body :deep(h3) { font-size: 15.5px; }
.fp-body :deep(h4), .fp-body :deep(h5), .fp-body :deep(h6) { font-size: 14.5px; }
.fp-body :deep(ul), .fp-body :deep(ol) { margin: 0 0 14px; padding-left: 2.4em; }
.fp-body :deep(li) { margin: 4px 0; }
.fp-body :deep(li p) { text-indent: 0; margin: 0 0 6px; }
.fp-body :deep(blockquote) {
  margin: 0 0 14px; padding: 6px 14px; color: var(--text-secondary);
  border-left: 3px solid var(--accent-border); background: var(--accent-soft);
}
.fp-body :deep(blockquote p) { text-indent: 0; }
.fp-body :deep(pre) {
  background: var(--bg-input); padding: 12px 14px; border-radius: var(--radius-sm);
  overflow-x: auto; margin: 8px 0 14px; line-height: 1.7; text-indent: 0;
}
.fp-body :deep(code) { font-family: var(--font-mono); font-size: 12.5px; }
.fp-body :deep(strong) { font-weight: 700; }
.fp-body :deep(em) { font-style: italic; }
.fp-body :deep(table) {
  width: 100%; border-collapse: collapse; margin: 8px 0 16px;
  font-size: 12.5px; font-family: var(--font-sans); text-indent: 0;
}
.fp-body :deep(th), .fp-body :deep(td) {
  border: 1px solid var(--border-strong); padding: 7px 10px;
  text-align: left; vertical-align: top;
}
.fp-body :deep(th) { background: var(--bg-soft); font-weight: 650; }
.fp-body :deep(.cite-mark) { color: var(--accent); font-weight: 600; }
.fp-body :deep(.data-mark) {
  background: rgba(245, 158, 11, 0.18); color: #f59e0b;
  font-weight: 600; padding: 1px 5px; border-radius: var(--radius-xs);
}
</style>
