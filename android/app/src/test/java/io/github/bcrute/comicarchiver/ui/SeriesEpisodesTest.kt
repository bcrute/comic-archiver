package io.github.bcrute.comicarchiver.ui

import android.app.Application
import androidx.compose.material3.MaterialTheme
import androidx.compose.runtime.mutableStateOf
import androidx.compose.ui.semantics.SemanticsProperties
import androidx.compose.ui.test.SemanticsMatcher
import androidx.compose.ui.test.assert
import androidx.compose.ui.test.assertCountEquals
import androidx.compose.ui.test.hasAnyAncestor
import androidx.compose.ui.test.assertIsDisplayed
import androidx.compose.ui.test.assertIsEnabled
import androidx.compose.ui.test.assertIsNotEnabled
import androidx.compose.ui.test.hasAnyDescendant
import androidx.compose.ui.test.hasClickAction
import androidx.compose.ui.test.hasContentDescription
import androidx.compose.ui.test.hasTestTag
import androidx.compose.ui.test.hasText
import androidx.compose.ui.test.junit4.StateRestorationTester
import androidx.compose.ui.test.junit4.createComposeRule
import androidx.compose.ui.test.onNodeWithTag
import androidx.compose.ui.test.onNodeWithText
import androidx.compose.ui.test.performClick
import androidx.compose.ui.test.performTextInput
import io.github.bcrute.comicarchiver.controller.CatalogState
import io.github.bcrute.comicarchiver.controller.SavedFileItem
import io.github.bcrute.comicarchiver.controller.SeriesFiles
import org.junit.Assert.assertEquals
import org.junit.Assert.assertTrue
import org.junit.Rule
import org.junit.Test
import org.junit.runner.RunWith
import org.robolectric.RobolectricTestRunner
import org.robolectric.annotation.Config

/** The Library's Series view: a card opens to the series' saved episodes, first episode first, each with Open. */
@RunWith(RobolectricTestRunner::class)
@Config(application = Application::class, sdk = [34], qualifiers = "w393dp-h1000dp")
class SeriesEpisodesTest {
    @get:Rule val compose = createComposeRule()

    private val alpha = "Alpha Comic"
    private val twin = "Alpha Comic (2)"
    // Two folders hold a series of the same title and id; each is a card of its own.
    private val shown = mutableStateOf(listOf(
        LibrarySeriesUi("s1", "Alpha Comic", "CBZ", 9, 3, folder = alpha),
        LibrarySeriesUi("s1", "Alpha Comic", "CBZ", 2, 1, folder = twin),
        LibrarySeriesUi("s2", "Beta Novel", "EPUB", 1, 1, folder = "Beta Novel")))
    private val files = mutableStateOf(mapOf<String, SeriesFiles>())
    private val catalog = mutableStateOf(CatalogState())
    private val ready = mutableStateOf(true)
    private val loads = mutableListOf<Pair<String, Boolean>>()
    private val opens = mutableListOf<String>()

    private fun id(number: Int) = number.toString(16).padStart(64, '0')
    private fun file(number: Int, opens: Boolean = true) = SavedFileItem(id(number), "Alpha Comic", "Episode $number",
        "Episode $number.cbz", if (opens) "Comic" else "Images", "7 KB", "This device", null, true,
        if (opens) id(number) else null)
    private val three = SeriesFiles(listOf(file(1), file(2), file(10)), total = 3, loaded = true)

    @androidx.compose.runtime.Composable
    private fun Screen() {
        MaterialTheme {
            LibraryScreen(series = shown.value, exportState = ExportPanelStateUi(ExportPhaseUi.NOT_PICKED),
                onPickFolder = {}, onStartExport = {}, onStopExport = {}, catalog = catalog.value,
                onOpenFile = { opens.add(it) }, actionsEnabled = ready.value, seriesFiles = files.value,
                onLoadSeriesFiles = { folder, more -> loads.add(folder to more) })
        }
    }

    private fun show() {
        compose.setContent { Screen() }
        compose.onNodeWithText("Series").performClick()
    }

    private fun card(folder: String) = compose.onNodeWithTag("series-$folder")
    private fun says(state: String) = SemanticsMatcher.expectValue(SemanticsProperties.StateDescription, state)
    private fun top(tag: String) = compose.onNodeWithTag(tag).fetchSemanticsNode().boundsInRoot.top
    private fun open(number: Int) = compose.onNode(
        hasContentDescription("Open Episode $number, Alpha Comic. Episode $number.cbz"))

