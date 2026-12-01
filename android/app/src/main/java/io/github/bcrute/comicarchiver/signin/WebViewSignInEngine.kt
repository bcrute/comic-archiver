package io.github.bcrute.comicarchiver.signin

import android.net.Uri
import android.os.Handler
import android.os.Looper
import android.os.SystemClock
import android.view.View
import android.webkit.WebSettings
import android.webkit.WebView
import androidx.webkit.ScriptHandler
import io.github.bcrute.comicarchiver.browser.WebViewEgress
import io.github.bcrute.comicarchiver.controller.SignInState
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.StateFlow

/** One site the engine can load: its own pages, sign-in path, exact cookie hosts and the
 * extra landing hosts its sign-in journey may travel (its mobile mirror). The runtime feeds
 * this from the Python sites module through the bridge at construction; BETA_SITES is only
 * the beta minimum until that wiring exists. */
data class SiteAddress(
    val home: String,
    val signInPath: String,
    val cookieHosts: Set<String>,
    val signInHosts: Set<String> = emptySet(),
    val name: String = "",
    val workspaceFolder: String = "",
    val signInHidden: List<String> = emptyList(),
)

/** The sign-in journey's landing-host rule, kept pure so its boundary is testable off-device:
 * a finished page settles only on the site's own hosts, over HTTPS, by exact match. Landing
 * hosts are navigation hosts only — never cookie targets; the cookie seams keep answering
 * for [SiteAddress.cookieHosts] alone. */
object SignInLanding {
    /** Whether a finished page's scheme/host belongs to the site's own sign-in journey. */
    fun admits(host: String?, https: Boolean, site: SiteAddress): Boolean {
        if (!https || host == null) return false
        val name = host.lowercase()
        return name in site.cookieHosts || name in site.signInHosts
    }
}

/**
 * The frozen [SignInEngine] contract implemented over the WebView cookie
 * store and a UI-owned WebView.
 *
 * Cookie presence is never treated as an authenticated sign-in: [Settling] only says the
 * store holds the site's cookies. [SignedIn] is produced exclusively by [verified], and
 * only while a sign-in session this engine started is still open inside its bound — so a
 * real verified probe must have answered, in time, for the state to exist at all, and an
 * answer tagged with any earlier session authenticates nothing. The runtime's wiring
 * (see the engine handoff): on [onSettle] it keeps running the embedded core's
 * signed_in_probe through the live transport, one question in flight at a time, and
 * reports back through [verified] or [verificationFailed] — a "not yet signed in"
 * answer never ends the session. An unwired probe leaves the session to end
 * Failed(signin_incomplete) at the bound; it can never become SignedIn. The engine never
 * reads account details itself.
 *
 * The site address table is caller-supplied ([sites]), so there is no second sites table
 * here once the bridge feeds it from the Python sites module; [BETA_SITES] is the beta
 * minimum. JavaScript never gains a callable surface: no addJavascriptInterface, no script
 * evaluation. The one script, [SignInPageStyle], only adds a style rule from a separate
 * world. Nothing is logged — no cookie value, URL or account detail.
 *
 * Engine methods are called from the app's main thread; WebView callbacks arrive there too.
 * [load] prepares the platform cookie store on the main thread, before any worker thread
 * can ask it a question. [signOut] first closes the session (no further settle or probe is
 * accepted, the wait's bound is cancelled) and only then clears the app's whole WebView
 * cookie store — the store keeps every site's cookies together, so OAuth and other-site
 * state never survive; the downloader must already be stopped, the app owns that ordering.
 *
 * @param store the app's live cookie store, shared with the downloader's Transport.
 * @param onSettle called at most once per started sign-in, when the site's cookies first
 * appear (usually while the person is still typing: the site's anonymous cookies already
 * settle the store); the runtime then keeps asking the core's verification question
 * within the session's bound until a verified answer or the bound itself ends it.
 * @param timeoutMs the sign-in wait's bound, as the desktop sign-in window's 900 seconds.
 * @param sites the sites this app can load, by site key.
 * @param savedSignIn whether a site's sign-in record is still on the phone; asked only
 * when the check of a saved sign-in ran out of time.
 * @param online whether the phone has a network to try; without one the sign-in page is not opened.
 * @param openTimeoutMs how long the sign-in page may take to show before it is given up on.
 */
