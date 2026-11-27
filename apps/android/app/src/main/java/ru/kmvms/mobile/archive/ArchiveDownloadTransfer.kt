package ru.kmvms.mobile.archive

import okhttp3.Response
import java.io.Closeable
import java.io.File
import java.io.FileOutputStream
import java.io.IOException
import java.io.InputStream
import java.io.RandomAccessFile
import java.nio.channels.FileChannel
import java.nio.file.Files
import java.nio.file.StandardCopyOption.ATOMIC_MOVE
import java.nio.file.StandardCopyOption.REPLACE_EXISTING
import java.security.MessageDigest

internal class ArchiveDownloadHttp(val status: Int) : IOException("Archive download HTTP $status")
internal class ArchiveDownloadChanged : IOException("Archive download identity changed")
internal class ArchiveDownloadInvalid : IOException("Invalid archive download response")
internal class ArchiveDownloadStorage : IOException("Archive download could not be stored")

/** Renew only a rejected capability, not explicitly forbidden access. */
internal suspend fun <Grant, Output> withArchiveDownloadGrant(
    authorize: suspend () -> Grant, attempt: (Grant) -> Output,
): Output {
    val current = authorize()
    try {
        return attempt(current)
    } catch (error: ArchiveDownloadHttp) {
        if (error.status != 401) throw error
        return attempt(authorize())
    }
}

internal interface ArchiveDownloadTarget {
    fun size(): Long
    fun ensureSpace(additionalBytes: Long) {}
    fun openWrite(): ArchiveDownloadOutput
    fun openRead(): InputStream
}

internal class ArchiveDownloadOutput(val channel: FileChannel, private val owner: Closeable) : Closeable {
    override fun close() = owner.close()
}

internal class ArchiveLocalDownloadTarget(
    private val file: File,
    private val availableBytes: (() -> Long)? = null,
) : ArchiveDownloadTarget {
    override fun size() = file.length()
    override fun ensureSpace(additionalBytes: Long) {
        if (additionalBytes > 0L && availableBytes != null && additionalBytes > availableBytes()) throw ArchiveDownloadStorage()
    }
    override fun openWrite(): ArchiveDownloadOutput = RandomAccessFile(file, "rw").let { ArchiveDownloadOutput(it.channel, it) }
    override fun openRead(): InputStream = file.inputStream()
}

internal fun writeArchiveCheckpoint(file: File, value: String) {
    val next = File(file.parentFile, file.name + ".tmp")
    FileOutputStream(next).use {
        it.write(value.toByteArray(Charsets.UTF_8))
        it.fd.sync()
    }
    Files.move(next.toPath(), file.toPath(), ATOMIC_MOVE, REPLACE_EXISTING)
}

