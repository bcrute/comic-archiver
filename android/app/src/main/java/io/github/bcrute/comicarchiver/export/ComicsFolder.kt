package io.github.bcrute.comicarchiver.export

import android.content.Context
import android.content.Intent
import android.net.Uri
import kotlinx.coroutines.CancellationException
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.asStateFlow
import kotlinx.coroutines.launch
import kotlinx.coroutines.withContext

internal data class ArchiveStamp(val bytes: Long, val modified: Long)
internal data class FolderPreview(val count: Int, val bytes: Long)
internal enum class FolderCopyPhase { IDLE, COPYING, VERIFIED, PENDING, PICK_AGAIN }
internal data class ComicsFolderState(val enabled: Boolean, val dismissed: Boolean,
                                     val phase: FolderCopyPhase = FolderCopyPhase.IDLE)

/** One explicit choice for all sites in a working library. Public actions run on the main thread. */
internal class ComicsFolder(
    private val context: Context,
    library: String,
    private val scope: CoroutineScope,
    private val current: () -> Boolean,
    private val sources: () -> List<SafExportRuntime>,
    private val documents: DocumentsAdapter = ContentResolverDocumentsAdapter(context),
) {
    private val prefs = context.getSharedPreferences(PREFS, Context.MODE_PRIVATE)
    private val folderKey = "tree/$library"
    private val dismissKey = "dismissed/$library"
    private var tree = prefs.getString(folderKey, null)
    private val mutable = MutableStateFlow(ComicsFolderState(tree != null, prefs.getBoolean(dismissKey, false)))
    val state = mutable.asStateFlow()
    @Volatile private var generation = 0L
    private var running = false
    private var requested = false
    // Cleared on restart or re-pick, so the persistent journal verifies actual destination bytes again.
    private val checked = mutableMapOf<SafExportRuntime, Map<String, ArchiveStamp>>()

    suspend fun preview(): FolderPreview {
        val sites = sources()
        return withContext(Dispatchers.IO) {
            val files = sites.flatMap { it.inventory().values }
            FolderPreview(files.size, files.sumOf { it.bytes })
        }
    }

    fun dismiss() {
        prefs.edit().putBoolean(dismissKey, true).apply()
        mutable.value = mutable.value.copy(dismissed = true)
    }

    fun choose(uri: Uri) {
        if (!current()) return
        context.contentResolver.takePersistableUriPermission(uri,
            Intent.FLAG_GRANT_READ_URI_PERMISSION or Intent.FLAG_GRANT_WRITE_URI_PERMISSION)
        prefs.edit().putString(folderKey, uri.toString()).putBoolean(dismissKey, true).apply()
        tree = uri.toString()
        reset()
        refresh()
    }

    fun disable() {
        prefs.edit().remove(folderKey).putBoolean(dismissKey, true).apply()
        tree = null
        reset()
    }

    private fun reset() {
        generation++
        requested = false
        checked.clear()
        mutable.value = ComicsFolderState(tree != null, true)
    }

    fun refresh(retry: Boolean = false) {
        if (tree == null || !current()) return
        if (!retry && state.value.phase in setOf(FolderCopyPhase.PENDING, FolderCopyPhase.PICK_AGAIN)) return
        requested = true
        if (running) return
        running = true
        scope.launch {
            try {
                while (requested && current()) {
                    requested = false
                    val target = tree ?: break
                    val version = generation
                    try {
                        val phase = synchronize(SafExportTarget(target), version)
                        if (generation == version) {
                            mutable.value = mutable.value.copy(phase = phase)
                            if (phase != FolderCopyPhase.VERIFIED) requested = false
                        }
                    } catch (cancelled: CancellationException) {
                        throw cancelled
                    } catch (_: Exception) {
                        if (generation == version) {
                            mutable.value = mutable.value.copy(phase = FolderCopyPhase.PENDING)
                            requested = false
                        }
                    }
                }
            } finally {
                running = false
            }
        }
    }

    private suspend fun synchronize(target: SafExportTarget, version: Long): FolderCopyPhase {
        val stopped = { generation != version || !current() }
        val permitted = withContext(Dispatchers.IO) {
            context.contentResolver.persistedUriPermissions.any {
                it.uri.toString() == target.treeUriString && it.isReadPermission && it.isWritePermission
            }
        }
        if (!permitted) return FolderCopyPhase.PICK_AGAIN
        try {
            withContext(Dispatchers.IO) { documents.rootFolder(target) }
        } catch (failure: DocumentsException) {
            return if (failure.code == DocumentsCode.GRANT_LOST) FolderCopyPhase.PICK_AGAIN else FolderCopyPhase.PENDING
        }
        for (site in sources()) {
            if (stopped()) return FolderCopyPhase.IDLE
            val files = withContext(Dispatchers.IO) { site.inventory() }
            if (stopped()) return FolderCopyPhase.IDLE
            val changed = files.filter { (path, stamp) -> checked[site]?.get(path) != stamp }.keys
            if (changed.isNotEmpty()) {
                mutable.value = mutable.value.copy(phase = FolderCopyPhase.COPYING)
                val copied = withContext(Dispatchers.IO) { site.copyChanged(target, changed, stopped) }
                if (stopped()) return FolderCopyPhase.IDLE
                if (copied.grantLost) return FolderCopyPhase.PICK_AGAIN
                if (!copied.complete) return FolderCopyPhase.PENDING
            }
            checked[site] = files
        }
        return FolderCopyPhase.VERIFIED
    }

    companion object {
        private const val PREFS = "comicarchiver_comics_folders"
        fun recordedTrees(context: Context): Set<String> =
            context.getSharedPreferences(PREFS, Context.MODE_PRIVATE).all
                .filterKeys { it.startsWith("tree/") }.values.filterIsInstance<String>().toSet()
    }
}
