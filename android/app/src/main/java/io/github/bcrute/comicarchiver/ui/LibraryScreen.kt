package io.github.bcrute.comicarchiver.ui

import androidx.activity.compose.BackHandler
import androidx.compose.foundation.clickable
import androidx.compose.foundation.layout.heightIn
import androidx.compose.foundation.rememberScrollState
import androidx.compose.foundation.verticalScroll
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.lazy.LazyColumn
import androidx.compose.foundation.lazy.LazyRow
import androidx.compose.foundation.lazy.items
import androidx.compose.foundation.lazy.rememberLazyListState
import androidx.compose.material.icons.Icons
import androidx.compose.material.icons.filled.KeyboardArrowDown
import androidx.compose.material.icons.filled.KeyboardArrowUp
import androidx.compose.material.icons.filled.MoreVert
import androidx.compose.material3.Icon
import androidx.compose.material3.IconButton
import androidx.compose.material3.Button
import androidx.compose.material3.Card
import androidx.compose.material3.DropdownMenu
import androidx.compose.material3.DropdownMenuItem
import androidx.compose.material3.FilterChip
import androidx.compose.material3.OutlinedTextField
import androidx.compose.material3.TextButton
import androidx.compose.material3.LinearProgressIndicator
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.OutlinedButton
import androidx.compose.material3.Text
import androidx.compose.runtime.LaunchedEffect
import androidx.compose.runtime.key
import io.github.bcrute.comicarchiver.controller.SavedFileItem
import io.github.bcrute.comicarchiver.controller.SeriesFiles
import io.github.bcrute.comicarchiver.controller.CatalogState
import io.github.bcrute.comicarchiver.controller.EpisodeList
import io.github.bcrute.comicarchiver.controller.SiteChoice
import io.github.bcrute.comicarchiver.controller.CatalogQuery
import androidx.compose.runtime.Composable
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.saveable.rememberSaveable
import androidx.compose.runtime.setValue
import androidx.compose.foundation.layout.Box
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.platform.testTag
import androidx.compose.ui.semantics.LiveRegionMode
import androidx.compose.ui.semantics.Role
import androidx.compose.ui.semantics.contentDescription
import androidx.compose.ui.semantics.liveRegion
import androidx.compose.ui.semantics.semantics
import androidx.compose.ui.semantics.stateDescription
import androidx.compose.ui.text.style.TextOverflow
import androidx.compose.ui.unit.dp
import io.github.bcrute.comicarchiver.library.FolderLibraryState
import io.github.bcrute.comicarchiver.words.say

/**
 * Library plus the batch-export panel. The list renders what the controller reports as
 * finished; the export panel renders the SAF exporter's journal-backed state. Folder
 * picking (ACTION_OPEN_DOCUMENT_TREE and its persisted grant) is launched by app
 * assembly — this screen only asks for it through [onPickFolder] — and the export run
 * itself is the exporter wired by the native line.
 */
