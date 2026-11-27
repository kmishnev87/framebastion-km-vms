package ru.kmvms.mobile.ui

import androidx.compose.foundation.layout.*
import androidx.compose.foundation.rememberScrollState
import androidx.compose.foundation.verticalScroll
import androidx.compose.material3.*
import androidx.compose.runtime.*
import androidx.compose.ui.Modifier
import androidx.compose.ui.platform.LocalConfiguration
import androidx.compose.ui.platform.testTag
import androidx.compose.ui.res.painterResource
import androidx.compose.ui.res.stringResource
import androidx.compose.ui.unit.dp
import ru.kmvms.mobile.R
import ru.kmvms.mobile.update.ReleaseNotes

@Composable internal fun UpdateNotesIcon(version: String, notes: ReleaseNotes?, tag: String) {
    var open by remember(version, notes, tag) { mutableStateOf(false) }
    IconButton(onClick = { open = true }, modifier = Modifier.testTag(tag)) {
        Icon(painterResource(R.drawable.ic_release_notes), stringResource(R.string.update_notes_title),
            Modifier.size(20.dp), tint = Accent)
    }
    if (open) {
        val (summary, changes) = notes?.forLocale(LocalConfiguration.current.locales[0]) ?: (null to emptyList())
        AlertDialog(onDismissRequest = { open = false },
            title = { Text(stringResource(R.string.update_notes_version, version)) },
            text = {
                Column(Modifier.fillMaxWidth().heightIn(max = 390.dp).verticalScroll(rememberScrollState()),
                    verticalArrangement = Arrangement.spacedBy(9.dp)) {
                    if (summary == null && changes.isEmpty()) Text(stringResource(R.string.update_notes_empty))
                    summary?.let { Text(it) }
                    changes.forEach {
                        Row(horizontalArrangement = Arrangement.spacedBy(8.dp)) {
                            Text("•", color = Accent)
                            Text(it, Modifier.weight(1f))
                        }
                    }
                }
            }, confirmButton = { TextButton(onClick = { open = false }) { Text(stringResource(R.string.close)) } })
    }
}
