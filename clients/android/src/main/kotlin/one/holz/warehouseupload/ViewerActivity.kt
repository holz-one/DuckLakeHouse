package one.holz.warehouseupload

import android.annotation.SuppressLint
import android.app.Activity
import android.content.ActivityNotFoundException
import android.content.Intent
import android.net.Uri
import android.os.Build
import android.os.Bundle
import android.view.View
import android.view.WindowInsets
import android.view.WindowInsetsController
import android.widget.FrameLayout
import android.webkit.CookieManager
import android.window.OnBackInvokedDispatcher
import android.webkit.WebChromeClient
import android.webkit.WebResourceRequest
import android.webkit.WebStorage
import android.webkit.WebView
import android.webkit.WebViewClient
import android.widget.Toast

/**
 * The server's viewer page, in the app. The API key stays in the app: a browser could keep it in its history,
 * and sync that. Downloads, PDFs and other sites open elsewhere, with signed links that need no key.
 */
class ViewerActivity : Activity() {
    private lateinit var web: WebView
    private lateinit var frame: FrameLayout
    /** A video shown on the whole screen, and how to end that. */
    private var fullScreen: Pair<View, WebChromeClient.CustomViewCallback>? = null

    @SuppressLint("SetJavaScriptEnabled")
    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        val settings = Settings(this)
        val server = settings.server ?: return finish()
        val origin = Uri.parse(server)
        web = WebView(this)
        // Apps are drawn behind the status and navigation bars: the page stays clear of them, on its own dark colour
        frame = FrameLayout(this).apply { setBackgroundColor(0xFF0D1117.toInt()) }
        frame.addView(web)
        frame.setOnApplyWindowInsetsListener { view, insets ->
            if (Build.VERSION.SDK_INT >= 30) {
                val bars = insets.getInsets(WindowInsets.Type.systemBars() or WindowInsets.Type.displayCutout() or WindowInsets.Type.ime())
                view.setPadding(bars.left, bars.top, bars.right, bars.bottom)
            } else {
                @Suppress("DEPRECATION")
                view.setPadding(insets.systemWindowInsetLeft, insets.systemWindowInsetTop, insets.systemWindowInsetRight, insets.systemWindowInsetBottom)
            }
            insets
        }
        setContentView(frame)
        if (Build.VERSION.SDK_INT >= 30) {
            window.insetsController?.setSystemBarsAppearance(0,
                WindowInsetsController.APPEARANCE_LIGHT_STATUS_BARS or WindowInsetsController.APPEARANCE_LIGHT_NAVIGATION_BARS)
        }
        web.settings.javaScriptEnabled = true
        web.settings.domStorageEnabled = true  // where the page keeps the key
        web.settings.allowFileAccess = false
        web.settings.allowContentAccess = false
        web.webChromeClient = object : WebChromeClient() {  // also shows the page's questions, such as the name of a new project
            override fun onShowCustomView(view: View, callback: CustomViewCallback) {
                fullScreen?.second?.onCustomViewHidden()
                fullScreen = view to callback
                frame.addView(view, FrameLayout.LayoutParams(FrameLayout.LayoutParams.MATCH_PARENT, FrameLayout.LayoutParams.MATCH_PARENT))
                if (Build.VERSION.SDK_INT >= 30) window.insetsController?.hide(WindowInsets.Type.systemBars())
            }

            override fun onHideCustomView() {
                val (view, callback) = fullScreen ?: return
                fullScreen = null
                frame.removeView(view)
                if (Build.VERSION.SDK_INT >= 30) window.insetsController?.show(WindowInsets.Type.systemBars())
                callback.onCustomViewHidden()
            }
        }
        web.webViewClient = object : WebViewClient() {
            override fun shouldOverrideUrlLoading(view: WebView, request: WebResourceRequest): Boolean {
                val url = request.url
                val here = url.scheme == origin.scheme && url.host == origin.host && url.port == origin.port
                if (here && url.path == "/viewer") return false
                if (here && url.path?.startsWith("/upload") == true) {
                    finish()  // this app is the uploader
                    return true
                }
                if (url.scheme == "http" || url.scheme == "https" || url.scheme == "mailto") {
                    try {
                        startActivity(Intent(Intent.ACTION_VIEW, url).addCategory(Intent.CATEGORY_BROWSABLE))
                    } catch (_: ActivityNotFoundException) {
                        Toast.makeText(this@ViewerActivity, "No app can open this", Toast.LENGTH_SHORT).show()
                    }
                }
                return true
            }
        }
        web.setDownloadListener { url, _, _, _, _ ->
            runCatching { startActivity(Intent(Intent.ACTION_VIEW, Uri.parse(url))) }
        }
        if (Build.VERSION.SDK_INT >= 33) {  // Back goes back in the page first
            onBackInvokedDispatcher.registerOnBackInvokedCallback(OnBackInvokedDispatcher.PRIORITY_DEFAULT) {
                when {
                    fullScreen != null -> web.webChromeClient?.onHideCustomView()
                    web.canGoBack() -> web.goBack()
                    else -> finish()
                }
            }
        }
        if (savedInstanceState != null) {
            web.restoreState(savedInstanceState)
        } else {
            val key = settings.apiKey.orEmpty()
            val project = Uri.encode(settings.project.id)
            web.loadUrl("$server/viewer#project=$project" + if (key.isNotEmpty()) "&key=${Uri.encode(key)}" else "")
        }
    }

    override fun onSaveInstanceState(outState: Bundle) {
        super.onSaveInstanceState(outState)
        web.saveState(outState)
    }

    /** Before Android 13 only: later ones use the callback above. */
    @SuppressLint("GestureBackNavigation")
    @Deprecated("The framework's way, without AndroidX")
    override fun onBackPressed() {
        if (web.canGoBack()) web.goBack() else @Suppress("DEPRECATION") super.onBackPressed()
    }

    override fun onDestroy() {
        if (::web.isInitialized) web.destroy()
        super.onDestroy()
    }

    companion object {
        /** Forgets what the page kept, the key among it. */
        fun forget() {
            WebStorage.getInstance().deleteAllData()
            CookieManager.getInstance().removeAllCookies(null)
        }
    }
}
