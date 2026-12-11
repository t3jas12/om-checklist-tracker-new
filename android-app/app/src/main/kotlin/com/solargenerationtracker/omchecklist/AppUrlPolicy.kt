package com.solargenerationtracker.omchecklist

import java.net.URI

internal object AppUrlPolicy {
  fun isInternalHttpUrl(url: String?, baseHost: String?): Boolean {
    if (url.isNullOrBlank() || baseHost.isNullOrBlank()) return false
    val uri =
      try {
        URI(url)
      } catch (_: Exception) {
        return false
      }
    val scheme = uri.scheme?.lowercase() ?: return false
    if (scheme != "http" && scheme != "https") return false
    val host = uri.host ?: return false
    return host.equals(baseHost, ignoreCase = true)
  }
}
