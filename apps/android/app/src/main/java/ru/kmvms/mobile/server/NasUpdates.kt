package ru.kmvms.mobile.server

import android.content.Context
import kotlinx.coroutines.*
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.asStateFlow
import kotlinx.coroutines.flow.update
import org.json.JSONObject
import ru.kmvms.mobile.data.NasApi
import ru.kmvms.mobile.data.NasException
import ru.kmvms.mobile.update.ReleaseNotes
import java.util.UUID

private val commitPattern = Regex("[a-fA-F0-9]{40}")
private val stableVersionPattern = Regex("[0-9]{1,5}\\.[0-9]{1,5}\\.[0-9]{1,5}")
private fun versionOrder(version: String?) = version?.takeIf(stableVersionPattern::matches)
    ?.split('.')?.fold(0L) { order, part -> order * 100_000 + part.toInt() }

data class NasUpdateCandidate(val version: String, val commit: String) {
    init { require(version.matches(Regex("[A-Za-z0-9][A-Za-z0-9._+-]{0,79}")) && commit.matches(commitPattern)) }
}
data class NasUpdateAttempt(val id: String, val candidate: NasUpdateCandidate) {
    fun json() = JSONObject().put("submission_id", id).put("expected_manifest_version", candidate.version)
        .put("expected_manifest_commit", candidate.commit).put("confirm", true)
    companion object {
        fun parse(value: String?): NasUpdateAttempt? = runCatching {
            val body = JSONObject(value ?: "")
            val id = body.getString("submission_id").also { require(UUID.fromString(it).toString() == it) }
            NasUpdateAttempt(id, NasUpdateCandidate(body.getString("expected_manifest_version"), body.getString("expected_manifest_commit")))
        }.getOrNull()
    }
}
data class NasUpdateCheck(val installed: String?, val status: String, val candidate: NasUpdateCandidate?,
    val installedNotes: ReleaseNotes? = null, val candidateNotes: ReleaseNotes? = null,
    private val verifiedInstalledCommit: String? = null) {
    fun installedAfter(version: String?): Boolean {
        if (verifiedInstalledCommit == null) return false
        val current = versionOrder(installed) ?: return false
        val target = versionOrder(version) ?: return false
        return current > target
    }

    fun resolves(attempt: NasUpdateAttempt) = installedAfter(attempt.candidate.version) ||
        installed == attempt.candidate.version && verifiedInstalledCommit.equals(attempt.candidate.commit, true)

    companion object {
        fun from(body: JSONObject): NasUpdateCheck {
            val trusted = body.optJSONObject("trusted_apply_candidate")
            val source = if (trusted?.optBoolean("can_apply_from_ui") == true) trusted else body
            val latest = source.optJSONObject("latest")
            val candidate = if (source.optBoolean("can_apply_from_ui") && latest != null) runCatching {
                NasUpdateCandidate(latest.getString("version"), latest.getString("commit"))
            }.getOrNull() else null
            val installed = body.optJSONObject("installed_release")
            val identity = installed?.text("identity_validity")
            val metadata = installed?.text("metadata_status")
            val trustedIdentity = identity == "valid" || identity == "inventory_bound" ||
                identity == null && metadata == "complete"
            val verifiedCommit = installed?.text("commit_sha")?.takeIf {
                trustedIdentity && metadata in setOf(null, "complete", "valid", "inventory_bound") && it.matches(commitPattern)
            }
            val offered = source.optJSONObject("available_release")?.takeIf { candidate != null &&
                it.text("version") == candidate.version && it.text("commit_sha").equals(candidate.commit, ignoreCase = true) }
            return NasUpdateCheck(installed?.text("version"), body.text("status") ?: "unknown", candidate,
                ReleaseNotes.read(installed), if (candidate != null) ReleaseNotes.read(offered ?: latest) else null, verifiedCommit)
        }
    }
}
val nasUpdateStepOrder = listOf("request", "preflight", "applying", "health_check", "commit_verification")
data class NasUpdateStep(val name: String, val status: String)
data class NasUpdateProgress(val submission: String?, val status: String, val percent: Int?, val elapsed: Long?,
    val step: String?, val verified: Boolean, val installedCommit: String?, val canCancel: Boolean,
    val phase: String? = null, val current: Long? = null, val total: Long? = null, val unit: String? = null,
    val steps: List<NasUpdateStep> = emptyList(), val targetVersion: String? = null,
    private val admissionAuthority: String? = null, private val admissionActive: Boolean = false) {
    val terminal get() = status in setOf("completed", "failed", "failed_rolled_back", "cancelled", "blocked")
    private val idle get() = status in setOf("idle", "not_configured")
    val operationActive get() = admissionActive || admissionAuthority == "active" || !terminal && !idle && status != "unknown"
    val operationIdle get() = !operationActive && (terminal || idle) && admissionAuthority in setOf(null, "inactive")
    val visible get() = operationActive || terminal
    fun completed(attempt: NasUpdateAttempt?) = operationIdle && status == "completed" && verified &&
        installedCommit?.matches(commitPattern) == true &&
        (attempt == null || installedCommit.equals(attempt.candidate.commit, true))
    companion object {
        fun from(value: JSONObject): NasUpdateProgress {
            val body = value.optJSONObject("apply_status") ?: value
            val status = body.text("status") ?: "unknown"
            val current = measuredCount(body, "progress_current")
            val total = measuredCount(body, "progress_total")
            val unit = body.text("progress_unit")
            val measured = current != null && total != null && total > 0 && current <= total && unit in setOf("bytes", "items")
            val percent = if (body.has("progress_percent") && !body.isNull("progress_percent"))
                body.optInt("progress_percent").takeIf { measured && it in 0..100 && it == (current!! * 100 / total!!).toInt() } else null
            val steps = body.optJSONArray("steps")?.let { array ->
                (0 until minOf(array.length(), 20)).mapNotNull { index ->
                    val item = array.optJSONObject(index) ?: return@mapNotNull null
                    val name = item.text("name") ?: return@mapNotNull null
                    val state = item.text("status") ?: return@mapNotNull null
                    NasUpdateStep(name, state).takeIf { name in nasUpdateStepOrder && state in setOf("pending", "running", "completed", "failed") }
                }.distinctBy { it.name }
            }.orEmpty()
            val admission = body.optJSONObject("admission")
            return NasUpdateProgress(body.text("submission_id") ?: admission?.text("submission_id"), status,
                percent,
                body.number("elapsed_seconds"), body.text("current_step"), body.optBoolean("commit_verified"),
                body.text("installed_commit"), body.optBoolean("can_cancel") && status == "queued",
                body.text("phase"), current.takeIf { percent != null }, total.takeIf { percent != null }, unit.takeIf { percent != null },
                steps, body.text("target_version") ?: admission?.text("target_version"),
                admission?.let { it.text("authority") ?: "unknown" }, admission?.optBoolean("active") == true)
        }
        private fun measuredCount(body: JSONObject, key: String): Long? = when (val value = body.opt(key)) {
            is Int -> value.toLong()
            is Long -> value
            else -> null
        }?.takeIf { it in 0..Long.MAX_VALUE / 100 }
    }
}
interface NasUpdateAttempts { fun load(): NasUpdateAttempt?; fun save(value: NasUpdateAttempt?) }
private class SavedNasUpdateAttempts(context: Context, private val namespace: String): NasUpdateAttempts {
    private val preferences = context.getSharedPreferences("nas_update_receipts", Context.MODE_PRIVATE)
    override fun load() = NasUpdateAttempt.parse(preferences.getString(namespace, null))
    override fun save(value: NasUpdateAttempt?) { preferences.edit().putString(namespace, value?.json()?.toString()).apply() }
}
data class NasUpdatesState(val check: NasUpdateCheck? = null, val progress: NasUpdateProgress? = null,
    val pending: NasUpdateAttempt? = null, val loading: Boolean = false, val checking: Boolean = false,
    val posting: Boolean = false, val watching: Boolean = false, val reconnecting: Boolean = false, val failures: Int = 0,
    val statusRequested: Boolean = false, val statusCheckedAt: Long? = null, val statusCheckFailed: Boolean = false,
    val statusFresh: Boolean = false) {
    val canCheck get() = !loading && !posting && (progress?.operationActive != true || !statusFresh)
    val canApply get() = canCheck && statusFresh && progress?.operationIdle == true && check?.candidate != null
    val canRetry get() = !loading && !posting && !watching && statusFresh && progress?.operationIdle == true &&
        pending != null && !(progress.terminal && progress.submission == pending.id)
    val canCancel get() = !loading && !posting && statusFresh && progress?.canCancel == true && progress.operationActive
    val lastStatusUnconfirmed get() = !statusFresh && progress?.operationActive == true
    val operationProgress get() = progress?.takeUnless {
        !it.operationActive && (pending != null && it.submission != pending.id ||
            it.terminal && check?.installedAfter(it.targetVersion) == true)
    }
}