/** Applies only server-confirmed byte ranges to the hidden publication target. */
internal class ArchiveDownloadTransfer(
    private val target: ArchiveDownloadTarget,
    private val metadata: File,
    private val checksum: Boolean = false,
) {
    constructor(part: File, metadata: File) : this(ArchiveLocalDownloadTarget(part), metadata)

    private data class Checkpoint(val tag: String, val size: Long, val durableBytes: Long?)
    private val contentRange = Regex("bytes ([0-9]+)-([0-9]+)/([0-9]+)")
    var verifiedHash: String? = null
        private set

    private fun strongTag(value: String?): String? =
        value?.takeIf { it.length in 3..256 && it.first() == '"' && it.last() == '"' &&
            it.drop(1).dropLast(1).all { ch -> ch.code in 33..126 && ch != '"' } }

    private fun checkpoint(): Checkpoint? {
        if (!metadata.isFile || metadata.length() > 320) return null
        val lines = metadata.readLines().takeIf { it.size in 2..3 } ?: return null
        val tag = strongTag(lines[0]) ?: return null
        val size = lines[1].toLongOrNull()?.takeIf { it > 0 } ?: return null
        val durableBytes = if (lines.size == 2) null else lines[2].toLongOrNull()?.takeIf { it in 0..size } ?: return null
        return Checkpoint(tag, size, durableBytes)
    }

    /** Returns size of a fully verified download. A truncated body preserves its good prefix. */
    fun copy(fetch: (offset: Long, ifRange: String?) -> Response, progress: (Long, Long) -> Unit = { _, _ -> }): Long {
        val checkpoint = checkpoint()
        verifiedHash = null
        val lengthOnDisk = target.size()
        val offset = (checkpoint?.durableBytes ?: lengthOnDisk).takeIf {
            it <= lengthOnDisk && it in 1 until (checkpoint?.size ?: 0)
        } ?: 0L
        fetch(offset, checkpoint?.tag?.takeIf { offset > 0 }).use { response ->
            if (response.code !in setOf(200, 206)) {
                if (offset > 0 && response.code == 416) throw ArchiveDownloadChanged()
                throw ArchiveDownloadHttp(response.code)
            }
            val tag = strongTag(response.header("ETag"))
            val length = response.header("Content-Length")?.toLongOrNull()?.takeIf { it > 0 }
                ?: throw ArchiveDownloadInvalid()
            if (response.header("Content-Encoding")?.equals("identity", ignoreCase = true) == false)
                throw ArchiveDownloadInvalid()
            val append = response.code == 206
            val total = if (append) {
                if (offset == 0L) throw ArchiveDownloadInvalid()
                val saved = checkNotNull(checkpoint)
                if (tag != saved.tag) throw ArchiveDownloadChanged()
                val match = contentRange.matchEntire(response.header("Content-Range").orEmpty())
                    ?: throw ArchiveDownloadInvalid()
                val start = match.groupValues[1].toLongOrNull()
                val end = match.groupValues[2].toLongOrNull()
                val size = match.groupValues[3].toLongOrNull()
                if (size != saved.size) throw ArchiveDownloadChanged()
                if (start != offset || end != size - 1 || length != size - offset) throw ArchiveDownloadInvalid()
                size
            } else {
                if (checkpoint != null) {
                    if (tag != checkpoint.tag || length != checkpoint.size) throw ArchiveDownloadChanged()
                }
                if (response.header("Content-Range") != null) throw ArchiveDownloadInvalid()
                length
            }

            val body = response.body ?: throw ArchiveDownloadInvalid()
            // Check the publication volume before consuming the body, not the
            // app's private partition, and credit the existing pending bytes.
            target.ensureSpace((total - lengthOnDisk).coerceAtLeast(0L))
            val start = if (append) offset else 0L
            val digest = if (checksum) MessageDigest.getInstance("SHA-256") else null
            val buffer = ByteArray(256 * 1024)
            if (digest != null && start > 0L) {
                try {
                    target.openRead().use { prefix ->
                        var consumed = 0L
                        while (consumed < start) {
                            val count = prefix.read(buffer, 0, minOf(buffer.size.toLong(), start - consumed).toInt())
                            if (count <= 0) throw ArchiveDownloadStorage()
                            digest.update(buffer, 0, count)
                            consumed += count
                            progress(start, total)
                        }
                    }
                } catch (_: IOException) { throw ArchiveDownloadStorage() }
            }
            try { target.openWrite() }
            catch (_: IOException) { throw ArchiveDownloadStorage() }.use { output ->
                val channel = output.channel
                fun persist(at: Long) {
                    try {
                        channel.force(true)
                        if (tag != null) writeArchiveCheckpoint(metadata, "$tag\n$total\n$at\n")
                        else if (metadata.exists() && !metadata.delete()) throw ArchiveDownloadStorage()
                    } catch (_: IOException) { throw ArchiveDownloadStorage() }
                }
                try {
                    // Discard trailing bytes if the previous process was killed
                    // before its last confirmed checkpoint hit storage.
                    channel.truncate(start)
                    channel.position(start)
                    if (!append) persist(0)
                } catch (_: IOException) { throw ArchiveDownloadStorage() }
                var received = start
                var committed = start
                try {
                    body.byteStream().use { input ->
                        progress(received, total)
                        while (received < total) {
                            val count = input.read(buffer, 0, minOf(buffer.size.toLong(), total - received).toInt())
                            if (count <= 0) throw IOException("Archive download ended early")
                            try {
                                val chunk = java.nio.ByteBuffer.wrap(buffer, 0, count)
                                while (chunk.hasRemaining()) channel.write(chunk)
                            } catch (_: IOException) { throw ArchiveDownloadStorage() }
                            digest?.update(buffer, 0, count)
                            received += count
                            if (tag != null && received < total && received - committed >= 4 * 1024 * 1024) {
                                persist(received)
                                committed = received
                            }
                            progress(received, total)
                        }
                        if (input.read() != -1) throw ArchiveDownloadInvalid()
                    }
                    persist(total)
                } finally {
                    // Preserve a short prefix too on a clean stop or network
                    // error. Do not let a failed fsync mask the original error.
                    if (tag != null && received > committed && received < total) runCatching { persist(received) }
                }
            }
            verifiedHash = digest?.digest()?.toArchiveHex()
            return total
        }
    }
}

internal fun ByteArray.toArchiveHex(): String = joinToString("") { "%02x".format(it) }
