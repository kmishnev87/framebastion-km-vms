package ru.kmvms.mobile.archive

import org.json.JSONObject
import java.io.File
import java.io.IOException

internal data class VerifiedArchiveDownload(val bytes: Long, val name: String, val sha256: String?)
internal class ArchiveDownloadNameOccupied : IOException()

internal interface ArchiveDownloadDestination {
    val needsChecksum: Boolean
    fun prepare(): String
    fun target(key: String): ArchiveDownloadTarget
    fun intendedName(download: VerifiedArchiveDownload, collision: Int): String
    fun publish(key: String, intendedName: String, download: VerifiedArchiveDownload, checkActive: () -> Unit): String
    fun discardPending(key: String?)
}

/**
 * The state is owned by one WorkManager UUID. Keep the verified intent across
 * stop/restart and retain the success receipt until WorkManager is terminal.
 * A retry after the storage operation observes it instead of copying again.
 */
internal class ArchiveDownloadJournal(
    private val journal: File,
    private val destination: ArchiveDownloadDestination,
) {
    private data class State(
        val target: String,
        val verified: VerifiedArchiveDownload? = null,
        val intent: String? = null,
        val collision: Int = 0,
        val published: String? = null,
    )

    private fun read(): State? {
        if (!journal.exists()) return null
        if (!journal.isFile || journal.length() !in 1..4096) throw ArchiveDownloadStorage()
        try {
            val saved = JSONObject(journal.readText())
            if (saved.getInt("version") != 1) throw ArchiveDownloadStorage()
            val key = saved.getString("target").takeIf(String::isNotBlank) ?: throw ArchiveDownloadStorage()
            val published = if (saved.has("published")) nameForDownloads(saved.getString("published")) else null
            if (!saved.has("bytes")) {
                if (published != null) throw ArchiveDownloadStorage()
                return State(key)
            }
            val size = saved.getLong("bytes").takeIf { it > 0 } ?: throw ArchiveDownloadStorage()
            val name = nameForDownloads(saved.getString("name"))
            val hash = if (saved.has("sha256")) saved.getString("sha256").takeIf { it.matches(SHA256) }
                ?: throw ArchiveDownloadStorage() else null
            if (destination.needsChecksum && hash == null) throw ArchiveDownloadStorage()
            val intent = nameForDownloads(saved.getString("intent"))
            val collision = saved.getInt("collision").takeIf { it in 0..MAX_COLLISIONS } ?: throw ArchiveDownloadStorage()
            return State(key, VerifiedArchiveDownload(size, name, hash), intent, collision, published)
        } catch (_: org.json.JSONException) {
            throw ArchiveDownloadStorage()
        } catch (_: IllegalArgumentException) {
            throw ArchiveDownloadStorage()
        }
    }

    private fun save(state: State) {
        val data = JSONObject().put("version", 1).put("target", state.target)
        state.verified?.let {
            data.put("bytes", it.bytes).put("name", it.name).put("intent", state.intent).put("collision", state.collision)
            if (it.sha256 != null) data.put("sha256", it.sha256)
        }
        state.published?.let { data.put("published", it) }
        writeArchiveCheckpoint(journal, data.toString())
    }

    fun openTransfer(metadata: File): ArchiveDownloadTransfer {
        val state = read() ?: State(destination.prepare()).also(::save)
        if (state.verified != null) throw ArchiveDownloadStorage()
        return ArchiveDownloadTransfer(destination.target(state.target), metadata, destination.needsChecksum)
    }

    fun seal(bytes: Long, name: String, sha256: String?) {
        val state = read() ?: throw ArchiveDownloadStorage()
        if (state.verified != null || bytes <= 0 || destination.target(state.target).size() != bytes ||
            destination.needsChecksum && sha256?.matches(SHA256) != true) throw ArchiveDownloadStorage()
        val download = VerifiedArchiveDownload(bytes, nameForDownloads(name), sha256)
        save(state.copy(verified = download, intent = destination.intendedName(download, 0)))
    }

    fun publishIfReady(checkActive: () -> Unit): String? {
        var state = read() ?: return null
        state.published?.let { return it }
        val download = state.verified ?: return null
        while (true) {
            checkActive()
            val name = try {
                destination.publish(state.target, checkNotNull(state.intent), download, checkActive)
            } catch (_: ArchiveDownloadNameOccupied) {
                if (state.collision >= MAX_COLLISIONS) throw ArchiveDownloadStorage()
                val collision = state.collision + 1
                state = state.copy(collision = collision, intent = destination.intendedName(download, collision))
                save(state)
                continue
            }
            save(state.copy(published = name))
            return name
        }
    }

    fun discardPending() {
        val state = runCatching { read() }.getOrNull()
        if (state?.published == null) destination.discardPending(state?.target)
    }

    private companion object {
        const val MAX_COLLISIONS = 999
        val SHA256 = Regex("[0-9a-f]{64}")
    }
}
