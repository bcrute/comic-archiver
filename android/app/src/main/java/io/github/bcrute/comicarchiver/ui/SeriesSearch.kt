package io.github.bcrute.comicarchiver.ui

import android.icu.lang.UCharacter
import androidx.compose.material.icons.filled.Clear
import androidx.compose.foundation.interaction.DragInteraction
import androidx.compose.foundation.layout.*
import androidx.compose.foundation.lazy.LazyListState
import androidx.compose.material3.*
import androidx.compose.runtime.*
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.focus.onFocusChanged
import androidx.compose.ui.platform.LocalFocusManager
import androidx.compose.ui.semantics.LiveRegionMode
import androidx.compose.ui.semantics.liveRegion
import androidx.compose.ui.semantics.semantics
import androidx.compose.ui.semantics.stateDescription
import androidx.compose.ui.unit.dp
import io.github.bcrute.comicarchiver.words.say
import java.text.Normalizer

/** Keep in step with episode_index.normalize_title, including non-Latin vowel marks. */
internal fun normalizedTitle(source: String): String = buildString {
    var latin = false
    var space = false
    val text = Normalizer.normalize(UCharacter.foldCase(source, true), Normalizer.Form.NFD)
    var index = 0
    while (index < text.length) {
        val c = text.codePointAt(index)
        index += Character.charCount(c)
        if (c == 39 || c == 0x2018 || c == 0x2019) continue
        when (Character.getType(c).toByte()) {
            Character.NON_SPACING_MARK, Character.COMBINING_SPACING_MARK, Character.ENCLOSING_MARK -> if (latin) continue
            else -> latin = Character.UnicodeScript.of(c) == Character.UnicodeScript.LATIN
        }
        if (Character.isWhitespace(c) || Character.isSpaceChar(c) || c == 0x85) {
            space = isNotEmpty()
        } else {
            if (space) append(' ')
            space = false
            appendCodePoint(c)
        }
    }
}

private val prefix = Regex("^[\\p{P} ]+")
internal fun titleKey(normalized: String) = normalized.replaceFirst(prefix, "")
internal fun initialOf(key: String) = when (val first = key.firstOrNull() ?: 0.toChar()) {
    in 'a'..'z' -> first.uppercaseChar().toString()
    in '0'..'9' -> "0-9"
    else -> "other"
}

internal data class Criteria(val query: String = "", val initial: String = "", val sort: String = "Title A–Z",
                             val format: String = "All") {
    val needle = normalizedTitle(query)
    val active = needle.isNotEmpty() || initial.isNotEmpty() || format != "All"
    val descending get() = sort == "Title Z–A"
}

class LibrarySearchModel : androidx.lifecycle.ViewModel() {
    private var library: String? = null
    var recorded = SeriesSession()
        private set
    var saved = SeriesSession()
        private set

    fun select(id: String) {
        if (library == id) return
        library = id
        recorded = SeriesSession()
        saved = SeriesSession()
    }
}

internal data class Place(val opened: List<String>, val key: Any?, val offset: Int)

/** Scoped to a single working library in memory. No search text goes into saved instance state. */
class SeriesSession {
    internal var criteria by mutableStateOf(Criteria())
    internal var opened by mutableStateOf(emptyList<String>())
    internal val scroll = LazyListState()
    private var original: Place? = null
    internal var restore by mutableStateOf<Place?>(null)

    internal fun change(next: Criteria, expand: List<String> = emptyList()) {
        if (next == criteria) return
        if (next.active && original == null) {
            original = restore ?: Place(opened, scroll.layoutInfo.visibleItemsInfo.firstOrNull()?.key, scroll.firstVisibleItemScrollOffset)
        }
        restore = if (!next.active) original else null
        if (!next.active) original = null
        opened = restore?.opened ?: expand
        criteria = next
        scroll.requestScrollToItem(0)
    }
}

internal data class IndexedSeries(val item: LibrarySeriesUi) {
    val title = normalizedTitle(item.title)
    val key = titleKey(title)
}

private fun compareCodePoints(a: String, b: String): Int {
    var index = 0
    while (index < a.length && index < b.length) {
        val code = a.codePointAt(index)
        val difference = code - b.codePointAt(index)
        if (difference != 0) return difference
        index += Character.charCount(code)
    }
    return a.length.compareTo(b.length)
}

