<script setup>
import { computed } from 'vue'
import { snapshotNotice } from './organizer.mjs'
const props = defineProps({snapshot:Object})
const notice = computed(() => snapshotNotice(props.snapshot))
</script>
<template>
  <p v-if="notice" :class="notice.stale ? 'lso-alert warn lso-snapshot' : 'lso-hint lso-snapshot'" role="status">{{notice.text}}</p>
</template>
