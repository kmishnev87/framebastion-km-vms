package ru.kmvms.mobile.archive

import android.content.ContentUris
import android.content.ContentValues
import android.content.Context
import android.media.MediaScannerConnection
import android.net.Uri
import android.os.Build
import android.os.Environment
import android.os.ParcelFileDescriptor
import android.os.StatFs
import android.provider.MediaStore
import java.io.File
import java.io.FileNotFoundException
import java.io.IOException
import java.io.InputStream
import java.nio.file.FileAlreadyExistsException
import java.nio.file.Files
import java.security.MessageDigest
import java.util.UUID
import java.util.concurrent.TimeUnit

internal fun nameForDownloads(value: String): String {
    require(value.isNotBlank() && value !in setOf(".", "..") && '/' !in value && '\\' !in value &&
        value.none { it.code < 32 || it.code == 127 } && value.toByteArray(Charsets.UTF_8).size <= 255)
    return value
}

private fun archiveMime(name: String) = when (name.substringAfterLast('.', "").lowercase()) {
        "mp4", "m4v" -> "video/mp4"
        "mkv" -> "video/x-matroska"
        "zip" -> "application/zip"
        else -> "application/octet-stream"
}

internal fun archiveDownloadDestination(context: Context, id: UUID, filename: String): ArchiveDownloadDestination =
    if (Build.VERSION.SDK_INT >= 29) ArchiveMediaStoreDestination(context, id, filename)
    else {
        @Suppress("DEPRECATION")
        val downloads = Environment.getExternalStoragePublicDirectory(Environment.DIRECTORY_DOWNLOADS)
        ArchiveLegacyDestination(downloads, id) { file ->
            MediaScannerConnection.scanFile(context, arrayOf(file.path), arrayOf(archiveMime(file.name)), null)
        }
    }

