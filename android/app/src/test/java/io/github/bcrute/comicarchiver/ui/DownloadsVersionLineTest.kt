package io.github.bcrute.comicarchiver.ui

import android.app.Application
import androidx.compose.material3.MaterialTheme
import androidx.compose.ui.test.assertTextEquals
import androidx.compose.ui.test.junit4.createComposeRule
import androidx.compose.ui.test.onNodeWithTag
import androidx.compose.ui.test.performScrollTo
import org.junit.Rule
import org.junit.Test
import org.junit.runner.RunWith
import org.robolectric.RobolectricTestRunner
import org.robolectric.RuntimeEnvironment
import org.robolectric.Shadows.shadowOf
import org.robolectric.annotation.Config

@RunWith(RobolectricTestRunner::class)
@Config(application = Application::class, sdk = [34])
class DownloadsVersionLineTest {
    @get:Rule val compose = createComposeRule()

    @Test fun downloadsShowsTheInstalledVersion() {
        val app = RuntimeEnvironment.getApplication()
        shadowOf(app.packageManager).getInternalMutablePackageInfo(app.packageName).versionName = "9.8.7"
        compose.setContent { MaterialTheme { DownloadsScreen(UiFixtures.coldStart.toDownloadsScreenUi()) } }
        compose.onNodeWithTag("installed-version").performScrollTo().assertTextEquals("Version 9.8.7")
    }

    @Test fun downloadsLeavesTheLineOutWhenTheSystemCannotNameTheVersion() {
        val app = RuntimeEnvironment.getApplication()
        shadowOf(app.packageManager).getInternalMutablePackageInfo(app.packageName).versionName = null
        compose.setContent { MaterialTheme { DownloadsScreen(UiFixtures.coldStart.toDownloadsScreenUi()) } }
        compose.onNodeWithTag("installed-version").assertDoesNotExist()
    }
}