internal fun matchingSeries(index: List<IndexedSeries>, criteria: Criteria): List<LibrarySeriesUi> {
    val filtered = index.filter {
        criteria.needle in it.title && (criteria.initial.isEmpty() || initialOf(it.key) == criteria.initial) &&
            (criteria.format == "All" || it.item.formatLabel == if (criteria.format == "Comics") "CBZ" else "EPUB")
    }
    val byTitle = Comparator<IndexedSeries> { a, b ->
        // UTF-16 natural order puts supplementary characters before some BMP titles.
        val compared = compareCodePoints(a.key, b.key)
        if (criteria.descending) -compared else compared
    }.thenBy { it.item.seriesId }.thenBy { it.item.folder }
    val order = if (criteria.sort == "Most saved") compareByDescending<IndexedSeries> { it.item.savedCount }.then(byTitle) else byTitle
    return filtered.sortedWith(order).map { it.item }
}

private fun letterLabel(key: String) = if (key.isEmpty()) say("library.any_letter")
    else say("library.starts_with", "letter" to when (key) {
        "other" -> say("library.initial_other")
        "0-9" -> "0–9"
        else -> key
    })

@Composable
internal fun SeriesSearch(criteria: Criteria, count: String, saved: Boolean, results: LazyListState,
                          enabled: Boolean = true,
                          change: (Criteria) -> Unit) {
    val focus = LocalFocusManager.current
    var editing by remember { mutableStateOf(false) }
    // Filtering also moves the list. Only a user drag should end editing.
    LaunchedEffect(results, focus) {
        results.interactionSource.interactions.collect { interaction ->
            if (editing && interaction is DragInteraction.Start) focus.clearFocus()
        }
    }
    var menu by remember { mutableStateOf(false) }
    var letters by remember { mutableStateOf(false) }
    fun apply(next: Criteria) {
        menu = false
        letters = false
        change(next)
    }
    Column(Modifier.fillMaxWidth().padding(horizontal = 12.dp)) {
        Row(verticalAlignment = Alignment.CenterVertically) {
            OutlinedTextField(value = criteria.query, onValueChange = {
                change(criteria.copy(query = it.substring(0, it.offsetByCodePoints(0, minOf(200, it.codePointCount(0, it.length))))))
            }, label = { Text(if (saved) say("library.find_saved_series") else say("library.find_series")) },
                singleLine = true, enabled = enabled,
                modifier = Modifier.weight(1f).onFocusChanged { editing = it.isFocused },
                trailingIcon = if (criteria.query.isEmpty()) null else ({
                    IconButton(enabled = enabled, onClick = { change(criteria.copy(query = "")) }) {
                        Icon(androidx.compose.material.icons.Icons.Default.Clear, contentDescription = say("library.clear_search"))
                    }
                }))
            Box {
                TextButton(enabled = enabled, onClick = { menu = true }, modifier = Modifier.semantics {
                    stateDescription = say("library.sort", "sort" to libraryLabel(criteria.sort))
                }) { Text(say("library.filters")) }
                DropdownMenu(menu, onDismissRequest = { menu = false }) {
                    DropdownMenuItem(text = { Text(letterLabel(criteria.initial)) }, onClick = { menu = false; letters = true })
                    val sorts = listOf("Title A–Z", "Title Z–A") + if (saved) listOf("Most saved") else emptyList()
                    sorts.forEach { choice ->
                        DropdownMenuItem(text = { Text(libraryLabel(choice)) }, onClick = { apply(criteria.copy(sort = choice)) })
                    }
                    if (saved) listOf("All", "Comics", "Novels").forEach { choice ->
                        DropdownMenuItem(text = { Text(libraryLabel(choice)) }, onClick = { apply(criteria.copy(format = choice)) })
                    }
                }
                DropdownMenu(letters, onDismissRequest = { letters = false }) {
                    (listOf("") + ('A'..'Z').map { it.toString() } + listOf("0-9", "other")).forEach { key ->
                        DropdownMenuItem(text = { Text(letterLabel(key)) }, onClick = { apply(criteria.copy(initial = key)) })
                    }
                }
            }
        }
        Row(verticalAlignment = Alignment.CenterVertically) {
            Column(Modifier.weight(1f)) {
                Text(count, style = MaterialTheme.typography.bodySmall, modifier = Modifier.semantics { liveRegion = LiveRegionMode.Polite })
                val choices = listOfNotNull(criteria.initial.takeIf { it.isNotEmpty() }?.let(::letterLabel),
                    criteria.format.takeIf { it != "All" }?.let(::libraryLabel),
                    criteria.sort.takeIf { it != "Title A–Z" }?.let(::libraryLabel))
                if (choices.isNotEmpty()) Text(choices.joinToString(" · "), style = MaterialTheme.typography.bodySmall)
            }
            if (criteria.active) TextButton(enabled = enabled, onClick = { apply(Criteria(sort = criteria.sort)) }) {
                Text(say("library.clear_filters"))
            }
        }
    }
}
