package io.github.bcrute.comicarchiver.signin

import android.app.Application
import android.os.Looper
import android.webkit.WebView
import io.github.bcrute.comicarchiver.controller.SignInState
import org.junit.Assert.assertEquals
import org.junit.Assert.assertTrue
import org.junit.Test
import org.junit.runner.RunWith
import org.robolectric.RobolectricTestRunner
import org.robolectric.RuntimeEnvironment
import org.robolectric.Shadows.shadowOf
import org.robolectric.annotation.Config
import java.time.Duration

@RunWith(RobolectricTestRunner::class)
@Config(application = Application::class, sdk = [34])
class SessionRestoreTest {
    private fun surface() = WebView(RuntimeEnvironment.getApplication()).apply {
        settings.userAgentString = "test-browser-agent"
    }
    private fun engine(saved: Boolean = false, onRestore: () -> Unit = {}) = WebViewSignInEngine(
        WebViewCookieStore(setOf("m.tapas.io")), onRestore = onRestore, savedSignIn = { saved }, browserReady = { true },
    ).also { it.load("tapas") }

    @Test fun aSavedSignInThatCouldNotBeCheckedStaysAndCommitsNothing() {
        var commits = 0
        val engine = WebViewSignInEngine(WebViewCookieStore(setOf("m.tapas.io")),
            onVerified = { _, _ -> commits++; true }).also { it.load("tapas") }
        val view = surface()
        engine.restoreSignIn(view)
        val session = engine.currentSession()
        engine.restoreUnconfirmed(session)
        assertEquals(SignInState.SignedIn("tapas"), engine.state.value)
        assertEquals(0, commits)
        // Outside a restore the answer means nothing: a sign-in page is not passed by it.
        val asking = engine()
        asking.startSignIn(view)
        asking.restoreUnconfirmed(asking.currentSession())
        assertTrue(asking.state.value is SignInState.Page)
        asking.cancelSignIn()
        view.destroy()
    }

    @Test fun aSignInToAnotherAccountIsRefusedAndNotKeptInTheBrowser() {
        var clears = 0
        val engine = WebViewSignInEngine(WebViewCookieStore(setOf("m.tapas.io"),
            clearProfile = { clears++; it(true) }), browserReady = { true }).also { it.load("tapas") }
        val view = surface()
        // A saved sign-in found to be another account's is refused; the browser is left alone.
        engine.restoreSignIn(view)
        engine.verificationFailed("account_mismatch", engine.currentSession())
        shadowOf(Looper.getMainLooper()).idle()
        assertEquals(SignInState.Failed("account_mismatch"), engine.state.value)
        assertEquals(0, clears)
        // One just typed is dropped, so the next attempt starts at the site's form.
        engine.startSignIn(view)
        engine.verificationFailed("signin_unavailable", engine.currentSession())
        shadowOf(Looper.getMainLooper()).idle()
        assertEquals(0, clears)
        engine.startSignIn(view)
        engine.verificationFailed("account_mismatch", engine.currentSession())
        shadowOf(Looper.getMainLooper()).idle()
        assertEquals(SignInState.Failed("account_mismatch"), engine.state.value)
        assertEquals(1, clears)
        view.destroy()
    }

    @Test fun aCheckThatRunsOutOfTimeKeepsASignInStillSavedOnThePhone() {
        val engine = engine(saved = true)
        val view = surface()
        engine.restoreSignIn(view)
        val old = engine.currentSession()
        shadowOf(Looper.getMainLooper()).idleFor(Duration.ofSeconds(16))
        assertEquals(SignInState.SignedIn("tapas"), engine.state.value)
        // The late answers of that check change nothing.
        engine.restoreNotVerified(old)
        assertEquals(SignInState.SignedIn("tapas"), engine.state.value)
        view.destroy()
    }

    @Test fun restoreNeedsVerifiedAnswerAndRunsOnlyOnce() {
        var restores = 0
        val engine = engine { restores++ }
        val view = surface()
        engine.restoreSignIn(view)
        assertEquals(SignInState.Restoring, engine.state.value)
        val session = engine.currentSession()
        engine.verified(session)
        assertEquals(SignInState.SignedIn("tapas"), engine.state.value)
        engine.restoreSignIn(view)
        assertEquals(1, restores)
        view.destroy()
    }

    @Test fun aNewLibraryCanRetryAHeldProfileCheckOnceTheConnectionIsAllowed() {
        var checks = 0
        val engine = engine { checks++ }
        val view = surface()
        engine.restoreSignIn(view)
        val held = engine.currentSession()
        engine.restoreNetworkHeld(held)
        assertEquals(SignInState.SignedOut, engine.state.value)
        engine.restoreSignIn(view)
        engine.verified(held)
        assertEquals(SignInState.Restoring, engine.state.value)
        engine.verified(engine.currentSession())
        engine.restoreSignIn(view)
        assertEquals(SignInState.SignedIn("tapas"), engine.state.value)
        assertEquals(2, checks)
        view.destroy()
    }

    @Test fun expiredRestoreReturnsToEntryAndLateAnswerCannotAuthenticateInteractiveAttempt() {
        val engine = engine()
        val view = surface()
        engine.restoreSignIn(view)
        val old = engine.currentSession()
        engine.restoreNotVerified(old)
        assertEquals(SignInState.SignedOut, engine.state.value)
        engine.startSignIn(view)
        engine.verified(old)
        assertTrue(engine.state.value is SignInState.Page)
        engine.cancelSignIn()
        view.destroy()
    }

    @Test fun cancelledOrTimedOutRestoreRejectsLateVerification() {
        val engine = engine()
        val view = surface()
        engine.restoreSignIn(view)
        val old = engine.currentSession()
        shadowOf(Looper.getMainLooper()).idleFor(Duration.ofSeconds(16))
        engine.verified(old)
        assertEquals(SignInState.SignedOut, engine.state.value)
        engine.startSignIn(view)
        val active = engine.currentSession()
        engine.cancelSignIn()
        engine.verified(active)
        assertTrue(engine.state.value is SignInState.Failed)
        view.destroy()
    }
}
