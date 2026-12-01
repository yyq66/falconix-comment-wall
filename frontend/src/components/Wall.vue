<script setup lang="ts">
import { computed, nextTick, onMounted, onBeforeUnmount, onUpdated, ref } from 'vue'
import { api, ApiError, type Board, type Note, type User } from '../api'
import Icon from './Icon.vue'
import NoteEditor from './NoteEditor.vue'
import { useRealtime, type MovePreview } from '../useRealtime'

const props = defineProps<{ user: User }>()
const emit = defineEmits<{ expired: []; notify: [text: string]; members: [value: User[]] }>()
const board = ref<Board>({ revision: -1, comments: [] })
const pending = ref(true)
const loadError = ref('')
const tool = ref<'add' | 'select' | 'drag'>('select')
const editorOpen = ref(false)
const selected = ref<Note | null>(null)
const position = ref({ x: 400, y: 250 })
const viewport = ref<HTMLDivElement>()
const width = ref(1748)
const height = ref(1010)
const organized = ref(false)
const showOverview = ref(false)
const noteHeights = ref<Record<string, number>>({})
const sentimentColors: Record<string, string> = { positive: '#dffce5', neutral: '#f5f6fa', negative: '#ffe8ef' }
const categories = [{ key: 'positive', label: '正向' }, { key: 'neutral', label: '中性' }, { key: 'negative', label: '负面' }]
const summary = computed(() => {
  const total = board.value.comments.length
  const values = categories.map(c => ({ ...c, count: board.value.comments.filter(n => n.sentiment === c.key).length, percent: 0 }))
  if (total) {
    values.forEach(v => v.percent = Math.floor(v.count * 100 / total))
    const remainder = 100 - values.reduce((sum, v) => sum + v.percent, 0)
    const ranked = [...values].sort((a, b) => (b.count * 100 / total % 1) - (a.count * 100 / total % 1))
    ranked.slice(0, remainder).forEach(v => v.percent++)
  }
  return values
})
const scale = computed(() => Math.min(1, Math.max(.72, width.value / 1748)))
const arrangedCategories = computed(() => categories.filter(c => board.value.comments.some(n => n.sentiment === c.key)))
const arrangedWidth = computed(() => Math.max(1, arrangedCategories.value.length) * 300 + Math.max(0, arrangedCategories.value.length - 1) * 70)
const arrangedCanvasWidth = computed(() => Math.max(arrangedWidth.value + 80, width.value / scale.value))
const arrangedPositions = computed(() => {
  const result: Record<string, { x: number; y: number }> = {}
  const left = (arrangedCanvasWidth.value - arrangedWidth.value) / 2
  arrangedCategories.value.forEach((category, index) => {
    let y = 120
    board.value.comments.filter(n => n.sentiment === category.key).forEach(note => {
      result[note.id] = { x: left + index * 370, y }
      y += (noteHeights.value[note.id] || 220) + 36
    })
  })
  return result
})
const previews = ref<Record<string, { x: number; y: number; version: number; dragId: string; seen: number }>>({})
function notePosition(note: Note) { return organized.value ? arrangedPositions.value[note.id] || note : dragging.value === note.id || busyMoves.value.has(note.id) ? note : previews.value[note.id] || note }
const worldWidth = computed(() => organized.value ? arrangedCanvasWidth.value : Math.max(1748, width.value / scale.value + 400, ...board.value.comments.map(n => notePosition(n).x + 360)))
const worldHeight = computed(() => Math.max(1010, height.value / scale.value + 400, ...board.value.comments.map(n => notePosition(n).y + (noteHeights.value[n.id] || 360) + 160)))
const savedAt = computed(() => Math.max(0, ...board.value.comments.map(n => n.updated_at)))
const busyLikes = ref(new Set<string>())
const busyMoves = ref(new Set<string>())
const dragging = ref<string | null>(null)
const spacePressed = ref(false)
const panning = ref(false)
let pan: { pointerId: number; startX: number; startY: number; left: number; top: number; moved: boolean } | null = null
let suppressClickUntil = 0
let freeView = { left: 0, top: 0 }
let drag: { id: string; startX: number; startY: number; x: number; y: number; version: number; dragId: string } | null = null
let previewTimer: ReturnType<typeof setInterval> | undefined
let expiryTimer: ReturnType<typeof setInterval> | undefined
const { status, reconnect, sendPreview } = useRealtime({
  board: value => { applyBoard(value); pending.value = false; loadError.value = '' },
  members: value => emit('members', value),
  expired: () => emit('expired'),
  preview: receivePreview,
  resetPreviews: () => { previews.value = {} },
})
let observer: ResizeObserver | undefined
onMounted(() => {
  load()
  expiryTimer = setInterval(() => {
    for (const [id, preview] of Object.entries(previews.value)) if (Date.now() - preview.seen > 3500) delete previews.value[id]
  }, 500)
  observer = new ResizeObserver(entries => {
    width.value = entries[0]?.contentRect.width || 1748
    height.value = entries[0]?.contentRect.height || 1010
  })
  if (viewport.value) observer.observe(viewport.value)
  window.addEventListener('keydown', pressSpace)
  window.addEventListener('keyup', releaseSpace)
  window.addEventListener('blur', blurCanvas)
})
onBeforeUnmount(() => {
  observer?.disconnect()
  cancelDrag()
  clearInterval(expiryTimer)
  resetPan()
  window.removeEventListener('keydown', pressSpace)
  window.removeEventListener('keyup', releaseSpace)
  window.removeEventListener('blur', blurCanvas)
})
onUpdated(() => {
  const next = { ...noteHeights.value }
  let changed = false
  viewport.value?.querySelectorAll<HTMLElement>('.sticky').forEach(el => {
    const id = el.dataset.noteId!
    if (Math.abs((next[id] || 0) - el.offsetHeight) > 1) { next[id] = el.offsetHeight; changed = true }
  })
  if (changed) noteHeights.value = next
})
async function load() {
  pending.value = true; loadError.value = ''
  try { applyBoard(await api<Board>('/board')) }
  catch (e) { if (e instanceof ApiError && e.status === 401) emit('expired'); else loadError.value = (e as Error).message }
  finally { pending.value = false }
}
function applyBoard(value: Board) {
  if (value.revision < board.value.revision) return
  const current = drag && board.value.comments.find(n => n.id === drag!.id)
  if (current) value.comments = value.comments.map(note => note.id === current.id ? { ...note, x: current.x, y: current.y } : note)
  value.comments = value.comments.map(note => {
    const local = busyMoves.value.has(note.id) && board.value.comments.find(n => n.id === note.id && n.position_version === note.position_version)
    return local ? { ...note, x: local.x, y: local.y } : note
  })
  for (const [id, preview] of Object.entries(previews.value)) if (!value.comments.some(n => n.id === id && n.position_version === preview.version)) delete previews.value[id]
  board.value = value
  if (drag && !value.comments.some(n => n.id === drag!.id)) { drag = null; dragging.value = null }
  if (selected.value && editorOpen.value && !value.comments.some(n => n.id === selected.value!.id)) {
    editorOpen.value = false; selected.value = null; tool.value = 'select'
    emit('notify', '贴纸已删除，评论墙已同步')
  }
}
function receivePreview(value: MovePreview) {
  if (value.type === 'move_cancel') {
    if (previews.value[value.id]?.dragId === value.drag_id) delete previews.value[value.id]
    return
  }
  const note = board.value.comments.find(n => n.id === value.id)
  if (!note || note.position_version !== value.position_version || !Number.isFinite(value.x) || !Number.isFinite(value.y)) return
  previews.value[value.id] = { x: value.x!, y: value.y!, version: value.position_version!, dragId: value.drag_id, seen: Date.now() }
}
function publishDrag() {
  if (!drag) return
  const note = board.value.comments.find(n => n.id === drag!.id)
  if (note) sendPreview({ type: 'move_preview', id: note.id, drag_id: drag.dragId, x: note.x, y: note.y, position_version: drag.version })
}
function addAt(event: MouseEvent) {
  if (tool.value !== 'add' || pending.value) return
  const rect = (event.currentTarget as HTMLElement).getBoundingClientRect()
  position.value = { x: Math.max(0, Math.min(5000, (event.clientX - rect.left) / scale.value)), y: Math.max(80, Math.min(5000, (event.clientY - rect.top) / scale.value)) }
  selected.value = null; editorOpen.value = true
}
function openNote(note: Note) { if (tool.value !== 'select') return; selected.value = { ...note }; editorOpen.value = true }
function saved(value: Board) { applyBoard(value); editorOpen.value = false; tool.value = 'select'; emit('notify', selected.value ? '修改已保存' : '你的想法已贴上墙') }
function deleted(value: Board) { applyBoard(value); editorOpen.value = false; selected.value = null; tool.value = 'select'; emit('notify', '贴纸已删除，评论墙已同步') }
async function toggleOrganized() {
  resetPan()
  if (!organized.value) {
    freeView = { left: viewport.value?.scrollLeft || 0, top: viewport.value?.scrollTop || 0 }
    organized.value = true; tool.value = 'select'
    await nextTick()
    viewport.value?.scrollTo(0, 0)
  } else {
    organized.value = false; tool.value = 'select'
    await nextTick()
    viewport.value?.scrollTo(freeView.left, freeView.top)
  }
}
async function chooseTool(value: 'add' | 'select' | 'drag') {
  if (value !== 'select' && organized.value) {
    organized.value = false
    await nextTick()
    viewport.value?.scrollTo(freeView.left, freeView.top)
  }
  tool.value = value
}
const formatTime = (time: number) => new Date(time).toLocaleString('zh-CN', { hour12: false }).replaceAll('/', '-')
async function like(note: Note) {
  if (busyLikes.value.has(note.id)) return
  busyLikes.value.add(note.id)
  try { applyBoard(await api<Board>(`/comments/${note.id}/like`, { method: 'PUT', body: JSON.stringify({ liked: !note.liked_by.includes(props.user.id) }) })) }
  catch (e) { emit('notify', (e as Error).message) }
  finally { busyLikes.value.delete(note.id) }
}
function startDrag(event: PointerEvent, note: Note) {
  if (spacePressed.value || tool.value !== 'drag' || note.author.id !== props.user.id || event.button !== 0 || busyMoves.value.has(note.id) || (event.target as HTMLElement).closest('button')) return
  event.preventDefault()
  const target = event.currentTarget as HTMLElement
  target.setPointerCapture(event.pointerId)
  drag = { id: note.id, startX: event.clientX, startY: event.clientY, x: note.x, y: note.y, version: note.position_version, dragId: crypto.randomUUID() }
  dragging.value = note.id
  clearInterval(previewTimer)
  previewTimer = setInterval(publishDrag, 80)
}
function moveDrag(event: PointerEvent) {
  if (!drag) return
  const note = board.value.comments.find(n => n.id === drag!.id)
  if (!note) return
  note.x = Math.max(0, Math.min(5000, drag.x + (event.clientX - drag.startX) / scale.value))
  note.y = Math.max(80, Math.min(5000, drag.y + (event.clientY - drag.startY) / scale.value))
}
async function persistPosition(note: Note, version: number) {
  busyMoves.value.add(note.id)
  try { applyBoard(await api<Board>(`/comments/${note.id}/position`, { method: 'PATCH', body: JSON.stringify({ x: Math.round(note.x), y: Math.round(note.y), position_version: version }) })) }
  catch (e) { emit('notify', (e as Error).message); await load() }
  finally { busyMoves.value.delete(note.id) }
}
function endDrag(event: PointerEvent) {
  if (!drag) return
  const current = drag; drag = null; dragging.value = null
  clearInterval(previewTimer)
  const target = event.currentTarget as HTMLElement
  if (target.hasPointerCapture(event.pointerId)) target.releasePointerCapture(event.pointerId)
  const note = board.value.comments.find(n => n.id === current.id)
  if (note && (Math.abs(note.x - current.x) > 1 || Math.abs(note.y - current.y) > 1)) {
    persistPosition(note, current.version).finally(() => sendPreview({ type: 'move_cancel', id: current.id, drag_id: current.dragId }))
  } else sendPreview({ type: 'move_cancel', id: current.id, drag_id: current.dragId })
}
function cancelDrag() {
  clearInterval(previewTimer)
  if (!drag) return
  sendPreview({ type: 'move_cancel', id: drag.id, drag_id: drag.dragId })
  delete previews.value[drag.id]
  const note = board.value.comments.find(n => n.id === drag!.id)
  if (note) { note.x = drag.x; note.y = drag.y }
  drag = null; dragging.value = null
}
function pressSpace(event: KeyboardEvent) {
  const target = event.target as HTMLElement
  if (event.code !== 'Space' || editorOpen.value || drag || event.ctrlKey || event.metaKey || event.altKey || target?.closest('input, textarea, select, [contenteditable="true"]') || (target?.closest('button, a') && !target.closest('.wall-tools'))) return
  event.preventDefault()
  spacePressed.value = true
}
function releaseSpace(event: KeyboardEvent) {
  if (event.code === 'Space') spacePressed.value = false
}
function startPan(event: PointerEvent) {
  suppressClickUntil = 0
  if (event.button !== 0 || !event.isPrimary || drag || pan || (tool.value !== 'drag' && !spacePressed.value) || (event.target as HTMLElement).closest('button, input, textarea, [contenteditable="true"]')) return
  const target = viewport.value!
  event.preventDefault()
  target.setPointerCapture(event.pointerId)
  pan = { pointerId: event.pointerId, startX: event.clientX, startY: event.clientY, left: target.scrollLeft, top: target.scrollTop, moved: false }
  panning.value = true
}
function movePan(event: PointerEvent) {
  if (!pan || event.pointerId !== pan.pointerId || !viewport.value) return
  const dx = event.clientX - pan.startX, dy = event.clientY - pan.startY
  if (Math.hypot(dx, dy) > 4) pan.moved = true
  if (!pan.moved) return
  viewport.value.scrollLeft = pan.left - dx
  viewport.value.scrollTop = pan.top - dy
}
function endPan(event: PointerEvent) {
  if (pan?.pointerId === event.pointerId) resetPan(false)
}
function resetPan(clearSpace = true) {
  const current = pan
  pan = null; panning.value = false
  if (current) {
    if (current.moved) suppressClickUntil = performance.now() + 300
    if (viewport.value?.hasPointerCapture(current.pointerId)) viewport.value.releasePointerCapture(current.pointerId)
  }
  if (clearSpace) spacePressed.value = false
}
function blurCanvas() { resetPan(); cancelDrag() }
function guardPanClick(event: MouseEvent) {
  if (spacePressed.value || panning.value || performance.now() < suppressClickUntil) {
    event.preventDefault()
    event.stopPropagation()
  }
}
function nudge(event: KeyboardEvent, note: Note) {
  if (tool.value !== 'drag' || note.author.id !== props.user.id || busyMoves.value.has(note.id)) return
  if (!['ArrowUp','ArrowDown','ArrowLeft','ArrowRight'].includes(event.key)) return
  event.preventDefault()
  const step = event.shiftKey ? 50 : 10
  note.x = Math.max(0, Math.min(5000, note.x + (event.key === 'ArrowLeft' ? -step : event.key === 'ArrowRight' ? step : 0)))
  note.y = Math.max(80, Math.min(5000, note.y + (event.key === 'ArrowUp' ? -step : event.key === 'ArrowDown' ? step : 0)))
  persistPosition(note, note.position_version)
}
</script>