class WebViewSignInEngine(
    private var store: WebViewCookieStore,
    private val onSettle: () -> Unit = {},
    private val timeoutMs: Long = SIGNIN_TIMEOUT_MS,
    private val sites: Map<String, SiteAddress> = BETA_SITES,
    private val onRestore: () -> Unit = {},
    private val storeFor: ((String) -> WebViewCookieStore)? = null,
    private val onStoreSelected: (String, WebViewCookieStore) -> Unit = { _, _ -> },
    private val onStoreUnavailable: () -> Unit = {},
    private val onAttempt: (String, Long, Long, Boolean) -> Unit = { _, _, _, _ -> },
    private val onVerified: (String, Long) -> Boolean = { _, _ -> true },
    private val savedSignIn: (String) -> Boolean = { false },
    private val online: () -> Boolean = { true },
    private val openTimeoutMs: Long = SIGNIN_OPEN_TIMEOUT_MS,
    private val browserReady: () -> Boolean = { WebViewEgress.ready },
) : SignInEngine, SignInVerification {

    private val main = Handler(Looper.getMainLooper())
    private val _state = MutableStateFlow<SignInState>(SignInState.SignedOut)
    override val state: StateFlow<SignInState> = _state

    private var siteKey: String? = null
    private var address: SiteAddress? = null
    private var settleAnnounced = false
    private var sessionOpen = false
    private var sessionId = 0L
    private var startedAtMillis = 0L
    private var boundMs = timeoutMs
    private var restoreAttempted = false
    private var pageStyle: ScriptHandler? = null
    @Volatile private var visibleOrigin: String? = null
    private var hasAuthority = true
    private val timeout = Runnable {
        finish(if (_state.value is SignInState.Restoring) unansweredRestore()
               else SignInState.Failed("signin_incomplete"))
    }

    private var opening: WebView? = null
    /** The sign-in page has not shown in time: say so instead of waiting on the browser's own, far longer, limit. */
    private val openTimeout = Runnable {
        val waiting = opening
        if (waiting != null && _state.value is SignInState.Page) {
            try { waiting.stopLoading() } catch (_: Exception) {}
            verificationFailed("signin_unreachable", sessionId)
        }
    }

    /** The sign-in's first page is on the screen: it opened. */
    fun pageShown(session: Long) {
        if (session != sessionId) return
        opening = null
        main.removeCallbacks(openTimeout)
    }

    /** Point the engine at one site key; the previously loaded in-memory state goes. */
    override fun load(siteKey: String) {
        val next = sites[siteKey] ?: throw IllegalArgumentException("This app does not offer that site.")
        val nextStore = try { storeFor?.invoke(siteKey) ?: store } catch (_: IllegalStateException) { null }
        finish(SignInState.SignedOut) // Invalidate the former site's attempt before changing authority.
        if (nextStore == null) onStoreUnavailable() else onStoreSelected(siteKey, nextStore)
        synchronized(this) {
            this.siteKey = siteKey
            address = next
            hasAuthority = nextStore != null
            if (nextStore != null) store = nextStore
            settleAnnounced = false
            restoreAttempted = false
        }
        // The platform store initialises on the main thread, before any worker asks it.
        if (hasAuthority) store.prepare() else finish(SignInState.Failed("unsupported_site"))
    }

    /** Live cookie provider for the loaded site; the source itself is site-scoped. */
    override fun cookieSource(): CookieHeaderSource {
        check(hasAuthority) { "This site needs an isolated sign-in store." }
        return store
    }

    /** Whether the platform store holds the loaded site's cookies. Cookie presence only:
     * an authentication claim needs the core's verified who-am-i, see [verified]. */
    override fun isSignedIn(): Boolean {
        if (!hasAuthority) return false
        val site = address ?: return false
        return try {
            store.hasCookies(site.home)
        } catch (_: Exception) {
            false
        }
    }

    /** Drive the UI-owned WebView through the site's real sign-in page. */
    override fun startSignIn(webView: WebView) {
        if (!hasAuthority) { finish(SignInState.Failed("unsupported_site")); return }
        if (!browserReady()) { finish(SignInState.Failed("signin_unavailable")); return }
        val site = address ?: throw IllegalStateException("Load a site before signing in.")
        finish(SignInState.SignedOut)
        val connected = try { online() } catch (_: Exception) { true }
        if (!connected) { finish(SignInState.Failed("signin_unreachable")); return }
        // The sign-in page's own needs only: its scripts and storage on, every surface the
        // page does not need off. A JavaScript interface is never added, here or elsewhere.
        webView.settings.javaScriptEnabled = true
        webView.settings.domStorageEnabled = true
        webView.settings.saveFormData = false
        webView.settings.allowFileAccess = false
        webView.settings.allowContentAccess = false
        webView.settings.mixedContentMode = WebSettings.MIXED_CONTENT_NEVER_ALLOW
        store.rememberBrowserUserAgent(webView.settings.userAgentString)
        store.prepare()
        synchronized(this) {
            settleAnnounced = false
            sessionOpen = true
            sessionId += 1
            startedAtMillis = SystemClock.elapsedRealtime()
            boundMs = timeoutMs
        }
        if (!beginAttempt()) return
        webView.webViewClient = SignInWebViewClient(this, sessionId)
        // A hide rule that cannot be installed leaves the page as the site serves it.
        pageStyle?.remove()
        pageStyle = try { SignInPageStyle.install(webView, site) } catch (_: Exception) { null }
        val page = site.home + site.signInPath
        visibleOrigin = site.home
        // Until its first page is ready to draw, a WebView paints the whole window white,
        // not only its own box, which blanked the sign-in screen; the client shows it.
        webView.visibility = View.INVISIBLE
        _state.value = SignInState.Page(site.home)
        webView.loadUrl(page)
        main.removeCallbacks(timeout)
        main.postDelayed(timeout, timeoutMs)
        opening = webView
        main.removeCallbacks(openTimeout)
        main.postDelayed(openTimeout, minOf(openTimeoutMs, timeoutMs))
    }

    override fun restoreSignIn(webView: WebView) {
        if (!hasAuthority || address == null || restoreAttempted || _state.value !is SignInState.SignedOut) return
        restoreAttempted = true
        store.rememberBrowserUserAgent(webView.settings.userAgentString)
        synchronized(this) {
            sessionOpen = true
            sessionId += 1
            startedAtMillis = SystemClock.elapsedRealtime()
            boundMs = minOf(timeoutMs, 15_000L)
        }
        if (!beginAttempt()) return
        _state.value = SignInState.Restoring
        main.removeCallbacks(timeout)
        main.postDelayed(timeout, boundMs)
        onRestore()
    }

    override fun restoreNotVerified(session: Long) {
        if (_state.value is SignInState.Restoring && sessionInProgress(session))
            finish(SignInState.SignedOut)
    }

    override fun restoreNetworkHeld(session: Long) {
        if (_state.value is SignInState.Restoring && sessionInProgress(session)) {
            restoreAttempted = false
            finish(SignInState.SignedOut)
        }
    }

    /** The saved sign-in could not be checked (no allowed connection, or the site was not
     *  reached). As on the desktop it stays: only the site's own refusal — here, or when
     *  a download next asks — brings the sign-in screen back. Nothing is committed. */
    override fun restoreUnconfirmed(session: Long) {
        if (_state.value !is SignInState.Restoring || !sessionInProgress(session)) return
        val key = synchronized(this) { siteKey }
        finish(if (key != null) SignInState.SignedIn(key) else SignInState.SignedOut)
    }

    /** Where a check of a saved sign-in that ran out of time ends: a record still on the
     *  phone stays signed in, like any other check that could not be made. */
    private fun unansweredRestore(): SignInState {
        val key = synchronized(this) { siteKey }
        val saved = key != null && try { savedSignIn(key) } catch (_: Exception) { false }
        return if (saved) SignInState.SignedIn(checkNotNull(key)) else SignInState.SignedOut
    }

    /** The person went back, or the app is closing; an unfinished sign-in is stopped. */
    override fun cancelSignIn() {
        // Going back is the person's own choice, so it is told apart from a sign-in that ran out of time.
        finish(SignInState.Failed("signin_cancelled"))
    }

    override fun requireSignIn() {
        finish(SignInState.Failed("login_required"))
    }

    /**
     * Sign out: the session closes first — no further page, settle or probe answer is
     * accepted, and the wait's bound is cancelled — and only then is the app's whole
     * WebView cookie store cleared. [SignedOut] follows the store's own answer.
     */
    override fun signOut() = signOut {}

    override fun signOut(onCleared: (Boolean) -> Unit) {
        if (!hasAuthority) {
            finish(SignInState.Failed("signout_incomplete"))
            onCleared(false)
            return
        }
        finish(SignInState.SignedOut)
        val closed = synchronized(this) { siteKey to sessionId }
        store.clearAllAsync { cleared ->
            if (synchronized(this) { siteKey != closed.first || sessionId != closed.second || sessionOpen }) {
                onCleared(false)
            } else {
                finish(if (cleared) SignInState.SignedOut else SignInState.Failed("signout_incomplete"))
                onCleared(cleared)
            }
        }
    }

    /** The sign-in session this engine is running now, or 0 while none is open. The probe
     *  compares it so an answer from an earlier session can never settle a later one. */
    override fun currentSession(): Long =
        synchronized(this) { if (sessionOpen) sessionId else 0L }

    /** The engine's live state for the settle-time probe's loop. */
    override fun signInState(): SignInState = state.value

    /** Only the embedded core's verified who-am-i success may produce a new SignedIn, and
     * only while this engine's own sign-in session [session] is open inside its bound — a
     * stale answer from an earlier session authenticates nothing. (A sign-in already saved
     * on the phone also stays SignedIn when its check could not be made.) */
    override fun verified(session: Long) {
        if (!sessionInProgress(session)) return
        val key = synchronized(this) { siteKey } ?: return
        val committed = try { onVerified(key, session) } catch (_: Exception) { false }
        finish(if (committed) SignInState.SignedIn(key) else SignInState.Failed("signin_unavailable"))
    }

    override fun currentOrigin(): String? = visibleOrigin

    fun pageStarted(url: String, session: Long) {
        if (!sessionInProgress(session)) return
        val address = try { Uri.parse(url) } catch (_: Exception) { null }
        val host = address?.host
        if (address == null || !address.scheme.equals("https", ignoreCase = true) || host.isNullOrBlank()) {
            verificationFailed("signin_unavailable", session)
            return
        }
        visibleOrigin = "https://$host" + if (address.port in 1..65535 && address.port != 443) ":${address.port}" else ""
        _state.value = SignInState.Page(checkNotNull(visibleOrigin))
    }

    /** The core's verification failed for [session]; its fixed code is the honest report. */
    override fun verificationFailed(code: String, session: Long) {
        if (!sessionInProgress(session)) return
        val typed = _state.value is SignInState.Page || _state.value is SignInState.Settling
        finish(SignInState.Failed(code))
        // A sign-in just made to an account this library is not for is not kept in the
        // browser either: the next attempt has to start at the site's sign-in form.
        if (code == "account_mismatch" && typed && hasAuthority) store.clearAllAsync {}
    }

    /** Called by [SignInWebViewClient] on the main thread for every page that finished. */
    fun onPageFinished(url: String) {
        pageShown(sessionId)
        val site = address ?: return
        if (!synchronized(this) { sessionOpen }) return  // A closed sign-in accepts no settle.
        val current = _state.value
        if (current !is SignInState.Page && current !is SignInState.Settling) return
        if (!isSiteUrl(url, site)) return
        // The settle question is asked about the site's canonical home, a cookie host: the
        // store answers only for its exact cookie hosts, and the journey's landing hosts
        // are deliberately not cookie hosts.
        val settled = try {
            store.hasCookies(site.home)
        } catch (_: Exception) {
            false
        }
        if (settled) {
            _state.value = SignInState.Settling
            val announce = synchronized(this) {
                val first = !settleAnnounced
                settleAnnounced = true
                first
            }
            if (announce) {
                store.flush()
                onSettle()
            }
        }
    }

    /**
     * Whether the engine's sign-in session [session] is still the open one and inside its
     * bound, checked atomically with the session flags. A session past its bound closes
     * itself here — an abandoned WebView or a late probe answer must never extend it —
     * reporting the desktop window's incomplete code.
     */
    private fun sessionInProgress(session: Long): Boolean {
        val (open, current, started) =
            synchronized(this) { Triple(sessionOpen, sessionId, startedAtMillis) }
        if (!open || current != session) return false
        if (SystemClock.elapsedRealtime() - started >= boundMs) {
            finish(if (_state.value is SignInState.Restoring) unansweredRestore()
                   else SignInState.Failed("signin_incomplete"))
            return false
        }
        return true
    }

    private fun finish(next: SignInState) {
        val previous = synchronized(this) {
            val open = if (sessionOpen) siteKey?.let { Triple(it, sessionId, boundMs) } else null
            sessionOpen = false
            open
        }
        main.removeCallbacks(timeout)
        main.removeCallbacks(openTimeout)
        opening = null
        visibleOrigin = null
        previous?.let {
            try { onAttempt(it.first, it.second, it.third, false) } catch (_: Exception) {
                // A failed invalidation cannot commit: only verified(currentSession)
                // invokes the separate native commit, and this session is already closed.
            }
        }
        _state.value = next
    }

    fun loadedSiteKey(): String? = synchronized(this) { siteKey }

    private fun beginAttempt(): Boolean = try {
        onAttempt(checkNotNull(siteKey), sessionId, boundMs, true)
        true
    } catch (_: Exception) {
        finish(SignInState.Failed("signin_unavailable"))
        false
    }

    /** A finished page on the site's own sign-in journey only (its hosts, HTTPS, exact
     *  match — see [SignInLanding]); nothing else settles a sign-in. */
    private fun isSiteUrl(url: String, site: SiteAddress): Boolean {
        val parsed = try {
            Uri.parse(url)
        } catch (_: Exception) {
            return false
        } ?: return false
        return SignInLanding.admits(
            parsed.host,
            parsed.scheme.equals("https", ignoreCase = true),
            site,
        )
    }

    companion object {
        /** The desktop sign-in window's 900-second limit, kept the same here. */
        const val SIGNIN_TIMEOUT_MS = 15 * 60 * 1000L
        const val SIGNIN_OPEN_TIMEOUT_MS = 30 * 1000L

        /** The beta minimum; the integrated runtime feeds [sites] from the Python sites module. */
        val BETA_SITES: Map<String, SiteAddress> = mapOf(
            "tapas" to SiteAddress(
                "https://m.tapas.io", "/account/signin",
                setOf("m.tapas.io"), setOf("tapas.io"),
                signInHidden = listOf("#gdpr-cookie-message"),
            ),
        )
    }
}
