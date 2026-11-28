package ru.kmvms.mobile.push

import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.SupervisorJob
import kotlinx.coroutines.launch

import org.json.JSONObject
import org.unifiedpush.android.connector.PushService
import org.unifiedpush.android.connector.FailedReason
import org.unifiedpush.android.connector.data.PushEndpoint
import org.unifiedpush.android.connector.data.PushMessage
import ru.kmvms.mobile.data.ProfileVault
import ru.kmvms.mobile.diagnostics.*

class MobilePushService : PushService() {
    // A ready image gets only a brief head start. Late capture can finish
    // independently of the distributor's short binding to this service.
    private val previewScope = CoroutineScope(SupervisorJob() + Dispatchers.IO)
    override fun onNewEndpoint(endpoint: PushEndpoint, instance: String) {
        val keys = endpoint.pubKeySet ?: return failure(instance)
        // A distributor's temporary fallback uses the same encrypted protocol;
        // accept it and replace the registration again when the primary returns.
        if (!endpoint.url.startsWith("https://") || endpoint.url.length > 2048) return failure(instance)
        val subscription = JSONObject().put("endpoint", endpoint.url)
            .put("keys", JSONObject().put("p256dh", keys.pubKey).put("auth", keys.auth))
        val binding = PushStore(this).endpoint(instance, subscription) ?: return
        PushUploadWorker.enqueue(this, binding.profileId)
    }
    override fun onMessage(message: PushMessage, instance: String) {
        AppDiagnostics.record(DiagnosticCode.PUSH_RECEIVED, DiagnosticArea.PUSH)
        if (!message.decrypted) { AppDiagnostics.record(DiagnosticCode.PUSH_NOT_DECRYPTED, DiagnosticArea.PUSH); return }
        val binding = PushStore(this).byInstance(instance)
        if (binding == null) { AppDiagnostics.record(DiagnosticCode.PUSH_NO_BINDING, DiagnosticArea.PUSH); return }
        fun log(code: DiagnosticCode) = AppDiagnostics.record(code, DiagnosticArea.PUSH, profile = binding.profileId)
        val vault = ProfileVault(this)
        val profile = vault.profiles().find { it.id == binding.profileId }
        if (profile == null) { log(DiagnosticCode.PUSH_NO_PROFILE); return }
        if (runCatching { vault.signIn(profile.id) }.getOrNull() == null) { log(DiagnosticCode.PUSH_NO_SESSION); return }
        val badge = ru.kmvms.mobile.widget.WidgetUnread.parse(message.content)
        if (badge != null) {
            if (binding.badgeEnabled) ru.kmvms.mobile.widget.receiveWidgetUnread(this, profile, badge)
            return
        }
        if (!binding.enabled) { log(DiagnosticCode.PUSH_DISABLED); return }
        val app = applicationContext
        snapshotReadyId(message.content)?.let { eventId ->
            if (MobileNotifications.allowed(app)) runCatching {
                PushPhotoSignals.remember(app, profile.id, instance, eventId)
                EventPreviewWorker.enqueueReady(app, profile.id, instance, eventId)
            }.onFailure { log(DiagnosticCode.PUSH_PREVIEW_MISSING) }
            return
        }
        val envelope = runCatching { PushEnvelope.parse(message.content) }.getOrNull()
        if (envelope == null) { log(DiagnosticCode.PUSH_PARSE_FAILED); return }
        AppDiagnostics.record(DiagnosticCode.PUSH_PARSED, DiagnosticArea.PUSH, profile.id, envelope.eventId, envelope.cameraId)
        if (!envelope.preview || !MobileNotifications.allowed(app)) {
            runCatching { MobileNotifications.show(app, profile, envelope) }.onFailure { log(DiagnosticCode.PUSH_POST_FAILED) }
            return
        }
        previewScope.launch {
            showPushWithPreview(envelope, authorized = {
                val current = PushStore(app).byInstance(instance)
                val vault = ProfileVault(app)
                current?.profileId == profile.id && current.enabled && profile in vault.profiles() &&
                    runCatching { vault.signIn(profile.id) }.getOrNull() != null
            }, fetch = { prepareEventPreview(app, profile, envelope) }, post = { image ->
                runCatching { MobileNotifications.show(app, profile, envelope, image) }
                    .onFailure { log(DiagnosticCode.PUSH_POST_FAILED) }.getOrDefault(false)
            }, deferPhoto = {
                runCatching {
                    if (!envelope.previewUpdate) EventPreviewWorker.enqueue(app, profile.id, instance, envelope)
                    else if (PushPhotoSignals.has(app, profile.id, instance, envelope.eventId))
                        EventPreviewWorker.enqueueReady(app, profile.id, instance, envelope.eventId, cardJustPosted = true)
                }
                    .onFailure { AppDiagnostics.record(DiagnosticCode.PUSH_PREVIEW_MISSING, DiagnosticArea.PUSH,
                        profile.id, envelope.eventId, envelope.cameraId) }
            })
        }
    }
    override fun onRegistrationFailed(reason: FailedReason, instance: String) {
        val state = when (reason) {
            FailedReason.NETWORK -> PushStatus.PROVIDER_NETWORK
            FailedReason.ACTION_REQUIRED -> PushStatus.PROVIDER_ACTION
            else -> PushStatus.PROVIDER_FAILED
        }
        // Typed diagnostic only: never log the token, endpoint or packet.
        android.util.Log.w("KMVMS-Push", "registration_${reason.name}")
        PushStore(this).byInstance(instance)?.let { PushStore(this).status(it.profileId, state) }
    }
    override fun onUnregistered(instance: String) { failure(instance) }
    override fun onTempUnavailable(instance: String) {
        PushStore(this).byInstance(instance)?.let { PushStore(this).status(it.profileId, PushStatus.TEMPORARY) }
    }
    private fun failure(instance: String) {
        PushStore(this).byInstance(instance)?.let { PushStore(this).status(it.profileId, PushStatus.FAILED) }
    }
}