@Composable
fun LibraryScreen(
    series: List<LibrarySeriesUi>, exportState: ExportPanelStateUi,
    onPickFolder: () -> Unit, onStartExport: () -> Unit, onStopExport: () -> Unit,
    catalog: CatalogState = CatalogState(),
    onCatalogQuery: (CatalogQuery, Boolean) -> Unit = { _, _ -> },
    onOpenFile: (String) -> Unit = {},
    folderState: FolderLibraryState = FolderLibraryState(),
    onFolderLoad: () -> Unit = {}, onOpenFolder: () -> Unit = {}, onCloseFolder: () -> Unit = {},
    onFolderQuery: (CatalogQuery, Boolean) -> Unit = { _, _ -> }, onOpenFolderFile: (String) -> Unit = {},
    actionsEnabled: Boolean = true,
    compactEditing: Boolean = false,
    comicsFolder: @Composable () -> Unit = {},
    onWorkingLibrary: (() -> Unit)? = null,
    activeLibrary: String? = null,
    showFilesRequested: Boolean = false,
    onFilesRequestConsumed: () -> Unit = {},
    requestedProvider: String? = null,
    onComicsRequestConsumed: () -> Unit = {},
    onChooseComics: (Boolean, String?, String?, String?) -> Unit = { _, _, _, _ -> },
    comicChoicesBusy: Boolean = false,
    comicChoicesNotice: String? = null,
    sites: List<SiteChoice> = emptyList(),
    episodes: Map<String, EpisodeList> = emptyMap(),
    onLoadEpisodes: (String, String?) -> Unit = { _, _ -> },
    bulkChoices: Map<String, String> = emptyMap(),
    leftOut: Map<String, String> = emptyMap(),
    onRefreshEpisodes: () -> Unit = {},
    seriesFiles: Map<String, SeriesFiles> = emptyMap(),
    onLoadSeriesFiles: (String, Boolean) -> Unit = { _, _ -> },
) {
    var view by rememberSaveable { mutableStateOf("Files") }
    // The series opened in the Series view, by folder. Kept here so they are still open after another view.
    var openedSeries by rememberSaveable { mutableStateOf(listOf<String>()) }
    var options by remember { mutableStateOf(false) }
    BackHandler(enabled = view in setOf("Export", "Folder", "Episodes")) { view = "Files" }
    LaunchedEffect(showFilesRequested) {
        if (showFilesRequested) { view = "Files"; onFilesRequestConsumed() }
    }
    LaunchedEffect(requestedProvider) {
        if (requestedProvider != null) view = "Episodes"
    }
    val viewScroll = rememberLazyListState()
    var previousView by remember { mutableStateOf(view) }
    LaunchedEffect(view) {
        val switched = previousView != view
        previousView = view
        // Returning from another app restores this pane. Reloading an existing
        // page hides its rows during loading and clamps the saved list to the top.
        if (view == "Files" && !catalog.loading && (switched || catalog.page == null))
            onCatalogQuery(catalog.query, false)
    }
    Column(Modifier.fillMaxSize()) {
        if (!compactEditing && onWorkingLibrary != null) {
            Box(Modifier.fillMaxWidth().padding(horizontal = 16.dp)) {
                ActiveLibraryRow(activeLibrary, onWorkingLibrary)
            }
        }
        if (!compactEditing) Row(Modifier.fillMaxWidth().padding(horizontal = 16.dp)) {
            LazyRow(Modifier.weight(1f).testTag("library-views"), state = viewScroll,
                horizontalArrangement = Arrangement.spacedBy(8.dp)) {
                items(listOf("Files", "Series")) { choice ->
                    FilterChip(selected = view == choice, onClick = { view = choice }, label = { Text(libraryLabel(choice)) })
                }
            }
            Box {
                IconButton(onClick = { options = true }) {
                    Icon(Icons.Default.MoreVert, contentDescription = say("library.library_options"))
                }
                DropdownMenu(options, onDismissRequest = { options = false }) {
                    DropdownMenuItem(text = { Text(say("library.choose_downloads")) }, onClick = { options = false; view = "Episodes" })
                    DropdownMenuItem(text = { Text(say("library.browse_folder")) }, onClick = { options = false; view = "Folder" })
                    DropdownMenuItem(text = { Text(say("library.export_files")) }, onClick = { options = false; view = "Export" })
                }
            }
        }
        if (view != "Export" && exportState.phase == ExportPhaseUi.RUNNING)
            TextButton(onClick = { view = "Export" }) { Text(say("library.export_running_view_progress")) }

        Box(Modifier.weight(1f)) {
            if (view == "Export") Column(Modifier.fillMaxSize().verticalScroll(rememberScrollState()).padding(20.dp),
                verticalArrangement = Arrangement.spacedBy(12.dp)) {
                Text(say("library.export_files"), style = MaterialTheme.typography.headlineMedium)
                Text(say("library.copy_finished_archives_to_a_folder"))
                ExportPanel(exportState, onPickFolder, onStartExport, onStopExport, actionsEnabled)
            }
            else if (view == "Series") SeriesLibraryScreen(series, seriesFiles, catalog, openedSeries,
                { openedSeries = it }, onLoadSeriesFiles, onOpenFile, actionsEnabled)
            else if (view == "Episodes") EpisodeLibraryScreen(sites, episodes, onLoadEpisodes, onRefreshEpisodes,
                onChooseComics, comicChoicesBusy || !actionsEnabled, comicChoicesNotice, requestedProvider, bulkChoices, leftOut, onComicsRequestConsumed)
            else if (view == "Folder") FolderLibraryScreen(folderState, onFolderLoad, onOpenFolder,
                onCloseFolder, onFolderQuery, onOpenFolderFile)
            else SavedFilesScreen(catalog, onCatalogQuery, onOpenFile, suggestion = comicsFolder) {}
        }
    }
}

