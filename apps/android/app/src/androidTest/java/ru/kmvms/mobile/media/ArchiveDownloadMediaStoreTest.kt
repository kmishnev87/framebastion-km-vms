package ru.kmvms.mobile.media

import android.net.Uri
import android.os.Build
import android.provider.MediaStore
import androidx.test.ext.junit.runners.AndroidJUnit4
import androidx.test.platform.app.InstrumentationRegistry
import okhttp3.OkHttpClient
import okhttp3.Request
import okhttp3.mockwebserver.MockResponse
import okhttp3.mockwebserver.MockWebServer
import okhttp3.mockwebserver.SocketPolicy
import okio.Buffer
import org.junit.Assert.assertArrayEquals
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertThrows
import org.junit.Assume.assumeTrue
import org.junit.Test
import org.junit.runner.RunWith
import ru.kmvms.mobile.archive.ArchiveDownloadDestination
import ru.kmvms.mobile.archive.ArchiveDownloadJournal
import ru.kmvms.mobile.archive.VerifiedArchiveDownload
import ru.kmvms.mobile.archive.archiveDownloadDestination
import java.io.File
import java.io.IOException
import java.util.UUID

@RunWith(AndroidJUnit4::class)
class ArchiveDownloadMediaStoreTest {
    @Test fun pendingItemAndPublishedResultSurviveFreshWorkerInstancesWithoutASecondCopy() {
        assumeTrue(Build.VERSION.SDK_INT >= 29)
        val context = InstrumentationRegistry.getInstrumentation().targetContext
        val id = UUID.randomUUID()
        val file = File(context.cacheDir, "$id.publish")
        val checkpoint = File(context.cacheDir, "$id.state")
        val name = "KMVMS instrumentation $id.mp4"
        val destination = archiveDownloadDestination(context, id, name)
        val input = InstrumentationRegistry.getInstrumentation().context.assets.open("archive-indexed-fixture.mp4")
        val payload = input.use { it.readBytes() }
        val key = destination.prepare() // Kill boundary: inserted but not in the journal.
        try {
            assertEquals(key, archiveDownloadDestination(context, id, name).prepare())
            @Suppress("DEPRECATION")
            fun isPending(): Boolean = checkNotNull(context.contentResolver.query(
                MediaStore.setIncludePending(Uri.parse(key)), arrayOf(MediaStore.Downloads.IS_PENDING), null, null, null,
            )).use {
                check(it.moveToFirst())
                it.getInt(0) == 1
            }
            val simulateStoppedWorker = object : ArchiveDownloadDestination by destination {
                override fun publish(key: String, intendedName: String, download: VerifiedArchiveDownload, checkActive: () -> Unit): String {
                    assertEquals(name, destination.publish(key, intendedName, download, checkActive))
                    throw IOException("Worker lost immediately after publishing")
                }
            }
            val first = ArchiveDownloadJournal(file, simulateStoppedWorker)
            MockWebServer().use { server ->
                val tag = "\"fixture\""
                val http = OkHttpClient.Builder().retryOnConnectionFailure(false).build()
                val fetch = { offset: Long, ifRange: String? ->
                    val request = Request.Builder().url(server.url("/clip"))
                    if (offset > 0L) request.header("Range", "bytes=$offset-").header("If-Range", checkNotNull(ifRange))
                    http.newCall(request.build()).execute()
                }
                server.enqueue(MockResponse().setHeader("ETag", tag).setBody(Buffer().write(payload))
                    .setSocketPolicy(SocketPolicy.DISCONNECT_DURING_RESPONSE_BODY))
                assertThrows(IOException::class.java) { first.openTransfer(checkpoint).copy(fetch) }
                val streamed = destination.target(key).size().toInt()
                check(streamed in 1 until payload.size)
                check(isPending())
                server.enqueue(MockResponse().setResponseCode(206).setHeader("ETag", tag)
                    .setHeader("Content-Range", "bytes $streamed-${payload.lastIndex}/${payload.size}")
                    .setBody(Buffer().write(payload, streamed, payload.size - streamed)))
                val transfer = first.openTransfer(checkpoint)
                val bytes = transfer.copy(fetch)
                server.takeRequest()
                assertEquals("bytes=$streamed-", server.takeRequest().getHeader("Range"))
                first.seal(bytes, name, transfer.verifiedHash)
                assertThrows(IOException::class.java) { first.publishIfReady {} }
                val retry = ArchiveDownloadJournal(file, archiveDownloadDestination(context, id, name))
                assertEquals(name, retry.publishIfReady {})
                assertEquals(name, retry.publishIfReady {})
                assertEquals(2, server.requestCount)
            }
            assertArrayEquals(payload, destination.target(key).openRead().use { it.readBytes() })
            assertFalse(File(context.cacheDir, "$id.part").exists())
        } finally {
            context.contentResolver.delete(Uri.parse(key), null, null)
            file.delete()
            checkpoint.delete()
        }
    }
}
