package ru.kmvms.mobile.archive

import kotlinx.coroutines.*
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.asStateFlow
import kotlinx.coroutines.flow.update
import kotlinx.coroutines.sync.Mutex
import kotlinx.coroutines.sync.withLock
import java.time.LocalDate
import java.time.ZoneId
import java.time.ZoneOffset

data class ArchiveBrowserState(val cameras: List<ArchiveCamera> = emptyList(), val exportable: List<ArchiveCamera> = emptyList(),
                               val items: List<Recording> = emptyList(), val total: Int = 0, val more: Boolean = false,
                               val loading: Boolean = false, val failed: Boolean = false, val zone: ZoneId = ZoneOffset.UTC)

class ArchiveBrowser(private val api: ArchiveApi) {
    private data class Selection(val camera: String?, val day: LocalDate?)
    private data class Pages(val selection: Selection, val offset: Int, val total: Int, val revision: String?)

    private val scope = CoroutineScope(SupervisorJob() + Dispatchers.Main.immediate)
    private val mutable = MutableStateFlow(ArchiveBrowserState())
    val state = mutable.asStateFlow()
    private var request: Job? = null
    private var generation = 0
    private var camera: String? = null
    private var day: LocalDate? = null
    private var loaded: Pages? = null
    private val optionsLock = Mutex()
    private var optionsLoaded = false
    private suspend fun ensureOptions() = optionsLock.withLock {
        if (!optionsLoaded) {
            val options = api.options()
            mutable.update { it.copy(cameras = options.cameras, exportable = options.exportable) }
            optionsLoaded = true
        }
    }
    init { scope.launch {
        try { ensureOptions() }
        catch (cancelled: CancellationException) { throw cancelled }
        catch (_: Exception) { mutable.update { it.copy(failed = true) } }
    } }
    fun search(camera: String?, day: LocalDate?) {
        this.camera = camera; this.day = day; load(append = false)
    }
    fun more() { if (!mutable.value.loading && mutable.value.more) load(append = true) }
    fun refresh() = load(append = false)
    private fun load(append: Boolean) {
        val selection = Selection(camera, day)
        val previous = if (append) loaded?.takeIf { it.selection == selection } ?: return else null
        request?.cancel(); val own = ++generation
        val offset = previous?.offset ?: 0
        mutable.update { it.copy(loading = true, failed = false) }
        request = scope.launch {
            try {
                // A restored selection can arrive before the new browser's catalog.
                // Never reinterpret its stable ID token as a legacy camera name.
                ensureOptions()
                val selected = mutable.value.cameras.find { it.value == selection.camera }
                val name = selected?.name ?: selection.camera
                val id = selected?.takeIf { it.filterById }?.id
                var page = api.list(name, selection.day, offset, id, summaryRevision = previous?.revision)
                if (own != generation) return@launch
                val reused = previous?.takeIf { it.revision != null && it.revision == page.summaryRevision }?.total
                if (page.total == null && reused == null && previous?.revision != null) {
                    // A mixed-version server may omit the old revision. Ask
                    // it explicitly for totals, never guess from page length.
                    page = api.list(name, selection.day, offset, id)
                }
                val total = page.total ?: reused ?: error("Recordings summary missing")
                if (own != generation) return@launch
                loaded = Pages(selection, offset + page.items.size, total, page.summaryRevision)
                mutable.update { it.copy(items = if (append) (it.items+page.items).distinctBy { row -> row.identityKey } else page.items,
                    total = total, more = page.more && page.items.isNotEmpty(), zone = page.zone, loading = false) }
            } catch (cancelled: CancellationException) { throw cancelled }
            catch (_: Exception) { if (own == generation) mutable.update { it.copy(loading = false, failed = true) } }
        }
    }
    fun close() { scope.cancel() }
    internal suspend fun awaitClosed() { scope.coroutineContext[Job]?.join() }
}