@androidx.annotation.RequiresApi(29)
@Suppress("DEPRECATION")
private class ArchiveMediaStoreDestination(
    private val context: Context,
    id: UUID,
    filename: String,
) : ArchiveDownloadDestination {
    private val resolver = context.contentResolver
    private val collection = MediaStore.Downloads.getContentUri(MediaStore.VOLUME_EXTERNAL_PRIMARY)
    private val relativePath = Environment.DIRECTORY_DOWNLOADS + "/"
    private val mime = archiveMime(filename)
    private val pendingName = when (mime) {
        "video/mp4" -> "kmvms-transfer-$id.mp4"
        "video/x-matroska" -> "kmvms-transfer-$id.mkv"
        "application/zip" -> "kmvms-transfer-$id.zip"
        else -> "kmvms-transfer-$id"
    }
    override val needsChecksum = false

    private fun pendingUri(): Uri? {
        val rows = resolver.query(
            MediaStore.setIncludePending(collection),
            arrayOf(MediaStore.Downloads._ID),
            "${MediaStore.Downloads.DISPLAY_NAME} = ? AND ${MediaStore.Downloads.RELATIVE_PATH} = ? AND " +
                "${MediaStore.Downloads.IS_PENDING} = ? AND ${MediaStore.Downloads.OWNER_PACKAGE_NAME} = ?",
            arrayOf(pendingName, relativePath, "1", context.packageName), null,
        ) ?: throw IOException("MediaStore unavailable")
        return rows.use { cursor ->
            if (!cursor.moveToFirst()) return@use null
            val found = ContentUris.withAppendedId(collection, cursor.getLong(0))
            if (cursor.moveToNext()) throw ArchiveDownloadStorage()
            found
        }
    }

    override fun prepare(): String {
        // The UUID is unique to this task. Recover our pending row even if
        // the old process died between insert() and saving the returned URI.
        pendingUri()?.let { return it.toString() }
        return (resolver.insert(collection, ContentValues().apply {
            put(MediaStore.Downloads.DISPLAY_NAME, pendingName)
            put(MediaStore.Downloads.MIME_TYPE, mime)
            put(MediaStore.Downloads.RELATIVE_PATH, relativePath)
            put(MediaStore.Downloads.IS_PENDING, 1)
        }) ?: throw ArchiveDownloadStorage()).toString()
    }

    private fun uri(key: String): Uri = Uri.parse(key).also {
        if (it.scheme != "content" || it.authority != collection.authority ||
            it.pathSegments.size != collection.pathSegments.size + 1 ||
            it.pathSegments.dropLast(1) != collection.pathSegments ||
            it.lastPathSegment?.toLongOrNull()?.let { id -> id > 0 } != true ||
            it.query != null || it.fragment != null) throw ArchiveDownloadStorage()
    }

    private data class Entry(val name: String, val pending: Boolean)

    private fun entry(uri: Uri): Entry? = resolver.query(MediaStore.setIncludePending(uri),
        arrayOf(MediaStore.Downloads.DISPLAY_NAME, MediaStore.Downloads.IS_PENDING, MediaStore.Downloads.OWNER_PACKAGE_NAME),
        null, null, null,
    )?.use {
        if (it.moveToFirst() && it.getString(2) == context.packageName) Entry(it.getString(0), it.getInt(1) == 1) else null
    }

    override fun target(key: String): ArchiveDownloadTarget {
        val uri = uri(key)
        fun fd(mode: String): ParcelFileDescriptor =
            resolver.openFileDescriptor(uri, mode) ?: throw ArchiveDownloadStorage()
        return object : ArchiveDownloadTarget {
            override fun size(): Long {
                // MediaStore can create the row before there is a file on
                // disk. Open the still-pending item for writing once to
                // materialize it; never recreate an absent published file.
                val descriptor = try { fd("r") } catch (error: FileNotFoundException) {
                    if (entry(uri)?.pending != true) throw error
                    fd("rw")
                }
                return descriptor.use { it.statSize.also { size -> if (size < 0) throw ArchiveDownloadStorage() } }
            }
            override fun ensureSpace(additionalBytes: Long) {
                @Suppress("DEPRECATION")
                val primaryVolume = Environment.getExternalStorageDirectory()
                if (additionalBytes > 0L && additionalBytes > availableBytes(primaryVolume)) throw ArchiveDownloadStorage()
            }
            override fun openWrite(): ArchiveDownloadOutput {
                if (entry(uri)?.pending != true) throw ArchiveDownloadStorage()
                val stream = ParcelFileDescriptor.AutoCloseOutputStream(fd("rw"))
                return ArchiveDownloadOutput(stream.channel, stream)
            }
            override fun openRead(): InputStream = ParcelFileDescriptor.AutoCloseInputStream(fd("r"))
        }
    }

    override fun intendedName(download: VerifiedArchiveDownload, collision: Int): String = download.name

    override fun publish(
        key: String, intendedName: String, download: VerifiedArchiveDownload, checkActive: () -> Unit,
    ): String {
        val uri = uri(key)
        val item = entry(uri) ?: throw ArchiveDownloadStorage()
        if (target(key).size() != download.bytes) throw ArchiveDownloadStorage()
        if (item.pending) {
            checkActive()
            resolver.update(uri, ContentValues().apply {
                put(MediaStore.Downloads.DISPLAY_NAME, intendedName)
                put(MediaStore.Downloads.MIME_TYPE, archiveMime(intendedName))
                put(MediaStore.Downloads.IS_PENDING, 0)
            }, null, null)
        }
        // If update committed but the worker died, the saved URI now refers
        // to the published item. It must never be inserted or overwritten.
        return entry(uri)?.takeUnless { it.pending }?.name?.let(::nameForDownloads) ?: throw ArchiveDownloadStorage()
    }

    override fun discardPending(key: String?) {
        val uri = if (key != null) uri(key) else pendingUri() ?: return
        if (entry(uri)?.pending == true) resolver.delete(uri, null, null)
    }
}

