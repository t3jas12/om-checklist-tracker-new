package com.solargenerationtracker.omchecklist

import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test

class AppUrlPolicyTest {
  private val baseHost = "omchecklist.solargenerationtracker.com"

  @Test
  fun allowsSameHostHttpAndHttps() {
    assertTrue(
      AppUrlPolicy.isInternalHttpUrl(
        "https://omchecklist.solargenerationtracker.com/checklist/",
        baseHost,
      )
    )
    assertTrue(
      AppUrlPolicy.isInternalHttpUrl(
        "HTTPS://OMCHECKLIST.SOLARGENERATIONTRACKER.COM/dgpr/",
        baseHost,
      )
    )
  }

  @Test
  fun rejectsExternalHostsAndNonHttpSchemes() {
    assertFalse(AppUrlPolicy.isInternalHttpUrl("https://google.com", baseHost))
    assertFalse(AppUrlPolicy.isInternalHttpUrl("mailto:ops@example.com", baseHost))
    assertFalse(AppUrlPolicy.isInternalHttpUrl("tel:+911234567890", baseHost))
    assertFalse(AppUrlPolicy.isInternalHttpUrl(null, baseHost))
  }
}
