<script setup>
import { ref } from 'vue'
import { displayValue } from './organizer.mjs'
defineProps({ items:Array, unassigned:Boolean })
const open = ref(false)
</script>
<template>
  <details v-if="items?.length" class="lso-attachments" @toggle="open=$event.currentTarget.open">
    <summary>{{ unassigned ? '未归属附件' : '附件' }}（{{ items.length }}）</summary>
    <div v-if="open" class="lso-attachment-list">
      <dl v-for="(item,i) in items" :key="i">
        <dt>源文件</dt><dd>{{ item.rel }}</dd>
        <template v-if="unassigned"><dt>原因</dt><dd>{{ displayValue(item.reason) }}</dd></template>
        <template v-else><dt>目标路径</dt><dd>{{ item.dest }}</dd></template>
      </dl>
    </div>
  </details>
</template>