interface NasUpdatesTransport {
    suspend fun check(manual: Boolean): NasUpdateCheck
    suspend fun progress(): NasUpdateProgress
    suspend fun apply(attempt: NasUpdateAttempt): NasUpdateProgress
    suspend fun cancel(): NasUpdateProgress
}

class NasUpdatesApi(private val api: NasApi) : NasUpdatesTransport {
    override suspend fun check(manual: Boolean): NasUpdateCheck {
        if (!manual) return NasUpdateCheck.from(api.json("api/system/update/status") as JSONObject)
        val id = UUID.randomUUID().toString()
        var failures = 0
        val deadline = System.nanoTime() + 180_000_000_000L
        var poll = false
        while (System.nanoTime() < deadline) {
            try {
                val result = api.updateCheck(id, poll)
                if (!poll && !result.has("check_id")) return NasUpdateCheck.from(result) // older NAS
                require(result.optString("check_id") == id)
                if (result.optString("check_state") != "checking") return NasUpdateCheck.from(result)
                failures = 0
            } catch (error: NasException) {
                if ((error.httpStatus ?: 0) in 1..499 || ++failures > 3) throw error
            }
            delay(if (poll) 2000L else 750L)
            poll = true
        }
        throw NasException(ru.kmvms.mobile.data.ApiProblem.CONNECTION)
    }
    override suspend fun progress() = NasUpdateProgress.from(api.json("api/system/update/apply/status") as JSONObject)
    override suspend fun apply(attempt: NasUpdateAttempt) = NasUpdateProgress.from(api.json("api/system/update/apply", "POST", attempt.json()) as JSONObject)
    override suspend fun cancel() = NasUpdateProgress.from(api.json("api/system/update/apply/cancel", "POST", JSONObject()) as JSONObject)
}