internal class ArchiveLegacyDestination(
    private val downloads: File,
    private val id: UUID,
    private val freeBytes: () -> Long = { availableBytes(downloads) },
    private val scan: (File) -> Unit,
) : ArchiveDownloadDestination {
    private val part = File(downloads, ".kmvms-$id.part")
    override val needsChecksum = true

    override fun prepare(): String {
        if (!downloads.isDirectory && !downloads.mkdirs() && !downloads.isDirectory) throw ArchiveDownloadStorage()
        try {
            Files.createFile(part.toPath())
        } catch (_: FileAlreadyExistsException) {
            if (!regularFile(part)) throw ArchiveDownloadStorage()
        }
        return id.toString()
    }

    private fun regularFile(file: File) = file.isFile && !Files.isSymbolicLink(file.toPath())

    override fun target(key: String): ArchiveDownloadTarget {
        if (key != id.toString() || !regularFile(part)) throw ArchiveDownloadStorage()
        return ArchiveLocalDownloadTarget(part, freeBytes)
    }

    override fun intendedName(download: VerifiedArchiveDownload, collision: Int): String {
        if (collision == 0) return download.name
        var stem = download.name.substringBeforeLast('.', download.name).ifEmpty { download.name }
        val extension = download.name.substring(stem.length)
        val suffix = " ($collision)$extension"
        while ((stem + suffix).toByteArray(Charsets.UTF_8).size > 255 && stem.isNotEmpty()) {
            stem = stem.dropLast(Character.charCount(stem.codePointBefore(stem.length)))
        }
        return nameForDownloads(stem + suffix)
    }

    override fun publish(
        key: String, intendedName: String, download: VerifiedArchiveDownload, checkActive: () -> Unit,
    ): String {
        if (key != id.toString()) throw ArchiveDownloadStorage()
        val target = File(downloads, nameForDownloads(intendedName))
        synchronized(LEGACY_PUBLICATION_LOCK) {
            if (part.exists() || Files.isSymbolicLink(part.toPath())) {
                if (!regularFile(part) || part.length() != download.bytes) throw ArchiveDownloadStorage()
                if (target.exists() || Files.isSymbolicLink(target.toPath())) throw ArchiveDownloadNameOccupied()
                checkActive()
                try {
                    // Both names live in the same Downloads directory, so
                    // this does not need a second full copy on Android 8/9.
                    Files.move(part.toPath(), target.toPath())
                } catch (_: FileAlreadyExistsException) {
                    throw ArchiveDownloadNameOccupied()
                }
            } else if (!regularFile(target) || target.length() != download.bytes ||
                sha256(target, checkActive) != download.sha256) {
                // No pending source: do not try another name or start another
                // body transfer. An earlier attempt might already have moved it.
                throw ArchiveDownloadStorage()
            }
        }
        scan(target)
        return target.name
    }

    private fun sha256(file: File, checkActive: () -> Unit): String {
        val digest = MessageDigest.getInstance("SHA-256")
        file.inputStream().use { input ->
            val buffer = ByteArray(256 * 1024)
            while (true) {
                checkActive()
                val count = input.read(buffer)
                if (count < 0) break
                digest.update(buffer, 0, count)
            }
        }
        return digest.digest().toArchiveHex()
    }

    override fun discardPending(key: String?) {
        if ((key == null || key == id.toString()) && regularFile(part)) part.delete()
    }

    private companion object {
        val LEGACY_PUBLICATION_LOCK = Any()
    }
}

private fun availableBytes(folder: File): Long =
    try { StatFs(folder.path).availableBytes } catch (_: IllegalArgumentException) { throw ArchiveDownloadStorage() }

internal fun pruneExpiredDownloads(directory: File, isTerminal: (UUID) -> Boolean, discardPending: (UUID) -> Unit) {
    val before = System.currentTimeMillis() - TimeUnit.DAYS.toMillis(7)
    val privateCheckpoint = Regex("([0-9a-f-]{36})\\.(part|state|publish)(\\.tmp)?")
    directory.listFiles()?.asSequence()
        ?.filter { it.isFile && it.lastModified() in 1 until before }
        ?.mapNotNull { file ->
            val id = privateCheckpoint.matchEntire(file.name)?.groupValues?.get(1) ?: return@mapNotNull null
            runCatching { UUID.fromString(id) }.getOrNull()?.let { it to file }
        }
        ?.groupBy({ it.first }, { it.second })?.entries?.take(4)?.forEach { (id, files) ->
            if (isTerminal(id)) {
                val target = File(directory, "$id.publish")
                if (target in files || !target.exists()) {
                    discardPending(id)
                    files.forEach { it.delete() }
                }
            }
        }
}