    @Test fun aCardOpensToItsSavedEpisodesFirstEpisodeFirstAndOpenHandsOverThatFile() {
        show()
        // Closed, a card says so, is a button and reads nothing.
        card(alpha).assert(says("Collapsed")).assert(hasClickAction())
        // Every closed card shows the arrow that says it opens.
        compose.onAllNodes(hasTestTag("series-arrow-down"), useUnmergedTree = true).assertCountEquals(3)
        compose.onAllNodes(hasTestTag("series-arrow-up"), useUnmergedTree = true).assertCountEquals(0)
        assertEquals(emptyList<Pair<String, Boolean>>(), loads)
        card(alpha).performClick()
        card(alpha).assert(says("Expanded"))
        compose.onNode(hasTestTag("series-arrow-up") and hasAnyAncestor(hasTestTag("series-$alpha")), useUnmergedTree = true)
            .assertIsDisplayed()
        compose.onAllNodes(hasTestTag("series-arrow-down"), useUnmergedTree = true).assertCountEquals(2)
        assertEquals(listOf(alpha to false), loads)
        compose.onNodeWithTag("series-files-$alpha-loading").assertIsDisplayed()
        compose.runOnIdle { files.value = mapOf(alpha to three) }
        compose.onNodeWithTag("series-files-$alpha-loading").assertDoesNotExist()
        // The rows stand under their own card, above the next one, in the order they were read.
        val order = listOf("series-$alpha", "series-file-${id(1)}", "series-file-${id(2)}", "series-file-${id(10)}",
            "series-$twin").map { top(it) }
        assertEquals(order.sorted(), order)
        assertEquals(order.size, order.toSet().size)
        compose.onNodeWithText("Episode 1").assertIsDisplayed()
        compose.onNode(hasTestTag("series-file-${id(1)}") and hasAnyDescendant(hasText("Comic · 7 KB"))).assertIsDisplayed()
        open(1).assertIsEnabled().performClick()
        assertEquals(listOf(id(1)), opens)
        open(10).performClick()
        assertEquals(listOf(id(1), id(10)), opens)
        // The other folder of the same series stayed closed and was not read.
        card(twin).assert(says("Collapsed"))
        assertEquals(listOf(alpha to false), loads)
        // A second tap closes the card and takes its rows away.
        card(alpha).performClick()
        card(alpha).assert(says("Collapsed"))
        compose.onNodeWithText("Episode 1").assertDoesNotExist()
        assertEquals(listOf(id(1), id(10)), opens)
    }

    @Test fun openingSaysSoOnItsOwnRowHoldsTheOtherButtonsAndShowsTheResultThere() {
        files.value = mapOf(alpha to SeriesFiles(listOf(file(1), file(2), file(3, opens = false)), 3, loaded = true))
        show()
        card(alpha).performClick()
        // A file no reader takes has no button.
        compose.onNode(hasTestTag("series-file-${id(3)}") and hasAnyDescendant(hasText("Images · 7 KB"))).assertIsDisplayed()
        compose.onNode(hasTestTag("series-file-${id(3)}") and hasAnyDescendant(hasClickAction())).assertDoesNotExist()
        compose.runOnIdle { catalog.value = CatalogState(openingId = id(1), feedback = "Opening in your reader", feedbackFor = id(1)) }
        compose.onNodeWithText("Opening…").assertIsNotEnabled()
        open(2).assertIsNotEnabled()
        compose.onNode(hasTestTag("series-file-${id(1)}") and hasAnyDescendant(hasText("Opening in your reader"))).assertIsDisplayed()
        compose.runOnIdle { catalog.value = CatalogState(feedback = "Sent to your reader", feedbackFor = id(1)) }
        compose.onNode(hasTestTag("series-file-${id(1)}") and hasAnyDescendant(hasText("Sent to your reader"))).assertIsDisplayed()
        compose.onNode(hasTestTag("series-file-${id(2)}") and hasAnyDescendant(hasText("Sent to your reader"))).assertDoesNotExist()
        open(1).assertIsEnabled()
        open(2).assertIsEnabled()
    }

