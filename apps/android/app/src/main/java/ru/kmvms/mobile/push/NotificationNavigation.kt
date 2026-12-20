package ru.kmvms.mobile.push

import android.content.Intent
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.asStateFlow
import ru.kmvms.mobile.core.EventAction
import java.net.URI
import java.util.UUID

data class NotificationOpen(val profileId: String, val eventId: String?, val action: EventAction, val key: String = UUID.randomUUID().toString())

object NotificationNavigation {
    private val mutable = MutableStateFlow<NotificationOpen?>(null)
    val pending = mutable.asStateFlow()
    fun accept(intent: Intent?) { parse(intent?.dataString)?.let { mutable.value = it } }
    internal fun events(profileId: String) { mutable.value = NotificationOpen(profileId, null, EventAction.OPEN) }
    internal fun live(profileId: String) { mutable.value = NotificationOpen(profileId, null, EventAction.LIVE) }
    fun consume(key: String) { if (mutable.value?.key == key) mutable.value = null }
    fun parse(value: String?): NotificationOpen? = runCatching {
        val uri = URI(value ?: return null)
        require(uri.scheme == "kmvms" && uri.rawAuthority == "notification" && uri.query == null && uri.fragment == null)
        val parts = uri.path.split('/').filter(String::isNotBlank)
        if (parts.size == 2 && parts[1] == "history") {
            require(parts[0].length == 36 && UUID.fromString(parts[0]).toString() == parts[0].lowercase())
            return@runCatching NotificationOpen(parts[0], null, EventAction.OPEN)
        }
        require(parts.size == 3)
        parts.take(2).forEach { require(it.length == 36 && UUID.fromString(it).toString() == it.lowercase()) }
        NotificationOpen(parts[0], parts[1], when (parts[2]) { "open" -> EventAction.OPEN; "live" -> EventAction.LIVE; "archive" -> EventAction.RECORDING; else -> error("action") })
    }.getOrNull()
}
