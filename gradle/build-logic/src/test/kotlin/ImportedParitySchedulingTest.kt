import java.util.concurrent.ConcurrentHashMap
import java.util.concurrent.CountDownLatch
import java.util.concurrent.TimeUnit
import java.util.concurrent.atomic.AtomicInteger
import kotlin.test.Test
import kotlin.test.assertEquals
import kotlin.test.assertFailsWith
import kotlin.test.assertTrue

class ImportedParitySchedulingTest {
    private val hosts = listOf("linux-arm64", "linux-x64", "macos-arm64", "macos-x64", "windows-x64")

    @Test
    fun serialAndOverlappingProofsHaveIdenticalOrderAndMultiplicity() {
        val serial = verifyInHostOrder(hosts, 1) { it.encodeToByteArray().toList() }
        val entered = CountDownLatch(1)
        val release = CountDownLatch(1)
        val active = AtomicInteger()
        val maximum = AtomicInteger()
        val visits = ConcurrentHashMap.newKeySet<String>()
        val parallel = verifyInHostOrder(hosts, 2) { host ->
            val count = active.incrementAndGet()
            maximum.updateAndGet { maxOf(it, count) }
            try {
                check(visits.add(host))
                if (host == hosts.first()) {
                    entered.countDown()
                    check(release.await(10, TimeUnit.SECONDS))
                }
                if (host == hosts[1]) {
                    // Release only once the first reader is inside, so the overlap is certain and not a matter of timing.
                    check(entered.await(10, TimeUnit.SECONDS))
                    release.countDown()
                }
                host.encodeToByteArray().toList()
            } finally {
                active.decrementAndGet()
            }
        }
        assertEquals(2, maximum.get())
        assertEquals(hosts.toSet(), visits.toSet())
        assertEquals(serial, parallel)
    }

    @Test
    fun noPartialSuccessAndNoReadersOutliveFailedJoin() {
        val finished = AtomicInteger()
        val error = assertFailsWith<IllegalStateException> {
            verifyInHostOrder(hosts, 2) { host ->
                try {
                    check(host != hosts.first()) { "bad receipt" }
                } finally {
                    finished.incrementAndGet()
                }
            }
        }
        assertEquals("bad receipt", error.message)
        assertEquals(hosts.size, finished.get())
    }

    @Test
    fun interruptedJoinDrainsReadersAndRefusesPublication() {
        val caller = Thread.currentThread()
        val finished = AtomicInteger()
        try {
            assertFailsWith<InterruptedException> {
                verifyInHostOrder(hosts, 2) { host ->
                    if (host == hosts.first()) caller.interrupt()
                    finished.incrementAndGet()
                }
            }
            assertTrue(caller.isInterrupted)
            assertEquals(hosts.size, finished.get())
        } finally {
            Thread.interrupted()
        }
    }

    @Test
    fun invalidWidthsCannotSkipChecks() {
        for (width in listOf(-1, 0, 3, 10)) {
            assertFailsWith<IllegalArgumentException> { verifyInHostOrder(hosts, width) { it } }
        }
    }
}
