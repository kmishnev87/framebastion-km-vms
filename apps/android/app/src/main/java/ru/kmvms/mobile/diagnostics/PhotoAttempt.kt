package ru.kmvms.mobile.diagnostics

import okhttp3.Call
import okhttp3.Connection
import okhttp3.EventListener
import okhttp3.Response
import org.json.JSONObject
import java.io.InterruptedIOException
import java.io.IOException
import java.util.concurrent.TimeUnit

/** No request, exception, response content, URL or free-form strings survive an attempt. */
enum class PhotoStage { CACHE, CONNECT, HEADERS, BODY, RENEW, DECODE }
enum class PhotoResult { OK, HTTP, TIMEOUT, IO, INVALID, AUTH, CANCELLED, EXPIRED, INACTIVE }

data class PhotoAttempt(
    val index: Int, val budgetMs: Int, val stage: PhotoStage, val result: PhotoResult,
    val http: Int, val bytes: Int, val connectMs: Int, val headersMs: Int, val bodyMs: Int, val decodeMs: Int,
) {
    fun json(): JSONObject = JSONObject().put("index", index).put("budget_ms", budgetMs)
        .put("stage", stage.name).put("result", result.name).put("http", http).put("bytes", bytes)
        .put("connect_ms", connectMs).put("headers_ms", headersMs).put("body_ms", bodyMs).put("decode_ms", decodeMs)

    companion object {
        fun parse(v: JSONObject) = PhotoAttempt(
            v.getInt("index"), v.getInt("budget_ms"), PhotoStage.valueOf(v.getString("stage")),
            PhotoResult.valueOf(v.getString("result")), v.getInt("http"), v.getInt("bytes"),
            v.getInt("connect_ms"), v.getInt("headers_ms"), v.getInt("body_ms"), v.getInt("decode_ms"))
    }
}

/** Per-request listener. Elapsed times include the unfinished phase on timeout. */
internal class PhotoTrace(val index: Int, val budgetMs: Int) : EventListener() {
    private val durations = LongArray(PhotoStage.values().size)
    private var since = System.nanoTime()
    private var stage = PhotoStage.CACHE
    private var status = 0
    @Volatile var bytes = 0
    @Volatile var io: PhotoResult? = null
        private set

    @Synchronized fun enter(next: PhotoStage) {
        val now = System.nanoTime()
        durations[stage.ordinal] += now - since
        stage = next
        since = now
    }

    override fun callStart(call: Call) = enter(PhotoStage.CONNECT)
    override fun connectionAcquired(call: Call, connection: Connection) = enter(PhotoStage.HEADERS)
    @Synchronized override fun responseHeadersEnd(call: Call, response: Response) {
        status = response.code
        if (response.isSuccessful) enter(PhotoStage.BODY)
    }

    fun failed(error: IOException) {
        io = if (error is InterruptedIOException) PhotoResult.TIMEOUT else PhotoResult.IO
    }

    @Synchronized fun finish(result: PhotoResult): PhotoAttempt {
        enter(stage)
        fun ms(phase: PhotoStage) = TimeUnit.NANOSECONDS.toMillis(durations[phase.ordinal]).coerceIn(0, 120_000).toInt()
        return PhotoAttempt(index, budgetMs, stage, result, status, bytes,
            ms(PhotoStage.CONNECT), ms(PhotoStage.HEADERS), ms(PhotoStage.BODY), ms(PhotoStage.DECODE))
    }
}
