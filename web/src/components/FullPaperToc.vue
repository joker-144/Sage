<script setup>
/**
 * 完整版论文的目录节点（递归）。
 *
 * 目录需与正文层级一致（章 → 节 → 小节），
 * 用递归组件渲染可自然支持任意深度。
 */
defineProps({
  node: { type: Object, required: true },
  depth: { type: Number, default: 1 },
})
</script>

<template>
  <li class="toc-item">
    <a class="toc-link" :class="'toc-l' + Math.min(depth, 4)" :href="'#full-' + node.key">
      {{ node.title }}
    </a>
    <ul v-if="node.children && node.children.length" class="toc-sub">
      <FullPaperToc
        v-for="child in node.children"
        :key="child.key"
        :node="child"
        :depth="depth + 1"
      />
    </ul>
  </li>
</template>

<style scoped>
.toc-item { list-style: none; }
.toc-sub { list-style: none; margin: 1px 0 4px; padding-left: 15px; }
.toc-link {
  display: inline-block; color: var(--text-secondary); text-decoration: none;
  font-size: 13px; line-height: 1.85; transition: color var(--transition);
}
.toc-link:hover { color: var(--accent); }
.toc-l1 { font-weight: 600; color: var(--text-primary); font-size: 13.5px; }
.toc-l2 { color: var(--text-muted); font-size: 12.5px; }
.toc-l3, .toc-l4 { color: var(--text-faint); font-size: 12px; }
</style>
