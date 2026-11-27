package ru.kmvms.mobile.archive

import kotlinx.coroutines.runBlocking
import okhttp3.OkHttpClient
import okhttp3.Request
import okhttp3.mockwebserver.MockResponse
import okhttp3.mockwebserver.MockWebServer
import okhttp3.mockwebserver.SocketPolicy
import okio.Buffer
import org.junit.Assert.assertArrayEquals
import org.junit.Assert.assertEquals
import org.junit.Assert.assertNull
import org.junit.Assert.assertThrows
import org.junit.Assert.assertTrue
import org.junit.Rule
import org.junit.Test
import org.junit.rules.TemporaryFolder
import java.io.IOException

class ArchiveDownloadTransferTest {
    @get:Rule val folder = TemporaryFolder()
    private val client = OkHttpClient.Builder().retryOnConnectionFailure(false).build()
    private val data = ByteArray(600_003) { (it % 249).toByte() }
    private val tag = "\"archive-v1\""

    private fun full(tag: String? = this.tag) = MockResponse().setBody(Buffer().write(data)).apply {
        if (tag != null) setHeader("ETag", tag)
    }

    private fun download(server: MockWebServer, transfer: ArchiveDownloadTransfer, lease: String): Long =
        transfer.copy({ offset, ifRange ->
            val request = Request.Builder().url(server.url("/download?media_token=$lease")).header("Accept-Encoding", "identity")
            if (offset > 0) request.header("Range", "bytes=$offset-").header("If-Range", checkNotNull(ifRange))
            client.newCall(request.build()).execute()
        })

    @Test fun interruptedFileResumesWithNewLeaseAndMatchingRange() {
        val first = folder.newFile()
        val checkpoint = folder.newFile()
        MockWebServer().use { server ->
            server.enqueue(full().setSocketPolicy(SocketPolicy.DISCONNECT_DURING_RESPONSE_BODY))
            assertThrows(IOException::class.java) { download(server, ArchiveDownloadTransfer(first, checkpoint), "first") }
            assertEquals("first", server.takeRequest().requestUrl?.queryParameter("media_token"))
            val offset = first.length().toInt()
            assertTrue(offset in 1 until data.size)
            server.enqueue(MockResponse().setResponseCode(206).setHeader("ETag", tag)
                .setBody(Buffer().write(data, offset, data.size - offset))
                .setHeader("Content-Range", "bytes $offset-${data.lastIndex}/${data.size}"))
            assertEquals(data.size.toLong(), download(server, ArchiveDownloadTransfer(first, checkpoint), "fresh"))
            val resumed = server.takeRequest()
            assertEquals("fresh", resumed.requestUrl?.queryParameter("media_token"))
            assertEquals("bytes=$offset-", resumed.getHeader("Range"))
            assertEquals(tag, resumed.getHeader("If-Range"))
            assertArrayEquals(data, first.readBytes())
        }
    }

    @Test fun changedOrForbiddenFileCannotBeAppended() {
        val part = folder.newFile().apply { writeBytes(data.copyOf(512)) }
        val checkpoint = folder.newFile().apply { writeText("$tag\n${data.size}\n") }
        MockWebServer().use { server ->
            val transfer = ArchiveDownloadTransfer(part, checkpoint)
            server.enqueue(full("\"different-revision\""))
            assertThrows(ArchiveDownloadChanged::class.java) { download(server, transfer, "fresh") }
            assertEquals(512L, part.length())
            server.enqueue(MockResponse().setResponseCode(403))
            assertEquals(403, assertThrows(ArchiveDownloadHttp::class.java) { download(server, transfer, "revoked") }.status)
            assertEquals(512L, part.length())
        }
    }

    @Test fun legacyServerWithoutStrongTagRestartsRatherThanMixingFiles() {
        val part = folder.newFile()
        val checkpoint = folder.newFile()
        MockWebServer().use { server ->
            server.enqueue(full(null).setSocketPolicy(SocketPolicy.DISCONNECT_DURING_RESPONSE_BODY))
            assertThrows(IOException::class.java) { download(server, ArchiveDownloadTransfer(part, checkpoint), "first") }
            assertNull(server.takeRequest().getHeader("Range"))
            assertTrue(part.length() > 0)
            server.enqueue(full(null))
            assertEquals(data.size.toLong(), download(server, ArchiveDownloadTransfer(part, checkpoint), "fresh"))
            assertNull(server.takeRequest().getHeader("Range"))
            assertArrayEquals(data, part.readBytes())
        }
    }

