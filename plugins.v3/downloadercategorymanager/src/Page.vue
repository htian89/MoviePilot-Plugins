<script setup>
import Config from './Config.vue'

defineOptions({ inheritAttrs: false })
defineProps({ api: Object, pluginId: String })
const emit = defineEmits(['close'])
</script>

<template>
  <Config :api="api" :plugin-id="pluginId" @close="emit('close')" />
</template>