/**
 * The saved series, one card each. A card opens to the series' saved episodes on this device, first episode
 * first, each with Open: the files themselves, so a card that says three are saved opens to three. Opening
 * a card reads only what is saved; it starts no download and asks the site nothing.
 */
@Composable
private fun SeriesLibraryScreen(series: List<LibrarySeriesUi>, files: Map<String, SeriesFiles>, catalog: CatalogState,
                                opened: List<String>, onOpened: (List<String>) -> Unit,
                                onLoad: (String, Boolean) -> Unit, onOpen: (String) -> Unit, ready: Boolean) {
    // An open card's files are read when it opens, and again whenever the card's own count of them changes.
    series.filter { it.folder in opened }.forEach { item ->
        key(item.folder) { LaunchedEffect(item.savedCount, ready) { if (ready) onLoad(item.folder, false) } }
    }
    var query by rememberSaveable { mutableStateOf("") }
    var format by rememberSaveable { mutableStateOf("All") }
    var sort by rememberSaveable { mutableStateOf("Title A–Z") }
    var sortOpen by remember { mutableStateOf(false) }
    val matches = remember(series, query, format, sort) {
        val needle = query.trim()
        val filtered = series.filter {
            it.title.contains(needle, ignoreCase = true) &&
                (format == "All" || it.formatLabel == if (format == "Comics") "CBZ" else "EPUB")
        }
        val byTitle = compareBy<LibrarySeriesUi> { it.title.lowercase(java.util.Locale.ROOT) }
            .thenBy { it.seriesId }
        when (sort) {
            "Title Z–A" -> filtered.sortedWith(byTitle.reversed())
            "Most saved" -> filtered.sortedWith(
                compareByDescending<LibrarySeriesUi> { it.savedCount }.then(byTitle))
            else -> filtered.sortedWith(byTitle)
        }
    }
    LazyColumn(
        modifier = Modifier.fillMaxSize().padding(16.dp).testTag("series-library-list"),
        verticalArrangement = Arrangement.spacedBy(12.dp),
    ) {
        item {
            Column(verticalArrangement = Arrangement.spacedBy(8.dp)) {
                Text(say("app.library"), style = MaterialTheme.typography.headlineSmall)
                OutlinedTextField(
                    value = query,
                    onValueChange = { query = it.take(200) },
                    label = { Text(say("library.find_saved_series")) },
                    singleLine = true,
                    modifier = Modifier.fillMaxWidth(),
                    trailingIcon = if (query.isNotEmpty()) {
                        { TextButton(onClick = { query = "" }) { Text(say("library.clear_search")) } }
                    } else null,
                )
                LazyRow(horizontalArrangement = Arrangement.spacedBy(8.dp)) {
                    items(listOf("All", "Comics", "Novels")) { choice ->
                        FilterChip(
                            selected = format == choice,
                            onClick = { format = choice },
                            label = { Text(libraryLabel(choice)) },
                        )
                    }
                }
                Row(Modifier.fillMaxWidth(), horizontalArrangement = Arrangement.SpaceBetween) {
                    Text(say("library.of_series", "size" to matches.size, "size2" to series.size), Modifier.weight(1f))
                    Box {
                        TextButton(onClick = { sortOpen = true }) { Text(say("library.sort", "sort" to libraryLabel(sort))) }
                        DropdownMenu(expanded = sortOpen, onDismissRequest = { sortOpen = false }) {
                            listOf("Title A–Z", "Title Z–A", "Most saved").forEach { choice ->
                                DropdownMenuItem(
                                    text = { Text(libraryLabel(choice)) },
                                    onClick = { sort = choice; sortOpen = false },
                                )
                            }
                        }
                    }
                }
            }
        }
        if (series.isEmpty()) {
            item {
                Text(
                    say("library.nothing_finished_yet_saved_comics_appear"),
                    style = MaterialTheme.typography.bodyMedium,
                )
            }
        } else if (matches.isEmpty()) {
            item { Text(say("library.no_saved_series_match_these_filters")) }
        } else {
            matches.forEach { entry ->
                val open = entry.folder in opened
                item(key = "series/${entry.folder}") {
                    SeriesCard(entry, open) { onOpened(if (open) opened - entry.folder else opened + entry.folder) }
                }
                if (!open) return@forEach
                val list = files[entry.folder]
                list?.rows.orEmpty().forEach { file ->
                    item(key = "file/${entry.folder}/${file.key}") { SeriesFileRow(file, entry.title, catalog, onOpen) }
                }
                // What stands under the rows: still reading, could not read, more to read, or nothing saved.
                val tag = "series-files-${entry.folder}"
                when {
                    list == null || (list.loading && !list.loaded) -> item(key = "$tag/loading") {
                        Text(say("library.loading"), Modifier.padding(start = 16.dp).testTag("$tag-loading"))
                    }
                    list.failed -> item(key = "$tag/failed") {
                        TextButton(onClick = { onLoad(entry.folder, false) }, enabled = ready,
                            modifier = Modifier.padding(start = 4.dp).testTag("$tag-retry")) {
                            Text(say("library.could_not_read_retry"))
                        }
                    }
                    list.more -> item(key = "$tag/more") {
                        TextButton(onClick = { onLoad(entry.folder, true) }, enabled = ready && !list.loading,
                            modifier = Modifier.padding(start = 4.dp).testTag("$tag-more")) {
                            Text(if (list.loading) say("library.loading") else say("library.more_episodes"))
                        }
                    }
                    list.rows.isEmpty() -> item(key = "$tag/none") {
                        Text(say("library.no_saved_files_in_this_view"), Modifier.padding(start = 16.dp))
                    }
                }
            }
        }
    }
}

