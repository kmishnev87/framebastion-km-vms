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
import org.junit.Assert.assertNotNull
import org.junit.Assert.assertThrows
import org.junit.Assume.assumeTrue
import org.junit.Test
import org.junit.runner.RunWith
import ru.kmvms.mobile.archive.ArchiveDownloadDestination
import ru.kmvms.mobile.archive.ArchiveDownloadJournal
import ru.kmvms.mobile.archive.VerifiedArchiveDownload
import ru.kmvms.mobile.archive.archiveDownloadDestination
import java.io.ByteArrayOutputStream
import java.io.File
import java.io.IOException
import java.util.UUID
import java.util.zip.ZipEntry
import java.util.zip.ZipInputStream
import java.util.zip.ZipOutputStream

@RunWith(AndroidJUnit4::class)
class ArchiveDownloadMediaStoreTest {
    @Test fun multicameraPackageIsPublishedAsOneZipInDownloads() {
        assumeTrue(Build.VERSION.SDK_INT >= 29)
        val context = InstrumentationRegistry.getInstrumentation().targetContext
        val id = UUID.randomUUID()
        val name = "KMVMS package $id.zip"
        val receipt = File(context.cacheDir, "$id.publish")
        val checkpoint = File(context.cacheDir, "$id.state")
        val output = ByteArrayOutputStream()
        val passport = """{"selected_count":4,"ready_count":3}"""
        ZipOutputStream(output).use { zip ->
            zip.putNextEntry(ZipEntry("manifest.json"))
            zip.write(passport.toByteArray())
            zip.closeEntry()
        }
        val payload = output.toByteArray()
        val destination = archiveDownloadDestination(context, id, name)
        val key = Uri.parse(destination.prepare())
        try {
            val journal = ArchiveDownloadJournal(receipt, destination)
            MockWebServer().use { server ->
                server.enqueue(MockResponse().setHeader("Content-Type", "application/zip")
                    .setBody(Buffer().write(payload)))
                val transfer = journal.openTransfer(checkpoint)
                val http = OkHttpClient()
                val bytes = transfer.copy(fetch = { _, _ ->
                    http.newCall(Request.Builder().url(server.url("/package.zip")).build()).execute()
                })
                journal.seal(bytes, name, transfer.verifiedHash)
                assertEquals(name, journal.publishIfReady {})
                assertEquals(1, server.requestCount)
            }
            assertEquals("application/zip", context.contentResolver.getType(key))
            val row = context.contentResolver.query(key,
                arrayOf(MediaStore.Downloads.DISPLAY_NAME, MediaStore.Downloads.RELATIVE_PATH, MediaStore.Downloads.IS_PENDING),
                null, null, null)
            assertNotNull(row)
            row!!.use {
                check(it.moveToFirst())
                assertEquals(name, it.getString(0))
                assertEquals("Download/", it.getString(1))
                assertEquals(0, it.getInt(2))
            }
            ZipInputStream(checkNotNull(context.contentResolver.openInputStream(key))).use {
                assertEquals("manifest.json", it.nextEntry.name)
                assertEquals(passport, it.readBytes().toString(Charsets.UTF_8))
            }
        } finally {
            context.contentResolver.delete(key, null, null)
            receipt.delete()
            checkpoint.delete()
        }
    }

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