<template>
  <div class="board-area">
    <div ref="viewport" class="board-scroll" :class="[`tool-${tool}`, { 'space-pan': spacePressed, panning, 'organized-view': organized }]" @pointerdown="startPan" @pointermove="movePan" @pointerup="endPan" @pointercancel="endPan" @lostpointercapture="endPan" @click.capture="guardPanClick">
      <div class="world-sizer" :style="{ width: `${worldWidth * scale}px`, height: `${worldHeight * scale}px` }">
        <div class="world" aria-label="评论画布" :style="{ width: `${worldWidth}px`, height: `${worldHeight}px`, transform: `scale(${scale})` }" @click.self="addAt">
          <article v-for="note in board.comments" :key="note.id" class="sticky" :class="{ draggable: tool === 'drag' && note.author.id === user.id, dragging: dragging === note.id }" :style="{ left: `${notePosition(note).x}px`, top: `${notePosition(note).y}px`, transform: `rotate(${organized ? 0 : note.rotation}deg)`, background: sentimentColors[note.sentiment] || sentimentColors.neutral }" :data-note-id="note.id" :data-sentiment="note.sentiment" tabindex="0" :aria-label="`${note.author.name}的贴纸：${note.text}`" @click.stop="openNote(note)" @keydown.enter.prevent="openNote(note)" @keydown="nudge($event, note)" @pointerdown="startDrag($event, note)" @pointermove="moveDrag" @pointerup="endDrag" @pointercancel="cancelDrag">
            <span class="tape" aria-hidden="true" :style="{ background: ['#ffca8e', '#9dd3ff', '#ffe68c', '#9df4ec'][note.id.charCodeAt(note.id.length - 1)! % 4] }" />
            <div class="note-body" v-html="note.content_html" />
            <footer class="note-meta"><img :src="note.author.avatar" alt="" class="note-avatar" /><div class="note-author"><span>{{ note.author.name }}</span><time :datetime="new Date(note.created_at).toISOString()">{{ formatTime(note.created_at) }}</time></div><button class="like-button" :class="{ liked: note.liked_by.includes(user.id) }" :aria-label="`${note.liked_by.includes(user.id) ? '取消点赞' : '点赞'}·${note.author.name}的贴纸`" :aria-pressed="note.liked_by.includes(user.id)" :disabled="busyLikes.has(note.id)" @pointerdown.stop @click.stop="like(note)"><Icon :name="note.liked_by.includes(user.id) ? 'heart-fill' : 'heart'" :size="16" /><span v-if="note.liked_by.length">{{ note.liked_by.length }}</span></button></footer>
          </article>
        </div>
      </div>
    </div>
    <section v-if="showOverview" class="emotion-overview" aria-label="情绪概览">
      <div class="emotion-bar" :class="{ empty: !board.comments.length }" role="img" :aria-label="summary.map(s => `${s.label}${s.count}条，占${s.percent}%`).join('；')"><span v-for="item in summary.filter(s => s.count)" :key="item.key" :class="item.key" :style="{ flex: item.count }" :title="`${item.label}：${item.count}条，${item.percent}%`">{{ item.percent < 6 ? '' : item.percent < 18 ? `${item.percent}%` : `${item.label}${item.percent}%` }}</span><span v-if="!board.comments.length">暂无评论</span></div>
      <div class="overview-caption"><span>共 {{ board.comments.length }} 条建议</span><button aria-label="收起情绪概览" @click="showOverview = false">收起概览</button></div>
    </section>
    <template v-else><p class="wall-count">共反馈 <strong>{{ board.comments.length }}</strong> 条建议</p><button class="overview-toggle" @click="showOverview = true">情绪概览</button></template>
    <p class="save-status" :class="{ disconnected: status !== 'online' }"><span class="connection-dot" /><span v-if="status === 'online'"><span v-if="savedAt" class="sync-time">{{ formatTime(savedAt) }} </span>已同步</span><span v-else>{{ status === 'connecting' ? '正在连接…' : '连接中断，正在重连…' }}</span><button v-if="status === 'offline'" @click="reconnect">重试</button></p>
    <p v-if="pending" class="boot-state">正在读取评论墙…</p>
    <div v-if="loadError" class="load-error" role="alert">{{ loadError }} <button @click="load">重新连接</button></div>
    <div v-if="!pending && !loadError && !board.comments.length" class="empty-wall"><p>这里，等你的第一个想法。</p><span>选择下方「新增」，再点击画布。</span></div>
    <nav class="wall-tools" aria-label="画布工具"><button :class="{ active: tool === 'add' }" title="新增贴纸 · 点击画布选择位置" aria-label="新增贴纸" :aria-pressed="tool === 'add'" @click="chooseTool('add')"><Icon name="add" /></button><button :class="{ active: tool === 'select' }" title="鼠标选择 · 点击贴纸查看或编辑" aria-label="鼠标选择" :aria-pressed="tool === 'select'" @click="chooseTool('select')"><Icon name="cursor" /></button><button :class="{ active: tool === 'drag' }" title="拖动画布或自己的贴纸 · 按住空格可从任意贴纸平移画布" aria-label="拖动贴纸" :aria-pressed="tool === 'drag'" @click="chooseTool('drag')"><Icon name="hand" /></button><button class="organize-button" :aria-pressed="organized" :title="organized ? '恢复共享的自由布局' : '按情绪分列，仅整理我的视图'" @click="toggleOrganized"><span aria-hidden="true">✦</span>{{ organized ? '还原布局' : '智能整理' }}</button></nav>
    <div v-if="tool === 'add' && !spacePressed" class="tool-hint" role="status">点击画布，贴下一个新想法</div>
    <div v-if="spacePressed" class="tool-hint" role="status">拖动画布，松开空格恢复工具</div>
    <div v-else-if="tool === 'drag'" class="tool-hint" role="status">拖动空白处浏览 · 拖动自己的贴纸移动位置 · 空格拖动画布</div>
    <div v-if="width < 768 && tool === 'select' && !editorOpen" class="mobile-canvas-hint">左右滑动，浏览整面评论墙</div>
    <NoteEditor v-if="editorOpen" :user="props.user" :note="selected" :position="position" :readonly="!!selected && selected.author.id !== user.id" @close="editorOpen = false" @saved="saved" @deleted="deleted" />
  </div>
</template>
