package io.github.bcrute.comicarchiver.ui

import android.text.format.Formatter
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.FlowRow
import androidx.compose.foundation.layout.padding
import androidx.compose.material3.AlertDialog
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.OutlinedButton
import androidx.compose.material3.Text
import androidx.compose.material3.TextButton
import androidx.compose.runtime.*
import androidx.compose.ui.Modifier
import androidx.compose.ui.platform.LocalContext
import androidx.compose.ui.unit.dp
import io.github.bcrute.comicarchiver.export.*
import io.github.bcrute.comicarchiver.words.say
import kotlinx.coroutines.CancellationException

@OptIn(androidx.compose.foundation.layout.ExperimentalLayoutApi::class)
@Composable
internal fun ComicsFolderCard(folder: ComicsFolder, settings: Boolean, ready: Boolean, pick: () -> Unit) {
    val state by folder.state.collectAsState()
    val pending = state.phase == FolderCopyPhase.PENDING || state.phase == FolderCopyPhase.PICK_AGAIN
    if (!settings && state.dismissed && !pending) return
    var showPreview by remember { mutableStateOf(false) }
    var preview by remember { mutableStateOf<FolderPreview?>(null) }
    var failed by remember { mutableStateOf(false) }
    if (showPreview) {
        LaunchedEffect(folder) {
            try { preview = folder.preview() }
            catch (cancelled: CancellationException) { throw cancelled }
            catch (_: Exception) { failed = true }
        }
        AlertDialog(onDismissRequest = { showPreview = false },
            title = { Text(say("library.comics_folder")) },
            text = {
                val facts = preview
                Text(when {
                    facts != null -> say("library.folder_preview", "count" to facts.count,
                        "size" to Formatter.formatFileSize(LocalContext.current, facts.bytes))
                    failed -> say("library.folder_preview_error")
                    else -> say("library.folder_counting")
                })
            },
            confirmButton = {
                TextButton(enabled = preview != null && ready, onClick = { showPreview = false; pick() }) {
                    Text(say("library.folder_continue"))
                }
            },
            dismissButton = { TextButton(onClick = { showPreview = false }) { Text(say("app.cancel")) } })
    }
    Column(Modifier.padding(vertical = 6.dp)) {
        Text(say("library.comics_folder"), style = MaterialTheme.typography.titleMedium)
        Text(when (state.phase) {
            FolderCopyPhase.PENDING -> say("library.folder_pending")
            FolderCopyPhase.PICK_AGAIN -> say("library.folder_lost")
            FolderCopyPhase.COPYING -> say("library.folder_copying")
            FolderCopyPhase.VERIFIED -> say("library.folder_verified")
            FolderCopyPhase.IDLE -> if (state.enabled) say("library.folder_enabled") else say("library.folder_offer")
        })
        if (settings && state.enabled) Text(say("library.folder_kept"))
        FlowRow {
            if (state.phase == FolderCopyPhase.PENDING) {
                OutlinedButton(enabled = ready, onClick = { folder.refresh(retry = true) }) { Text(say("downloads.try_again")) }
            }
            if (settings || state.phase != FolderCopyPhase.PENDING) {
                OutlinedButton(enabled = ready, onClick = { preview = null; failed = false; showPreview = true }) {
                    Text(if (state.enabled && !pending) say("library.folder_change") else say("library.folder_choose"))
                }
            }
            if (settings && state.enabled) TextButton(onClick = folder::disable) { Text(say("library.folder_disable")) }
            if (!settings && !state.enabled) TextButton(onClick = folder::dismiss) { Text(say("library.folder_later")) }
        }
    }
}