    @Test fun incorrectRangeIsRejectedBeforeWriting() {
        val part = folder.newFile().apply { writeBytes(data.copyOf(512)) }
        val checkpoint = folder.newFile().apply { writeText("$tag\n${data.size}\n") }
        MockWebServer().use { server ->
            server.enqueue(MockResponse().setResponseCode(206).setHeader("ETag", tag)
                .setBody(Buffer().write(data, 511, data.size - 511))
                .setHeader("Content-Range", "bytes 511-${data.lastIndex}/${data.size}"))
            assertThrows(ArchiveDownloadInvalid::class.java) {
                download(server, ArchiveDownloadTransfer(part, checkpoint), "fresh")
            }
            assertEquals(512L, part.length())
        }
    }

    @Test fun restartUsesOnlyTheDurablyCheckpointedPrefixNotThePhysicalFileLength() {
        val part = folder.newFile().apply { writeBytes(data.copyOf(512) + ByteArray(128) { 99 }) }
        val checkpoint = folder.newFile().apply { writeText("$tag\n${data.size}\n512\n") }
        MockWebServer().use { server ->
            val transfer = ArchiveDownloadTransfer(part, checkpoint)
            server.enqueue(MockResponse().setResponseCode(206).setHeader("ETag", tag)
                .setBody(Buffer().write(data, 512, data.size - 512))
                .setHeader("Content-Range", "bytes 512-${data.lastIndex}/${data.size}"))
            assertEquals(data.size.toLong(), download(server, transfer, "fresh"))
            assertEquals("bytes=512-", server.takeRequest().getHeader("Range"))
            assertArrayEquals(data, part.readBytes())
        }
    }

    @Test fun preflightNeedsOnlyTheBytesStillMissingFromThePendingFile() {
        val part = folder.newFile().apply { writeBytes(data.copyOf(512)) }
        val checkpoint = folder.newFile().apply { writeText("$tag\n${data.size}\n512\n") }
        val missing = data.size - 512
        var free = missing.toLong() - 1L
        val transfer = ArchiveDownloadTransfer(ArchiveLocalDownloadTarget(part) { free }, checkpoint)
        fun remaining() = MockResponse().setResponseCode(206).setHeader("ETag", tag)
            .setBody(Buffer().write(data, 512, missing))
            .setHeader("Content-Range", "bytes 512-${data.lastIndex}/${data.size}")
        MockWebServer().use { server ->
            server.enqueue(remaining())
            assertThrows(ArchiveDownloadStorage::class.java) { download(server, transfer, "test") }
            assertEquals(512L, part.length())
            free = missing.toLong()
            server.enqueue(remaining())
            assertEquals(data.size.toLong(), download(server, transfer, "test"))
            assertArrayEquals(data, part.readBytes())
        }
    }

    @Test fun rejectedLeaseIsRenewedOnceButForbiddenDoesNotRetry() = runBlocking {
        val part = folder.newFile().apply { writeBytes(data.copyOf(512)) }
        val checkpoint = folder.newFile().apply { writeText("$tag\n${data.size}\n") }
        MockWebServer().use { server ->
            val transfer = ArchiveDownloadTransfer(part, checkpoint)
            server.enqueue(MockResponse().setResponseCode(401))
            server.enqueue(MockResponse().setResponseCode(206).setHeader("ETag", tag)
                .setBody(Buffer().write(data, 512, data.size - 512))
                .setHeader("Content-Range", "bytes 512-${data.lastIndex}/${data.size}"))
            var authorizations = 0
            val received = withArchiveDownloadGrant({ (++authorizations).toString() }) { download(server, transfer, it) }
            assertEquals(data.size.toLong(), received)
            assertEquals(2, authorizations)
            assertEquals("bytes=512-", server.takeRequest().getHeader("Range"))
            assertEquals("bytes=512-", server.takeRequest().getHeader("Range"))
            assertArrayEquals(data, part.readBytes())
            server.enqueue(MockResponse().setResponseCode(403))
            val error = try {
                withArchiveDownloadGrant({ (++authorizations).toString() }) { download(server, transfer, it) }
                null
            } catch (failure: ArchiveDownloadHttp) { failure }
            assertEquals(403, error?.status)
            assertEquals(3, authorizations)
        }
    }
}