/**
 * One series. The whole card is the button that opens and closes its episodes; the arrow at its end says which
 * way it will go. An arrow, not the small text marker of the recorded list: on a phone that marker is easy to miss,
 * and a card without a visible sign reads as a label.
 */
@Composable
private fun SeriesCard(item: LibrarySeriesUi, open: Boolean, onToggle: () -> Unit) {
    Card(Modifier.fillMaxWidth()) {
        Row(Modifier.fillMaxWidth().heightIn(min = 48.dp)
            .clickable(role = Role.Button, onClick = onToggle)
            .semantics { stateDescription = if (open) say("library.expanded") else say("library.collapsed") }
            .padding(12.dp).testTag("series-${item.folder}"),
            horizontalArrangement = Arrangement.spacedBy(8.dp), verticalAlignment = Alignment.CenterVertically) {
            Column(Modifier.weight(1f)) {
                Text(item.title, style = MaterialTheme.typography.titleSmall)
                Text(
                    say("library.of_saved", "savedCount" to item.savedCount, "episodeCount" to item.episodeCount, "formatLabel" to item.formatLabel),
                    style = MaterialTheme.typography.bodySmall,
                )
            }
            // The state is said by the card itself, so the arrow is for the eye only.
            Icon(if (open) Icons.Default.KeyboardArrowUp else Icons.Default.KeyboardArrowDown, contentDescription = null,
                modifier = Modifier.testTag(if (open) "series-arrow-up" else "series-arrow-down"))
        }
    }
}

/** One saved episode under its series. Open hands the file to the device's reader, as Open does in Files. */
@Composable
private fun SeriesFileRow(file: SavedFileItem, series: String, catalog: CatalogState, onOpen: (String) -> Unit) {
    Row(Modifier.fillMaxWidth().padding(start = 16.dp).testTag("series-file-${file.key}"),
        horizontalArrangement = Arrangement.spacedBy(8.dp), verticalAlignment = Alignment.CenterVertically) {
        Column(Modifier.weight(1f)) {
            Text(file.title, maxLines = 2, overflow = TextOverflow.Ellipsis, style = MaterialTheme.typography.bodyLarge)
            Text("${file.type} · ${file.size}", style = MaterialTheme.typography.bodySmall)
            if (file.openId != null && catalog.feedbackFor == file.openId) catalog.feedback?.let {
                Text(it, style = MaterialTheme.typography.bodySmall,
                    modifier = Modifier.semantics { liveRegion = LiveRegionMode.Polite })
            }
        }
        file.openId?.let { id ->
            val opening = catalog.openingId == id
            val action = if (opening) say("library.opening") else say("library.open")
            OutlinedButton(onClick = { onOpen(id) }, enabled = catalog.openingId == null,
                modifier = Modifier.semantics { contentDescription = "$action ${file.title}, $series. ${file.filename}" }) {
                Text(if (opening) say("library.opening_2") else say("library.open"))
            }
        }
    }
}

