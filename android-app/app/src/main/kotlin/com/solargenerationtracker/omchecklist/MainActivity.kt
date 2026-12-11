package com.solargenerationtracker.omchecklist

import android.annotation.SuppressLint
import android.app.Activity
import android.app.DownloadManager
import android.content.ActivityNotFoundException
import android.content.Intent
import android.graphics.Bitmap
import android.net.Uri
import android.os.Bundle
import android.os.Environment
import android.view.View
import android.webkit.CookieManager
import android.webkit.URLUtil
import android.webkit.ValueCallback
import android.webkit.WebChromeClient
import android.webkit.WebResourceError
import android.webkit.WebResourceRequest
import android.webkit.WebSettings
import android.webkit.WebView
import android.webkit.WebViewClient
import android.widget.Button
import android.widget.LinearLayout
import android.widget.ProgressBar
import android.widget.TextView
import android.widget.Toast
import androidx.activity.OnBackPressedCallback
import androidx.activity.enableEdgeToEdge
import androidx.activity.result.contract.ActivityResultContracts
import androidx.appcompat.app.AppCompatActivity
import androidx.core.splashscreen.SplashScreen.Companion.installSplashScreen
import androidx.core.view.ViewCompat
import androidx.core.view.WindowInsetsCompat
import androidx.swiperefreshlayout.widget.SwipeRefreshLayout

class MainActivity : AppCompatActivity() {

  private lateinit var rootContainer: View
  private lateinit var swipeRefresh: SwipeRefreshLayout
  private lateinit var webView: WebView
  private lateinit var progressBar: ProgressBar
  private lateinit var offlineView: LinearLayout
  private lateinit var offlineMessage: TextView
  private lateinit var retryButton: Button

  private val baseUrl: String by lazy { BuildConfig.BASE_URL.trimEnd('/') }
  private val baseHost: String? by lazy { Uri.parse(baseUrl).host }

  private var hasMainFrameError = false
  private var filePathCallback: ValueCallback<Array<Uri>>? = null

  private val fileChooserLauncher =
    registerForActivityResult(ActivityResultContracts.StartActivityForResult()) { result ->
      val callback = filePathCallback
      filePathCallback = null
      if (callback == null) return@registerForActivityResult

      val uris = extractSelectedUris(result.resultCode, result.data)
      callback.onReceiveValue(uris)
    }

  override fun onCreate(savedInstanceState: Bundle?) {
    installSplashScreen()
    super.onCreate(savedInstanceState)
    enableEdgeToEdge()
    setContentView(R.layout.activity_main)

    rootContainer = findViewById(R.id.rootContainer)
    swipeRefresh = findViewById(R.id.swipeRefresh)
    webView = findViewById(R.id.webView)
    progressBar = findViewById(R.id.progressBar)
    offlineView = findViewById(R.id.offlineView)
    offlineMessage = findViewById(R.id.offlineMessage)
    retryButton = findViewById(R.id.retryButton)

    applySystemBarInsets()
    configureSwipeRefresh()
    configureWebView()
    configureBackNavigation()

    retryButton.setOnClickListener {
      hasMainFrameError = false
      offlineView.visibility = View.GONE
      webView.visibility = View.VISIBLE
      if (webView.url.isNullOrBlank()) {
        webView.loadUrl(baseUrl)
      } else {
        webView.reload()
      }
    }

    if (savedInstanceState != null) {
      webView.restoreState(savedInstanceState)
    } else {
      webView.loadUrl(baseUrl)
    }
  }

  private fun applySystemBarInsets() {
    ViewCompat.setOnApplyWindowInsetsListener(rootContainer) { view, windowInsets ->
      val insets =
        windowInsets.getInsets(
          WindowInsetsCompat.Type.systemBars() or WindowInsetsCompat.Type.ime()
        )
      view.setPadding(insets.left, insets.top, insets.right, insets.bottom)
      windowInsets
    }
  }