/** Same NAS updater as web. Poll only the open, foreground operation; never an idle health check. */
class NasUpdatesController(private val api: NasUpdatesTransport, private val store: NasUpdateAttempts) {
    constructor(context: Context, api: NasUpdatesApi, namespace: String): this(api, SavedNasUpdateAttempts(context, namespace))
    private val scope = CoroutineScope(SupervisorJob() + Dispatchers.Main.immediate)
    private val mutable = MutableStateFlow(NasUpdatesState(pending = store.load()))
    val state = mutable.asStateFlow()
    private var active = false
    private var watch: Job? = null
    // The NAS decides whether an operation is active; a local receipt only identifies a retry.
    init { refresh(manual = true) }
    fun foreground(value: Boolean) {
        active = value
        if (value) refresh() else {
            stopWatching()
            if (mutable.value.progress?.operationActive == true) markUnconfirmed()
        }
    }
    fun refresh(manual: Boolean = false) = reload(manual, false)
    fun refreshStatus() = reload(false, true)
    private fun reload(manual: Boolean, statusOnly: Boolean) {
        if (mutable.value.loading || mutable.value.posting) return
        stopWatching()
        mutable.update { it.copy(loading=true, checking=manual, statusRequested=statusOnly, statusCheckFailed=false) }
        scope.launch {
            try {
                val wasActive = mutable.value.progress?.operationActive == true
                val progress = api.progress()
                val confirmed = accept(progress)
                if (!confirmed && statusOnly) mutable.update { it.copy(statusCheckFailed=true) }
                if (!statusOnly || progress.operationIdle && (wasActive || mutable.value.pending != null)) {
                    try { readCheck(manual && !progress.operationActive) }
                    catch (cancelled: CancellationException) { throw cancelled }
                    catch (_: Exception) { mutable.update { it.copy(failures=it.failures+1) } }
                }
            } catch (cancelled: CancellationException) { throw cancelled }
            catch (_: Exception) {
                markUnconfirmed()
                mutable.update { it.copy(failures=it.failures+1, statusCheckFailed=statusOnly) }
            }
            finally { mutable.update { it.copy(loading=false, checking=false, statusRequested=false) }; startWatching() }
        }
    }
    private suspend fun readCheck(manual: Boolean) {
        val result = api.check(manual)
        val value = mutable.value
        val alreadyInstalled = value.progress?.takeIf { it.completed(null) }?.installedCommit
        val check = if (alreadyInstalled != null && alreadyInstalled.equals(result.candidate?.commit, true))
            result.copy(candidate=null, candidateNotes=null) else result
        val obsolete = value.statusFresh && value.progress?.operationIdle == true && value.pending?.let(check::resolves) == true
        if (obsolete) store.save(null)
        mutable.update { it.copy(check=check, pending=if (obsolete) null else it.pending, reconnecting=!obsolete && it.reconnecting) }
    }
    fun start(candidate: NasUpdateCandidate) {
        val value = mutable.value
        if (!value.canApply || candidate != value.check?.candidate) return
        val attempt = value.pending?.takeIf {
            it.candidate == candidate && !(value.progress?.terminal == true && value.progress.submission == it.id)
        } ?: NasUpdateAttempt(UUID.randomUUID().toString(), candidate)
        store.save(attempt); mutable.update { it.copy(pending=attempt, progress=null, statusCheckedAt=null, statusCheckFailed=false) }
        submit(attempt)
    }
    fun retry() { mutable.value.takeIf { it.canRetry }?.pending?.let(::submit) }
    private fun submit(attempt: NasUpdateAttempt) {
        if (mutable.value.posting) return
        stopWatching()
        mutable.update { it.copy(posting=true) }
        scope.launch {
            var rejected=false
            try {
                val progress = try { api.apply(attempt) }
                catch (cancelled: CancellationException) { throw cancelled }
                catch (error: Exception) {
                    if ((error as? NasException)?.httpStatus in setOf(400,401,403,404,409,422)) {
                        rejected=true
                        store.save(null); mutable.update { it.copy(pending=null, failures=it.failures+1) }
                    } else mutable.update { it.copy(statusFresh=false, reconnecting=true) } // Keep the receipt on a lost reply.
                    return@launch
                }
                accept(progress)
                if (progress.operationIdle) refreshAfterOperation()
            } finally { mutable.update { it.copy(posting=false) }; if(rejected)refresh() else startWatching() }
        }
    }
    fun cancel() {
        if (!mutable.value.canCancel) return
        stopWatching()
        mutable.update { it.copy(posting=true) }
        scope.launch {
            try { accept(api.cancel()) }
            catch (cancelled: CancellationException) { throw cancelled }
            catch (_: Exception) { mutable.update { it.copy(failures=it.failures+1) } }
            finally { mutable.update { it.copy(posting=false) }; refresh() }
        }
    }
    private fun markUnconfirmed() = mutable.update {
        it.copy(statusFresh=false, reconnecting=it.progress?.operationActive == true || it.pending != null)
    }