@Composable
internal fun ExportPanel(
    state: ExportPanelStateUi,
    onPickFolder: () -> Unit,
    onStartExport: () -> Unit,
    onStopExport: () -> Unit,
    actionsEnabled: Boolean = true,
) {
    Card(Modifier.fillMaxWidth()) {
        Column(Modifier.padding(12.dp), verticalArrangement = Arrangement.spacedBy(8.dp)) {
            Text(say("library.export"), style = MaterialTheme.typography.titleMedium)
            Text(
                say("library.copies_finished_cbz_and_epub_files"),
                style = MaterialTheme.typography.bodySmall,
            )
            state.progress?.let { p ->
                if (p.total > 0) {
                    LinearProgressIndicator(
                        progress = {
                            (p.verified + p.alreadyVerified).toFloat() / p.total
                        },
                        modifier = Modifier.fillMaxWidth(),
                    )
                    Text(
                        say("library.of_verified", "value" to (p.verified + p.alreadyVerified), "total" to p.total) +
                            (if (p.failed > 0) say("library.failed", "failed" to p.failed) else ""),
                        style = MaterialTheme.typography.bodySmall,
                    )
                }
            }
            state.lastIssue?.let { NoticeCard(NoticeUi(it)) }
            if (state.phase == ExportPhaseUi.ALL_VERIFIED) Text(say("library.last_export_verified"))
            Row(Modifier.fillMaxWidth(), horizontalArrangement = Arrangement.spacedBy(12.dp)) {
                when (state.phase) {
                    ExportPhaseUi.NOT_PICKED, ExportPhaseUi.GRANT_LOST -> Button(
                        enabled = actionsEnabled,
                        onClick = onPickFolder,
                        modifier = Modifier.weight(1f),
                    ) { Text(say("library.choose_export_folder")) }

                    ExportPhaseUi.READY, ExportPhaseUi.INTERRUPTED,
                    ExportPhaseUi.FINISHED_WITH_FAILURES, ExportPhaseUi.ALL_VERIFIED,
                    -> Button(
                        enabled = actionsEnabled,
                        onClick = onStartExport,
                        modifier = Modifier.weight(1f),
                    ) {
                        Text(
                            when (state.phase) {
                                ExportPhaseUi.INTERRUPTED -> say("library.continue_export")
                                ExportPhaseUi.FINISHED_WITH_FAILURES -> say("library.retry_failed_files")
                                else -> say("library.export_all")
                            },
                        )
                    }

                    ExportPhaseUi.RUNNING -> OutlinedButton(
                        onClick = onStopExport,
                        modifier = Modifier.weight(1f),
                    ) { Text(say("library.stop_export")) }
                }
            }
            if (state.phase in setOf(ExportPhaseUi.READY, ExportPhaseUi.INTERRUPTED,
                    ExportPhaseUi.FINISHED_WITH_FAILURES, ExportPhaseUi.ALL_VERIFIED)) {
                TextButton(onClick = onPickFolder, modifier = Modifier.fillMaxWidth()) {
                    Text(say("library.change_export_folder"))
                }
            }
        }
    }
}

/** The words for a choice the Library screens keep by a fixed name. */
internal fun libraryLabel(choice: String): String = when (choice) {
    "Files" -> say("library.view.files")
    "Series" -> say("library.view.series")
    "Folder" -> say("library.view.folder")
    "Episodes" -> say("library.view.episodes")
    "All" -> say("library.format.all")
    "Comics" -> say("library.format.comics")
    "Novels" -> say("library.format.novels")
    "Title A–Z" -> say("library.sort.title_a_z")
    "Title Z–A" -> say("library.sort.title_z_a")
    "Most saved" -> say("library.sort.most_saved")
    else -> choice
}
