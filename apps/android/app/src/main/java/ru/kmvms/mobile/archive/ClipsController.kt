package ru.kmvms.mobile.archive

import kotlinx.coroutines.*
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.asStateFlow
import kotlinx.coroutines.flow.update
import ru.kmvms.mobile.data.NasException
import java.time.OffsetDateTime
import java.util.UUID

data class ClipsState(val items: List<Clip> = emptyList(), val more: Boolean = false, val loading: Boolean = false,
                      val working: Boolean = false, val limits: ClipLimits? = null, val failures: Int = 0,
                      val submitted: String? = null)

class ClipsController(private val api: ArchiveApi, private val notices: ClipNotices? = null) {
    private val scope = CoroutineScope(SupervisorJob() + Dispatchers.Main.immediate)
    private val mutable = MutableStateFlow(ClipsState())
    val state = mutable.asStateFlow()
    private var foreground = true
    private var generating: String? = null
    private var submission: Pair<List<Any>, String>? = null
    private var focusedId: String? = null
    private var nextOffset = 0
    fun foreground(active: Boolean) { foreground = active }
    init {
        refresh()
        scope.launch { try { val limits = api.limits(); mutable.update { it.copy(limits = limits) } }
            catch (cancelled: CancellationException) { throw cancelled }
            catch (_: Exception) { error() } }
        if (notices != null) scope.launch {
            notices.activity.collect { rows ->
                val byId = rows.associateBy { it.id }
                val visible = mutable.value.items.filter { byId.containsKey(it.id) }
                mutable.update { state -> state.copy(items = state.items.map { clip ->
                    byId[clip.id]?.let { clip.copy(status = it.status, progress = it.progress,
                        canCancel = clip.canCancel && it.status in setOf("queued", "running")) } ?: clip
                }) }
                if (visible.any { clip -> clip.status != byId[clip.id]?.status && byId[clip.id]?.pending == false }) {
                    // Fetch measured size, duration and actions only after state transitions.
                    visible.filter { clip -> clip.status != byId[clip.id]?.status && byId[clip.id]?.pending == false }.forEach { focus(it.id) }
                }
            }
        }
    }
    fun refresh(append: Boolean = false) {
        if (mutable.value.loading) return
        mutable.update { it.copy(loading = true) }
        val offset = if (append) nextOffset else 0
        scope.launch {
            try { val (items,more) = api.clips(offset)
                nextOffset = offset + 30
                mutable.update { state ->
                    val retained = state.items.filter { it.id == focusedId || it.id == state.submitted }
                    val clean = (if(append) state.items + items else items + retained).distinctBy(Clip::id)
                    state.copy(items = clean, more = more)
                } }
            catch (cancelled: CancellationException) { throw cancelled }
            catch (_: Exception) { error() }
            finally { mutable.update { it.copy(loading = false) } }
        }
    }
    fun create(camera: Long, title: String, start: OffsetDateTime, end: OffsetDateTime) = createSelected(listOf(camera), title, start, end)
    fun createSelected(cameras: List<Long>, title: String, start: OffsetDateTime, end: OffsetDateTime) = operation {
        val background = mutable.value.limits?.background == true
        require(cameras.isNotEmpty() && (cameras.size == 1 || (background && mutable.value.limits?.packages == true)))
        // Old NAS versions need the explicit flag only if they advertise it.
        val portableTimeline = cameras.size > 1 && mutable.value.limits?.portableTimeline == true
        val key = listOf(cameras.toList(), title, start, end)
        val requestId = if (background) submission?.takeIf { it.first == key }?.second ?: UUID.randomUUID().toString() else null
        if (requestId != null) { submission = key to requestId; notices?.track(requestId) }
        val clip = try { if (cameras.size == 1) api.createClip(cameras.single(), title, start, end, requestId)
            else api.createPackage(cameras, title, start, end, checkNotNull(requestId), portableTimeline) }
        catch (error: NasException) {
            if (requestId != null && (error.httpStatus ?: 0) in 400..499) notices?.dismiss(requestId)
            throw error
        }
        if (background) {
            submission = null
            mutable.update { it.copy(items = (listOf(clip) + it.items).distinctBy(Clip::id), submitted = clip.id) }
            return@operation
        }
        generating = clip.id
        mutable.update { it.copy(items = listOf(clip)+it.items, submitted = clip.id) }
        generateLegacy(clip)
    }
    fun generate(clip: Clip) = operation {
        generating = clip.id
        generateLegacy(clip)
    }
    private suspend fun generateLegacy(clip: Clip) = coroutineScope {
        val watch = launch {
            while (isActive) {
                delay(5000)
                if (foreground && generating == clip.id) focus(clip.id)
            }
        }
        try {
            val generated = api.generate(clip.id)
            if (generated.status == "done" && !generated.canDownload) api.manifest(clip.id)
        } finally { watch.cancel() }
    }
    fun change(clip: Clip, retry: Boolean) = operation {
        val updated = api.changeClip(clip.id, retry)
        if (retry || updated.status == "cancelling") notices?.track(clip.id) else notices?.dismiss(clip.id)
        mutable.update { state -> state.copy(items = state.items.map { if(it.id == clip.id) updated else it }) }
    }
    fun focus(id: String, keep: Boolean = false) {
        if(keep) focusedId = id
        scope.launch {
            try {
                val row = api.clip(id)
                mutable.update { state -> state.copy(items = if(state.items.any { it.id == row.id })
                    state.items.map { if(it.id == row.id) row else it } else listOf(row) + state.items) }
            } catch (cancelled: CancellationException) { throw cancelled }
            catch (_: Exception) { /* Refresh can recover; keep the list usable. */ }
        }
    }
    fun delete(clip: Clip) = operation {
        api.deleteClip(clip.id)
        if(focusedId == clip.id) focusedId = null
        notices?.dismiss(clip.id)
        mutable.update { it.copy(items = it.items.filterNot { row -> row.id == clip.id }, submitted = it.submitted.takeUnless { id -> id == clip.id }) }
    }
    private fun operation(block: suspend () -> Unit) {
        if (mutable.value.working) return
        mutable.update { it.copy(working = true) }
        scope.launch {
            try { block() }
            catch (cancelled: CancellationException) { throw cancelled }
            catch (_: Exception) { error() }
            finally { generating = null; mutable.update { it.copy(working = false) }; refresh() }
        }
    }
    private fun error() { mutable.update { it.copy(failures = it.failures+1) } }
    fun close() { scope.cancel() }
}
