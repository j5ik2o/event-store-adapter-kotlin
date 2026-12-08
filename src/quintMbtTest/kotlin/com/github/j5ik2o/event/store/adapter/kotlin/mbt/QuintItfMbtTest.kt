package com.github.j5ik2o.event.store.adapter.kotlin.mbt

import org.junit.jupiter.api.Test
import org.junit.jupiter.api.io.TempDir
import java.nio.file.Path
import kotlin.test.assertEquals
import kotlin.test.assertTrue

class QuintItfMbtTest {
    private val runner = QuintRunner()
    private val config = MbtRunConfig.fromSystemProperties()

    private fun specPath(): Path =
        Path.of(
            System.getProperty("quint.mbt.spec")
                ?: ".github/quint/dynamodb_occ_mbt.qnt",
        )

    @Test
    fun replayAllProfilesAcrossAllKotlinEntryPoints(
        @TempDir tempDir: Path,
    ) {
        val spec = specPath()
        for (profile in MbtProfile.entries) {
            val traceDir = tempDir.resolve("itf-${profile.mainModule}")
            val files = runner.generateTraces(spec, profile, config, traceDir)
            val traces = files.map { ItfParser.parse(it) }

            for (target in MbtTarget.entries) {
                val stats = ReplayStats()
                val context = ReplayContext(profile, target.displayName, config)
                val startNs = System.nanoTime()
                for (trace in traces) {
                    target.open(tempDir).use { store ->
                        MbtReplayEngine.replayTrace(trace, store, context, stats)
                    }
                }
                val elapsedMs = (System.nanoTime() - startNs) / 1_000_000L
                println(
                    "QUINT_MBT [${profile.mainModule} | ${target.displayName}]: " +
                        "traces=${stats.traces}, steps=${stats.steps}, conflicts=${stats.conflicts}, " +
                        "retries=${stats.retries}, retrySuccessTraces=${stats.retrySuccessTraces}, " +
                        "zeroSeqBuilderRejects=${stats.zeroSeqBuilderRejects}, elapsedMs=$elapsedMs",
                )
                assertEquals(config.nTraces, stats.traces, "Unexpected trace count for ${profile.mainModule}")
                assertTrue(stats.conflicts > 0, "Expected OCC conflicts > 0 for ${profile.mainModule}")
                assertTrue(stats.retries > 0, "Expected retryReadLatestSnapshot > 0 for ${profile.mainModule}")
                assertTrue(stats.retrySuccessTraces > 0, "Expected retrySuccessTraces > 0 for ${profile.mainModule}")
            }
        }
    }

    @Test
    fun sameSeedAndParametersProduceIdenticalParsedTraces(
        @TempDir tempDir: Path,
    ) {
        val spec = specPath()
        for (profile in MbtProfile.entries) {
            val run1 = runner.generateTraces(spec, profile, config, tempDir.resolve("repro-${profile.mainModule}-1"))
            val run2 = runner.generateTraces(spec, profile, config, tempDir.resolve("repro-${profile.mainModule}-2"))
            val traces1 = run1.map { ItfParser.parse(it) }
            val traces2 = run2.map { ItfParser.parse(it) }
            assertEquals(
                traces1,
                traces2,
                "Expected identical parsed traces for ${profile.mainModule} with $config (excluding #meta timestamp)",
            )
        }
    }
}