  private fun configureSwipeRefresh() {
    swipeRefresh.setColorSchemeResources(R.color.brand_green, R.color.brand_green_dark)
    swipeRefresh.setOnChildScrollUpCallback { _, _ -> webView.scrollY > 0 }
    swipeRefresh.setOnRefreshListener {
      hasMainFrameError = false
      if (webView.url.isNullOrBlank()) {
        webView.loadUrl(baseUrl)
      } else {
        webView.reload()
      }
    }
  }

  @SuppressLint("SetJavaScriptEnabled")
  private fun configureWebView() {
    val cookieManager = CookieManager.getInstance()
    cookieManager.setAcceptCookie(true)
    cookieManager.setAcceptThirdPartyCookies(webView, false)

    webView.settings.apply {
      javaScriptEnabled = true
      domStorageEnabled = true
      databaseEnabled = true
      useWideViewPort = true
      loadWithOverviewMode = true
      setSupportZoom(true)
      builtInZoomControls = true
      displayZoomControls = false
      setSupportMultipleWindows(false)
      allowFileAccess = false
      mixedContentMode = WebSettings.MIXED_CONTENT_NEVER_ALLOW
    }

    webView.webViewClient =
      object : WebViewClient() {
        override fun shouldOverrideUrlLoading(
          view: WebView?,
          request: WebResourceRequest?,
        ): Boolean {
          val uri = request?.url ?: return false
          return handleExternalNavigation(uri)
        }

        override fun onPageStarted(view: WebView?, url: String?, favicon: Bitmap?) {
          super.onPageStarted(view, url, favicon)
          hasMainFrameError = false
          progressBar.visibility = View.VISIBLE
        }

        override fun onPageFinished(view: WebView?, url: String?) {
          super.onPageFinished(view, url)
          swipeRefresh.isRefreshing = false
          progressBar.visibility = View.GONE
          CookieManager.getInstance().flush()
          if (!hasMainFrameError) {
            offlineView.visibility = View.GONE
            webView.visibility = View.VISIBLE
          }
        }

        override fun onReceivedError(
          view: WebView?,
          request: WebResourceRequest?,
          error: WebResourceError?,
        ) {
          super.onReceivedError(view, request, error)
          if (request?.isForMainFrame == true) {
            hasMainFrameError = true
            swipeRefresh.isRefreshing = false
            progressBar.visibility = View.GONE
            offlineMessage.text =
              error?.description?.takeIf { it.isNotBlank() }
                ?: getString(R.string.offline_subtitle)
            webView.visibility = View.GONE
            offlineView.visibility = View.VISIBLE
          }
        }
      }

    webView.webChromeClient =
      object : WebChromeClient() {
        override fun onProgressChanged(view: WebView?, newProgress: Int) {
          super.onProgressChanged(view, newProgress)
          progressBar.progress = newProgress
          if (newProgress >= 100) {
            progressBar.visibility = View.GONE
          } else if (progressBar.visibility != View.VISIBLE) {
            progressBar.visibility = View.VISIBLE
          }
        }

        override fun onShowFileChooser(
          webView: WebView?,
          filePathCallback: ValueCallback<Array<Uri>>?,
          fileChooserParams: FileChooserParams?,
        ): Boolean {
          this@MainActivity.filePathCallback?.onReceiveValue(null)
          this@MainActivity.filePathCallback = filePathCallback

          val chooserIntent = buildFileChooserIntent(fileChooserParams)
          return try {
            fileChooserLauncher.launch(chooserIntent)
            true
          } catch (_: ActivityNotFoundException) {
            this@MainActivity.filePathCallback?.onReceiveValue(null)
            this@MainActivity.filePathCallback = null
            Toast.makeText(this@MainActivity, R.string.no_file_picker, Toast.LENGTH_SHORT).show()
            false
          }
        }
      }

    webView.setDownloadListener { url, userAgent, contentDisposition, mimetype, _ ->
      enqueueAuthenticatedDownload(url, userAgent, contentDisposition, mimetype)
    }
  }

