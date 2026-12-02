package ru.kmvms.mobile.archive

import android.content.Context
import kotlinx.coroutines.CancellationException
import kotlinx.coroutines.delay
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.asStateFlow
import kotlinx.coroutines.flow.collectLatest
import org.json.JSONObject
import java.util.UUID

/** Local receipts, isolated by NAS and user. This does not send surveillance pushes. */
class ClipNotices(context: Context, profileId: String, userId: Long) {
    private val store = context.getSharedPreferences("clip_exports", Context.MODE_PRIVATE)
    private val key = "$profileId/$userId"
    private val waiting = MutableStateFlow(read())
    private val status = MutableStateFlow<List<ClipActivity>>(emptyList())
    val activity = status.asStateFlow()

    private fun read(): Map<String, Long> = runCatching {
        val json = JSONObject(store.getString(key, "{}").orEmpty())
        json.keys().asSequence().mapNotNull { item ->
            val id = runCatching { UUID.fromString(item).toString() }.getOrNull()
            val at = json.optLong(item)
            if (id == item && System.currentTimeMillis() - at < 7L * 86400000) id to at else null
        }.sortedByDescending { it.second }.take(32).toMap()
    }.getOrDefault(emptyMap())

    fun track(id: String) = change(id, true)
    fun dismiss(id: String) = change(id, false)
    private fun change(id: String, keep: Boolean) {
        val entries = read().toMutableMap()
        if (keep) entries[id] = System.currentTimeMillis() else entries.remove(id)
        store.edit().putString(key, JSONObject(entries).toString()).apply()
        waiting.value = entries
        if (!keep) status.value = status.value.filter { it.id != id }
    }

    suspend fun watch(api: ArchiveApi) = waiting.collectLatest { entries ->
        if (entries.isEmpty()) { status.value = emptyList(); return@collectLatest }
        while (true) {
            delay(1800)
            val rows = try { api.activity(entries.keys.take(32)) }
            catch (cancelled: CancellationException) { throw cancelled }
            catch (_: Exception) { delay(25_000); continue }
            status.value = rows
            val finished = rows.filter { !it.pending && !it.ready }
            if (finished.isNotEmpty()) {
                // Publish terminal status to an open list before retiring the receipt.
                delay(500)
                finished.forEach { dismiss(it.id) }
            }
            if (rows.size == entries.size && rows.all { it.ready }) return@collectLatest
            delay(if (rows.any { it.pending }) 3000 else 28_000)
        }
    }
}
