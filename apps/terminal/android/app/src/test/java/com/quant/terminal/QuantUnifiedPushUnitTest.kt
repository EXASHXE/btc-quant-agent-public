package com.quant.terminal

import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNotNull
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test

/**
 * Pure-JVM unit tests for UnifiedPush endpoint validation, constant-time token matching,
 * redaction, ring-buffer duplicate suppression, and ntfy payload parsing.
 */
class QuantUnifiedPushUnitTest {
    @Test
    fun validateEndpointAcceptsPrivateHttpsAndLoopbackHttpOnly() {
        assertEquals(
            "https://ntfy.private.ts.net/up_topic_01",
            QuantUnifiedPushState.validateEndpointUrl("https://ntfy.private.ts.net/up_topic_01/"),
        )
        assertEquals(
            "http://127.0.0.1:8080/up_local_01",
            QuantUnifiedPushState.validateEndpointUrl("http://127.0.0.1:8080/up_local_01"),
        )
        assertEquals(
            "http://localhost:8080/up_local_02",
            QuantUnifiedPushState.validateEndpointUrl("http://localhost:8080/up_local_02"),
        )
        // Reject public HTTP, credentials in URL, query/fragment, traversal, and bare host
        assertNull(QuantUnifiedPushState.validateEndpointUrl("http://ntfy.public.example/up1"))
        assertNull(QuantUnifiedPushState.validateEndpointUrl("https://user:pass@ntfy.private.ts.net/up1"))
        assertNull(QuantUnifiedPushState.validateEndpointUrl("https://ntfy.private.ts.net/up1?token=abc"))
        assertNull(QuantUnifiedPushState.validateEndpointUrl("https://ntfy.private.ts.net/up1#frag"))
        assertNull(QuantUnifiedPushState.validateEndpointUrl("https://ntfy.private.ts.net/../up1"))
        assertNull(QuantUnifiedPushState.validateEndpointUrl("https://ntfy.private.ts.net/"))
        assertNull(QuantUnifiedPushState.validateEndpointUrl(""))
    }

    @Test
    fun validateApiBaseUrlAcceptsHttpsAndLoopbackHttpOnly() {
        assertEquals(
            "https://ntfy.private.ts.net",
            QuantUnifiedPushState.validateApiBaseUrl("https://ntfy.private.ts.net/"),
        )
        assertEquals(
            "http://127.0.0.1:8765",
            QuantUnifiedPushState.validateApiBaseUrl("http://127.0.0.1:8765"),
        )
        assertEquals(
            "http://localhost:8765",
            QuantUnifiedPushState.validateApiBaseUrl("http://localhost:8765/"),
        )
        assertNull(QuantUnifiedPushState.validateApiBaseUrl("http://192.168.1.10:8765"))
        assertNull(QuantUnifiedPushState.validateApiBaseUrl("http://ntfy.public.example"))
        assertNull(QuantUnifiedPushState.validateApiBaseUrl("https://user:pass@ntfy.private.ts.net"))
        assertNull(QuantUnifiedPushState.validateApiBaseUrl("https://ntfy.private.ts.net?token=abc"))
        assertNull(QuantUnifiedPushState.validateApiBaseUrl("https://ntfy.private.ts.net/../api"))
        assertNull(QuantUnifiedPushState.validateApiBaseUrl(""))
    }

    @Test
    fun redactEndpointAndTokenPrefixNeverLeakSecrets() {
        val raw = "https://ntfy.private.ts.net/up_super_secret_token_9876"
        val redacted = QuantUnifiedPushState.redactEndpoint(raw)
        assertEquals("https://ntfy.private.ts.net/***9876", redacted)
        assertFalse(redacted.contains("super_secret"))

        val token = "up-0123456789abcdef0123456789abcdef"
        val prefix = QuantUnifiedPushState.tokenPrefix(token)
        assertEquals("up-01234...", prefix)
        assertFalse(prefix!!.contains("89abcdef"))
    }

    @Test
    fun tokenMatchesUsesExactEquality() {
        assertTrue(QuantUnifiedPushState.tokenMatches("up-abc123", "up-abc123"))
        assertFalse(QuantUnifiedPushState.tokenMatches("up-abc123", "up-abc124"))
        assertFalse(QuantUnifiedPushState.tokenMatches("up-abc123", null))
        assertFalse(QuantUnifiedPushState.tokenMatches(null, "up-abc123"))
    }

    @Test
    fun ringBufferSuppressesDuplicatesAndCapsSize() {
        val (firstNew, list1) = QuantUnifiedPushState.updateRingBuffer(emptyList(), "crit-1:1", maxSize = 3)
        assertTrue(firstNew)
        assertEquals(listOf("crit-1:1"), list1)

        val (dupNew, list2) = QuantUnifiedPushState.updateRingBuffer(list1, "crit-1:1", maxSize = 3)
        assertFalse(dupNew)
        assertEquals(listOf("crit-1:1"), list2)

        val (_, list3) = QuantUnifiedPushState.updateRingBuffer(list2, "crit-2:1", maxSize = 3)
        val (_, list4) = QuantUnifiedPushState.updateRingBuffer(list3, "crit-3:1", maxSize = 3)
        val (evictNew, list5) = QuantUnifiedPushState.updateRingBuffer(list4, "crit-4:1", maxSize = 3)
        assertTrue(evictNew)
        assertEquals(listOf("crit-2:1", "crit-3:1", "crit-4:1"), list5)
    }

    @Test
    fun parserExtractsStructuredQuantPayloadWithoutJsonStubDependency() {
        val parsed = QuantNtfyParser.parse(
            "OPPORTUNITY OPPORTUNITY key=opp-btc-1 rev=3 episode=ep-20261221 symbol=BTCUSDT direction=LONG",
            fallbackId = "up-test-1",
        )
        assertNotNull(parsed)
        assertEquals("opp-btc-1", parsed!!.dedupeKey)
        assertEquals(3, parsed.revision)
        assertEquals("OPPORTUNITY", parsed.severity)
        assertEquals("ep-20261221", parsed.episodeId)
        assertEquals("up-test-1", parsed.evidenceId)

        assertNull(QuantNtfyParser.parse("invalid payload without key or rev"))
        assertNull(QuantNtfyParser.parse("   "))
    }
}
