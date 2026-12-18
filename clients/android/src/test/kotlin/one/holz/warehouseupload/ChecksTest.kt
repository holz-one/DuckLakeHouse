package one.holz.warehouseupload

import org.junit.Assert.assertEquals
import org.junit.Assert.assertTrue
import org.junit.Test

class ChecksTest {
    private fun refused(address: String): String =
        try { Api.checkServer(address); "accepted" } catch (e: Failed) { e.message ?: "" }

    @Test
    fun serverAddresses() {
        assertEquals("https://ducklake.lab.example.com", Api.checkServer(" ducklake.lab.example.com/ "))
        assertEquals("http://10.0.2.1:5000", Api.checkServer("http://10.0.2.1:5000"))
        assertEquals("http://192.168.18.5", Api.checkServer("http://192.168.18.5"))
        assertEquals("http://[fd00::1]:5000", Api.checkServer("http://[fd00::1]:5000"))
        // The key must not go unencrypted over the internet
        assertTrue(refused("http://93.184.215.14").contains("https://"))
        assertTrue(refused("http://[2606:2800::1]").contains("https://"))
        for (bad in listOf("ftp://x", "https://x/path", "https://x?a=1", "https://user@x", "https://", "http://exa mple")) {
            assertTrue(bad, refused(bad).startsWith("Enter an address"))
        }
    }

    @Test
    fun names() {
        assertEquals("a_b.jpg", Files.safeName("a/b.jpg"))
        assertEquals("_.hidden", Files.safeName(".hidden"))
        assertEquals("file", Files.safeName("  "))
        assertEquals("x_y", Files.safeName("x\u0000y"))
        assertEquals("ق #1.jpg", Files.safeName("ق #1.jpg"))
        val long = Files.safeName("ق".repeat(200) + ".jpg")
        assertTrue(long.toByteArray().size <= 240 && long.endsWith(".jpg"))
        assertEquals("default/my photos/2026", Files.safeFolder(" /default// my photos /2026/"))
        assertEquals("default/_.git", Files.safeFolder("default/.git"))
    }
}