    @Test fun aReadingThatFailedOffersRetryALongSeriesOffersMoreAndAnEmptyOneSaysSo() {
        show()
        card(alpha).performClick()
        compose.runOnIdle { files.value = mapOf(alpha to SeriesFiles(failed = true)) }
        compose.onNodeWithTag("series-files-$alpha-loading").assertDoesNotExist()
        compose.onNodeWithText("Could not read · retry").performClick()
        assertEquals(listOf(alpha to false, alpha to false), loads)
        // Two of three read: the rest is asked for, and the rows read stay while it comes.
        val part = SeriesFiles(listOf(file(1), file(2)), total = 3, loaded = true)
        compose.runOnIdle { files.value = mapOf(alpha to part) }
        compose.onNodeWithText("Could not read · retry").assertDoesNotExist()
        compose.onNodeWithText("More episodes…").performClick()
        assertEquals(alpha to true, loads.last())
        compose.runOnIdle { files.value = mapOf(alpha to part.copy(loading = true)) }
        compose.onNodeWithTag("series-files-$alpha-more").assertIsNotEnabled().assert(hasText("Loading…"))
        compose.onNodeWithText("Episode 2").assertIsDisplayed()
        // A later reading that failed keeps the rows and offers the retry under them.
        compose.runOnIdle { files.value = mapOf(alpha to part.copy(failed = true)) }
        compose.onNodeWithText("Episode 2").assertIsDisplayed()
        assertTrue(top("series-file-${id(2)}") < top("series-files-$alpha-retry"))
        compose.runOnIdle { files.value = mapOf(alpha to three) }
        compose.onNodeWithText("More episodes…").assertDoesNotExist()
        compose.onNodeWithText("Episode 10").assertIsDisplayed()
        compose.runOnIdle { files.value = mapOf(alpha to SeriesFiles(loaded = true)) }
        compose.onNodeWithText("No saved files in this view").assertIsDisplayed()
    }

    @Test fun anOpenCardIsReadAgainWhenItsOwnCountChangesAndNotWhileTheLibraryIsBusy() {
        ready.value = false
        show()
        card(alpha).performClick()
        compose.waitForIdle()
        // Busy: nothing is asked for, and a retry cannot be pressed.
        assertEquals(emptyList<Pair<String, Boolean>>(), loads)
        compose.runOnIdle { ready.value = true }
        compose.waitForIdle()
        assertEquals(listOf(alpha to false), loads)
        compose.runOnIdle { files.value = mapOf(alpha to three) }
        // Another series saved an episode: this card is left alone.
        compose.runOnIdle { shown.value = shown.value.map { if (it.folder == twin) it.copy(savedCount = 2) else it } }
        compose.waitForIdle()
        assertEquals(listOf(alpha to false), loads)
        // Its own count changed: read again, and the rows shown stay meanwhile.
        compose.runOnIdle { shown.value = shown.value.map { if (it.folder == alpha) it.copy(savedCount = 4) else it } }
        compose.waitForIdle()
        assertEquals(listOf(alpha to false, alpha to false), loads)
        card(alpha).assert(hasText("4 of 9 saved · CBZ"))
        compose.runOnIdle { files.value = mapOf(alpha to three.copy(loading = true)) }
        compose.onNodeWithText("Episode 1").assertIsDisplayed()
        compose.onNodeWithTag("series-files-$alpha-loading").assertDoesNotExist()
        // The series lost its last file: its card and its rows leave together.
        compose.runOnIdle { shown.value = shown.value.filter { it.folder != alpha } }
        card(alpha).assertDoesNotExist()
        compose.onNodeWithText("Episode 1").assertDoesNotExist()
        card(twin).assert(says("Collapsed"))
    }

    @Test fun openCardsStayOpenThroughAnotherViewASearchAndRestoration() {
        files.value = mapOf(alpha to three)
        val restoration = StateRestorationTester(compose)
        restoration.setContent { Screen() }
        compose.onNodeWithText("Series").performClick()
        card(alpha).performClick()
        card("Beta Novel").performClick()
        compose.onNodeWithText("Files").performClick()
        card(alpha).assertDoesNotExist()
        compose.onNodeWithText("Series").performClick()
        card(alpha).assert(says("Expanded"))
        card("Beta Novel").assert(says("Expanded"))
        compose.onNodeWithText("Episode 2").assertIsDisplayed()
        compose.onNodeWithText("Find saved series").performTextInput("Alpha")
        card("Beta Novel").assertDoesNotExist()
        card(alpha).assert(says("Expanded"))
        card(twin).assert(says("Collapsed"))
        compose.onNodeWithText("Episode 2").assertIsDisplayed()
        restoration.emulateSavedInstanceStateRestore()
        // The Library opens on the view it was left on, with the same card open.
        card(alpha).assert(says("Expanded"))
        compose.onNodeWithText("Episode 10").assertIsDisplayed()
        assertTrue(opens.isEmpty())
    }
}
