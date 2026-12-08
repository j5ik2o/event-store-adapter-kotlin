package com.github.j5ik2o.event.store.adapter.kotlin.mbt

import com.fasterxml.jackson.databind.ObjectMapper
import com.fasterxml.jackson.databind.node.ArrayNode
import com.fasterxml.jackson.databind.node.ObjectNode
import com.github.j5ik2o.event.store.adapter.java.core.ContractViolationException
import com.github.j5ik2o.event.store.adapter.java.core.EventEnvelope
import com.github.j5ik2o.event.store.adapter.java.core.OptimisticLockException
import com.github.j5ik2o.event.store.adapter.java.core.SnapshotEnvelope
import com.github.j5ik2o.event.store.adapter.java.memory.MemoryStorage
import com.github.j5ik2o.event.store.adapter.kotlin.EventStore
import org.junit.jupiter.api.Test
import org.junit.jupiter.api.io.TempDir
import java.nio.file.Path
import java.util.OptionalLong
import kotlin.test.assertEquals
import kotlin.test.assertFailsWith
import kotlin.test.assertNotNull
import kotlin.test.assertTrue

class QuintItfMbtNegativeControlTest {
    private val runner = QuintRunner()
    private val config = MbtRunConfig.fromSystemProperties()
    private val mapper = ObjectMapper()

    private fun specPath(): Path =
        Path.of(
            System.getProperty("quint.mbt.spec")
                ?: ".github/quint/dynamodb_occ_mbt.qnt",
        )

    private fun highContentionTraces(tempDir: Path): List<ItfTrace> {
        val files =
            runner.generateTraces(
                specPath(),
                MbtProfile.HIGH_CONTENTION,
                config,
                tempDir.resolve("hc-traces"),
            )
        return files.map { ItfParser.parse(it) }
    }

    @Test
    fun nc1SwallowingOptimisticLockIsDetected(
        @TempDir tempDir: Path,
    ) {
        val traces = highContentionTraces(tempDir)
        val context = ReplayContext(MbtProfile.HIGH_CONTENTION, "NC1(SwallowOptimisticLock)", config)
        val error =
            runCatching {
                for (trace in traces) {
                    val base = SyncMbtStoreAdapter(EventStore.ofMemory(MemoryStorage.create(), MbtTarget.defaultConfig()))
                    val broken =
                        object : MbtStoreAdapter by base {
                            override fun persistEvent(event: EventEnvelope<String>) {
                                try {
                                    base.persistEvent(event)
                                } catch (_: OptimisticLockException) {
                                }
                            }

                            override fun persistEventAndSnapshot(
                                event: EventEnvelope<String>,
                                snapshot: SnapshotEnvelope<String>,
                            ) {
                                try {
                                    base.persistEventAndSnapshot(event, snapshot)
                                } catch (_: OptimisticLockException) {
                                }
                            }
                        }
                    MbtReplayEngine.replayTrace(trace, broken, context, ReplayStats())
                }
            }.exceptionOrNull()
        assertNotNull(error, "NC1 must detect swallowed OptimisticLockException")
        assertTrue(error is AssertionError, "Expected AssertionError, got $error")
    }

    @Test
    fun nc2DroppingSnapshotOnPersistEventAndSnapshotIsDetected(
        @TempDir tempDir: Path,
    ) {
        val traces = highContentionTraces(tempDir)
        val context = ReplayContext(MbtProfile.HIGH_CONTENTION, "NC2(DropSnapshot)", config)
        val error =
            runCatching {
                for (trace in traces) {
                    val base = SyncMbtStoreAdapter(EventStore.ofMemory(MemoryStorage.create(), MbtTarget.defaultConfig()))
                    val broken =
                        object : MbtStoreAdapter by base {
                            override fun persistEventAndSnapshot(
                                event: EventEnvelope<String>,
                                snapshot: SnapshotEnvelope<String>,
                            ) {
                                base.persistEvent(event)
                            }
                        }
                    MbtReplayEngine.replayTrace(trace, broken, context, ReplayStats())
                }
            }.exceptionOrNull()
        assertNotNull(error, "NC2 must detect dropped snapshot persistence")
        assertTrue(error is AssertionError, "Expected AssertionError, got $error")
    }

    @Test
    fun nc3MisclassifyingContractViolationAsOptimisticLockIsDetected(
        @TempDir tempDir: Path,
    ) {
        val traces = highContentionTraces(tempDir)
        val context = ReplayContext(MbtProfile.HIGH_CONTENTION, "NC3(MisclassifyContractViolation)", config)
        val error =
            runCatching {
                for (trace in traces) {
                    val base = SyncMbtStoreAdapter(EventStore.ofMemory(MemoryStorage.create(), MbtTarget.defaultConfig()))
                    val broken =
                        object : MbtStoreAdapter by base {
                            override fun persistEvent(event: EventEnvelope<String>) {
                                try {
                                    base.persistEvent(event)
                                } catch (e: ContractViolationException) {
                                    throw OptimisticLockException(event.aggregateId(), event.seqNr(), OptionalLong.empty(), e)
                                }
                            }

                            override fun persistEventAndSnapshot(
                                event: EventEnvelope<String>,
                                snapshot: SnapshotEnvelope<String>,
                            ) {
                                try {
                                    base.persistEventAndSnapshot(event, snapshot)
                                } catch (e: ContractViolationException) {
                                    throw OptimisticLockException(event.aggregateId(), event.seqNr(), OptionalLong.empty(), e)
                                }
                            }
                        }
                    MbtReplayEngine.replayTrace(trace, broken, context, ReplayStats())
                }
            }.exceptionOrNull()
        assertNotNull(error, "NC3 must detect misclassified ContractViolationException")
        assertTrue(error is AssertionError, "Expected AssertionError, got $error")
    }

