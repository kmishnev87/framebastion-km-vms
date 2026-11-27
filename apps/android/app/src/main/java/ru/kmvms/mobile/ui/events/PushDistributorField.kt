package ru.kmvms.mobile.ui.events

import android.content.Context
import androidx.compose.foundation.layout.*
import androidx.compose.material.icons.Icons
import androidx.compose.material.icons.filled.KeyboardArrowDown
import androidx.compose.material3.*
import androidx.compose.runtime.*
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.platform.testTag
import androidx.compose.ui.res.stringResource
import androidx.compose.ui.text.style.TextOverflow
import androidx.compose.ui.unit.dp
import org.unifiedpush.android.connector.UnifiedPush
import ru.kmvms.mobile.R
import ru.kmvms.mobile.data.ProfileVault
import ru.kmvms.mobile.push.PushStatus
import ru.kmvms.mobile.push.PushStore
import ru.kmvms.mobile.ui.Accent
import ru.kmvms.mobile.ui.Muted

internal data class PushDistributors(val current: String? = null, val available: List<Pair<String, String>> = emptyList()) {
    val alternatives get() = available.filter { it.first != current }
    val canChoose get() = alternatives.isNotEmpty() && (current != null || available.size > 1)
    fun selectable(packageName: String) = canChoose && alternatives.any { it.first == packageName }
}

internal fun discoverPushDistributors(context: Context): PushDistributors {
    val current = runCatching { UnifiedPush.getSavedDistributor(context) }.getOrNull()?.takeIf(String::isNotBlank)
    val installed = runCatching { UnifiedPush.getDistributors(context) }.getOrDefault(emptyList())
    val manager = context.packageManager
    val embedded = context.packageName
    val playServices = runCatching { manager.getApplicationInfo("com.google.android.gms", 0).enabled }.getOrDefault(false)
    val candidates = installed.filter { it != embedded || playServices }
    return PushDistributors(current, (candidates + listOfNotNull(current)).distinct().map { name ->
        val label = if (name == embedded) context.getString(R.string.push_service_embedded)
        else runCatching { manager.getApplicationLabel(manager.getApplicationInfo(name, 0)).toString() }.getOrDefault(name)
        name to label
    }.sortedWith(compareBy(String.CASE_INSENSITIVE_ORDER) { it.second }))
}

internal fun switchPushDistributor(context: Context, name: String): Boolean {
    val discovered = discoverPushDistributors(context)
    if (!discovered.selectable(name)) return false
    val profiles = ProfileVault(context)
    val store = PushStore(context)
    val active = profiles.profiles().mapNotNull { profile ->
        store.binding(profile.id)?.takeIf { it.transportActive &&
            runCatching { profiles.signIn(profile.id) }.getOrNull() != null }
    }
    // The connector's distributor is device-wide. Keep the independent
    // per-NAS switches; only refresh the registrations that already opted in.
    UnifiedPush.saveDistributor(context, name)
    var failed = false
    active.forEach { previous ->
        store.binding(previous.profileId)?.takeIf { it.revision == previous.revision && it.transportActive }?.let { current ->
            store.status(current.profileId, PushStatus.REGISTERING, current.revision)
            runCatching { UnifiedPush.register(context, current.instance, vapid = current.vapid) }
                .onFailure {
                    store.status(current.profileId, PushStatus.PROVIDER_FAILED, current.revision)
                    failed = true
                }
        }
    }
    return !failed
}

@Composable internal fun PushDistributorField(registration: PushRegistrationUi, tag: String) {
    val choices = registration.distributors
    var expanded by remember(choices.current, choices.available) { mutableStateOf(false) }
    val name = choices.available.find { it.first == choices.current }?.second
        ?: stringResource(if (registration.binding?.status == PushStatus.READY) R.string.push_service_connected else R.string.push_service_none)
    Row(Modifier.fillMaxWidth().testTag(tag + "-row"), verticalAlignment = Alignment.CenterVertically) {
        Text(stringResource(R.string.push_service_label, name), modifier = Modifier.weight(1f),
            style = MaterialTheme.typography.bodySmall, color = Muted, maxLines = 2, overflow = TextOverflow.Ellipsis)
        if (choices.canChoose) Box {
            IconButton(onClick = { expanded = true }, enabled = !registration.busy, modifier = Modifier.width(44.dp).testTag(tag)) {
                Icon(Icons.Default.KeyboardArrowDown, stringResource(R.string.push_choose_service), tint = Accent)
            }
            DropdownMenu(expanded = expanded, onDismissRequest = { expanded = false }) {
                choices.available.forEach { (id, label) ->
                    DropdownMenuItem(text = { Text(label) }, enabled = choices.selectable(id), onClick = {
                        expanded = false
                        registration.selectProvider(id)
                    })
                }
            }
        }
    }
}
