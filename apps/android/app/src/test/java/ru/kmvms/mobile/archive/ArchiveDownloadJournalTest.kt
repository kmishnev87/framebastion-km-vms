package ru.kmvms.mobile.archive

import okhttp3.OkHttpClient
import okhttp3.Request
import okhttp3.mockwebserver.MockResponse
import okhttp3.mockwebserver.MockWebServer
import okio.Buffer
import org.junit.Assert.assertArrayEquals
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertThrows
import org.junit.Rule
import org.junit.Test
import org.junit.rules.TemporaryFolder
import java.io.File
import java.io.IOException
import java.util.UUID

class ArchiveDownloadJournalTest {
    @get:Rule val folder = TemporaryFolder()

    @Test fun legacyCollisionAndStopAfterMoveNeverOverwriteOrRedownload() {
        val id = UUID.randomUUID()
        val downloads = folder.newFolder("Download")
        val filename = "Clip.mkv"
        val old = File(downloads, filename).apply { writeText("older download of the same name") }
        val private = folder.newFolder("private")
        val state = File(private, "$id.publish")
        val checkpoint = File(private, "$id.state")
        val payload = ByteArray(600_003) { (it % 173).toByte() }
        val interrupted = ArchiveLegacyDestination(downloads, id, { Long.MAX_VALUE }) { throw IOException("Worker stopped after move") }
        val journal = ArchiveDownloadJournal(state, interrupted)
        MockWebServer().use { server ->
            server.enqueue(MockResponse().setHeader("ETag", "\"fixture\"").setBody(Buffer().write(payload)))
            val transfer = journal.openTransfer(checkpoint)
            val size = transfer.copy({ offset, _ ->
                assertEquals(0L, offset)
                OkHttpClient().newCall(Request.Builder().url(server.url("/clip")).build()).execute()
            })
            assertEquals(setOf(filename, ".kmvms-$id.part"), downloads.list()?.toSet())
            assertEquals(payload.size.toLong(), File(downloads, ".kmvms-$id.part").length())
            assertFalse(File(private, "$id.part").exists())
            journal.seal(size, filename, transfer.verifiedHash)
            assertThrows(IOException::class.java) { journal.publishIfReady {} }
            assertEquals(setOf(filename, "Clip (1).mkv"), downloads.list()?.toSet())
            val scans = mutableListOf<String>()
            val resumed = ArchiveDownloadJournal(state, ArchiveLegacyDestination(downloads, id, { Long.MAX_VALUE }) { scans += it.name })
            assertEquals("Clip (1).mkv", resumed.publishIfReady {})
            assertEquals("Clip (1).mkv", resumed.publishIfReady {})
            resumed.discardPending()
            assertEquals(listOf("Clip (1).mkv"), scans)
            assertEquals(1, server.requestCount)
            assertEquals("older download of the same name", old.readText())
            assertArrayEquals(payload, File(downloads, "Clip (1).mkv").readBytes())
        }
    }
}