    private fun accept(progress: NasUpdateProgress): Boolean {
        if (!progress.operationActive && !progress.operationIdle) {
            // A restart can answer HTTP before the update authority is known.
            // Keep the last confirmed active phase, but never present it as fresh.
            mutable.update { if (it.progress?.operationActive == true) it else it.copy(progress=progress) }
            markUnconfirmed()
            return false
        }
        val pending = mutable.value.pending
        val matches = pending != null && progress.submission == pending.id
        val resolved = matches && progress.operationIdle && progress.terminal &&
            (progress.status != "completed" || progress.completed(pending))
        if (resolved) store.save(null)
        mutable.update {
            it.copy(progress=progress, statusFresh=true, statusCheckedAt=System.currentTimeMillis(), statusCheckFailed=false,
                pending=if (resolved) null else pending,
                check=if (resolved || progress.operationActive) it.check?.copy(candidate=null, candidateNotes=null) else it.check,
                reconnecting=pending != null && !matches && !progress.operationActive)
        }
        return true
    }
    private fun startWatching() {
        val value=mutable.value
        val running=value.progress?.operationActive == true || value.pending!=null && !value.statusFresh
        if (!active || !running || value.loading || value.posting || watch?.isActive==true) return
        watch=scope.launch {
            mutable.update { it.copy(watching=true) }
            var failures=0
            var unchanged=0
            try { while (isActive && active) {
                delay(2500L shl (if (failures > 0) failures.coerceAtMost(3) else (unchanged / 4).coerceAtMost(2)))
                try {
                    val progress = api.progress()
                    val previous = mutable.value.progress
                    if (accept(progress)) {
                        if (!progress.operationActive) {
                            refreshAfterOperation()
                            break
                        }
                        failures=0
                        unchanged = if (previous?.copy(elapsed=null) == progress.copy(elapsed=null)) (unchanged + 1).coerceAtMost(8) else 0
                    } else {
                        failures=(failures + 1).coerceAtMost(10)
                    }
                }
                catch(cancelled:CancellationException){throw cancelled}
                catch(_:Exception){
                    failures=(failures+1).coerceAtMost(10)
                    markUnconfirmed()
                }
                // No timer can stop an operation confirmed active by the NAS.
                // Only an unconfirmed submission (no active operation ever
                // observed) stops after bounded reconnect attempts.
                if (failures >= 10 && mutable.value.progress?.operationActive != true) break
            } } finally {
                if (watch === coroutineContext[Job]) {
                    watch = null
                    mutable.update{it.copy(watching=false)}
                }
            }
        }
    }
    private suspend fun refreshAfterOperation() {
        try { readCheck(false) }
        catch (cancelled: CancellationException) { throw cancelled }
        catch (_: Exception) { /* Keep the actual outcome when release details cannot be refreshed. */ }
    }
    private fun stopWatching() {
        val previous = watch
        watch = null
        previous?.cancel()
        mutable.update { it.copy(watching=false) }
    }
    fun close(){scope.cancel()}
    internal suspend fun awaitClosed() { scope.coroutineContext[Job]?.join() }
}