    @Test
    fun parserRejectsInvalidActionsPhasesAndDuplicateMapKeys(
        @TempDir tempDir: Path,
    ) {
        val traceFile =
            runner
                .generateTraces(
                    specPath(),
                    MbtProfile.HIGH_CONTENTION,
                    MbtRunConfig(seed = 7L, nTraces = 1, maxSamples = 1, maxSteps = 5),
                    tempDir.resolve("unit"),
                ).first()
        val raw = mapper.readTree(traceFile.toFile()) as ObjectNode

        // 1. Unknown action != init
        val unknownAction = raw.deepCopy()
        ((unknownAction.get("states") as ArrayNode).get(1) as ObjectNode).put("mbt::actionTaken", "unknownAction")
        assertFailsWith<IllegalArgumentException> { ItfParser.parseJson("unknownAction", unknownAction) }

        // 2. Empty actionTaken
        val emptyAction = raw.deepCopy()
        ((emptyAction.get("states") as ArrayNode).get(1) as ObjectNode).put("mbt::actionTaken", "")
        assertFailsWith<IllegalArgumentException> { ItfParser.parseJson("emptyAction", emptyAction) }

        // 3. init reappearing at state 1
        val initAtOne = raw.deepCopy()
        ((initAtOne.get("states") as ArrayNode).get(1) as ObjectNode).put("mbt::actionTaken", "init")
        assertFailsWith<IllegalArgumentException> { ItfParser.parseJson("initAtOne", initAtOne) }

        // 4. Unsupported WriterPhase (ReadHeadOnly)
        val badPhase = raw.deepCopy()
        val writersKey = badPhase.get("vars").map { it.asText() }.first { it.endsWith("::writers") }
        val st1Writers = ((badPhase.get("states") as ArrayNode).get(1).get(writersKey).get("#map") as ArrayNode)
        ((st1Writers.get(0).get(1).get("phase")) as ObjectNode).put("tag", "ReadHeadOnly")
        assertFailsWith<IllegalArgumentException> { ItfParser.parseJson("badPhase", badPhase) }

        // 5. Duplicate #map key in headSeq
        val dupKey = raw.deepCopy()
        val headKey = dupKey.get("vars").map { it.asText() }.first { it.endsWith("::headSeq") }
        val headMap = ((dupKey.get("states") as ArrayNode).get(0).get(headKey).get("#map") as ArrayNode)
        headMap.add(headMap.get(0).deepCopy())
        assertFailsWith<IllegalArgumentException> { ItfParser.parseJson("dupKey", dupKey) }

        // 6. Mismatched aggregate keys between headSeq and snapSeq
        val mismatchAgg = raw.deepCopy()
        val snapKey = mismatchAgg.get("vars").map { it.asText() }.first { it.endsWith("::snapSeq") }
        val snapMap = ((mismatchAgg.get("states") as ArrayNode).get(0).get(snapKey).get("#map") as ArrayNode)
        snapMap.removeAll()
        assertFailsWith<IllegalArgumentException> { ItfParser.parseJson("mismatchAgg", mismatchAgg) }
    }

    @Test
    fun quintRunnerHandlesTimeoutVersionParsingAndCommandResolution() {
        // Timeout destroys hanging process promptly
        val shortRunner = QuintRunner(command = listOf("sh", "-c", "sleep 30"), timeoutSeconds = 1L)
        val startNs = System.nanoTime()
        val timeoutErr =
            assertFailsWith<IllegalStateException> {
                shortRunner.executeProcess(shortRunner.command)
            }
        val elapsedMs = (System.nanoTime() - startNs) / 1_000_000L
        assertTrue(timeoutErr.message.orEmpty().contains("timed out"), "Expected timeout message, got: ${timeoutErr.message}")
        assertTrue(elapsedMs < 10_000L, "Expected timely timeout termination, took ${elapsedMs}ms")

        // Version extraction tolerates npm notice lines and rejects wrong version
        assertEquals("0.32.0", QuintRunner.extractSemverLine("npm notice New minor version\n0.32.0\n"))
        val wrongVersionRunner = QuintRunner(command = listOf("sh", "-c", "echo 0.31.0"), timeoutSeconds = 5L)
        assertFailsWith<IllegalStateException> { wrongVersionRunner.verifyVersion() }

        // QUINT_CMD resolution: JSON array, single path with spaces, and default
        assertEquals(
            listOf("npx", "--yes", "@informalsystems/quint@0.32.0"),
            QuintRunner.resolveCommand("""["npx", "--yes", "@informalsystems/quint@0.32.0"]"""),
        )
        assertEquals(
            listOf("/path with spaces/bin/quint"),
            QuintRunner.resolveCommand("/path with spaces/bin/quint"),
        )
        assertEquals(listOf("quint"), QuintRunner.resolveCommand(null))
        assertEquals(300L, QuintRunner.defaultTimeoutSeconds(listOf("npx", "--yes", "@informalsystems/quint@0.32.0")))
        assertEquals(120L, QuintRunner.defaultTimeoutSeconds(listOf("quint")))
    }
}