  private fun configureBackNavigation() {
    onBackPressedDispatcher.addCallback(
      this,
      object : OnBackPressedCallback(true) {
        override fun handleOnBackPressed() {
          if (webView.canGoBack()) {
            webView.goBack()
          } else {
            isEnabled = false
            onBackPressedDispatcher.onBackPressed()
          }
        }
      },
    )
  }

  private fun handleExternalNavigation(uri: Uri): Boolean {
    if (AppUrlPolicy.isInternalHttpUrl(uri.toString(), baseHost)) {
      return false
    }
    return try {
      startActivity(Intent(Intent.ACTION_VIEW, uri))
      true
    } catch (_: ActivityNotFoundException) {
      true
    }
  }

  private fun buildFileChooserIntent(params: WebChromeClient.FileChooserParams?): Intent {
    val baseIntent =
      params?.createIntent()
        ?: Intent(Intent.ACTION_GET_CONTENT).apply {
          addCategory(Intent.CATEGORY_OPENABLE)
          type = "*/*"
        }
    if (params?.mode == WebChromeClient.FileChooserParams.MODE_OPEN_MULTIPLE) {
      baseIntent.putExtra(Intent.EXTRA_ALLOW_MULTIPLE, true)
    }
    return baseIntent
  }

  private fun extractSelectedUris(resultCode: Int, data: Intent?): Array<Uri>? {
    if (resultCode != Activity.RESULT_OK || data == null) return null

    val clipData = data.clipData
    if (clipData != null && clipData.itemCount > 0) {
      return Array(clipData.itemCount) { index -> clipData.getItemAt(index).uri }
    }
    return WebChromeClient.FileChooserParams.parseResult(resultCode, data)
  }

  private fun enqueueAuthenticatedDownload(
    url: String,
    userAgent: String?,
    contentDisposition: String?,
    mimetype: String?,
  ) {
    if (!url.startsWith("http://", ignoreCase = true) &&
      !url.startsWith("https://", ignoreCase = true)
    ) {
      openUriExternally(url)
      return
    }

    try {
      val fileName = URLUtil.guessFileName(url, contentDisposition, mimetype)
      val request =
        DownloadManager.Request(Uri.parse(url)).apply {
          val cookies = CookieManager.getInstance().getCookie(url)
          if (!cookies.isNullOrBlank()) {
            addRequestHeader("Cookie", cookies)
          }
          if (!userAgent.isNullOrBlank()) {
            addRequestHeader("User-Agent", userAgent)
          }
          if (!mimetype.isNullOrBlank()) {
            setMimeType(mimetype)
          }
          setTitle(fileName)
          setDescription(getString(R.string.app_name))
          setNotificationVisibility(DownloadManager.Request.VISIBILITY_VISIBLE_NOTIFY_COMPLETED)
          setDestinationInExternalPublicDir(Environment.DIRECTORY_DOWNLOADS, fileName)
        }

      val dm = getSystemService(DOWNLOAD_SERVICE) as DownloadManager
      dm.enqueue(request)
      Toast.makeText(this, getString(R.string.downloading_file, fileName), Toast.LENGTH_SHORT)
        .show()
    } catch (_: Exception) {
      Toast.makeText(this, R.string.download_failed, Toast.LENGTH_LONG).show()
      openUriExternally(url)
    }
  }

  private fun openUriExternally(url: String) {
    try {
      startActivity(Intent(Intent.ACTION_VIEW, Uri.parse(url)))
    } catch (_: ActivityNotFoundException) {
      // No handler available
    }
  }

  override fun onSaveInstanceState(outState: Bundle) {
    super.onSaveInstanceState(outState)
    webView.saveState(outState)
  }

  override fun onPause() {
    super.onPause()
    CookieManager.getInstance().flush()
  }

  override fun onStop() {
    super.onStop()
    CookieManager.getInstance().flush()
  }

  override fun onDestroy() {
    webView.stopLoading()
    webView.destroy()
    super.onDestroy()
  }
}
