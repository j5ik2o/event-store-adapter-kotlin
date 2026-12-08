package com.github.j5ik2o.event.store.adapter.kotlin.mbt

import com.github.j5ik2o.event.store.adapter.java.core.AggregateId
import com.github.j5ik2o.event.store.adapter.java.core.ContractViolationException
import com.github.j5ik2o.event.store.adapter.java.core.ErrorCategory
import com.github.j5ik2o.event.store.adapter.java.core.EventEnvelope
import com.github.j5ik2o.event.store.adapter.java.core.OptimisticLockException
import com.github.j5ik2o.event.store.adapter.java.core.SnapshotEnvelope
import com.github.j5ik2o.event.store.adapter.java.core.SnapshotReadResult
import java.time.Instant
import kotlin.test.assertEquals
import kotlin.test.assertFailsWith
import kotlin.test.assertNotNull
import kotlin.test.assertNull
import kotlin.test.assertTrue

internal data class ReplayContext(
    val profile: MbtProfile,
    val targetName: String,
    val config: MbtRunConfig,
) {
    fun describe(
        traceFile: String,
        stepIndex: Int,
        actionTaken: String,
        pickW: Int?,
        pickA: Int?,
    ): String =
        buildString {
            append("[profile=${profile.mainModule}, target=$targetName, ")
            append("seed=${config.seed}, nTraces=${config.nTraces}, maxSamples=${config.maxSamples}, maxSteps=${config.maxSteps}, ")
            append("trace=$traceFile, step=#$stepIndex, action=$actionTaken, w=$pickW, a=$pickA] ")
            append("Reproduce: ./gradlew quintMbtTest ")
            append("-Dquint.mbt.seed=${config.seed} -Dquint.mbt.nTraces=${config.nTraces} ")
            append("-Dquint.mbt.maxSamples=${config.maxSamples} -Dquint.mbt.maxSteps=${config.maxSteps} | ")
            append("quint run .github/quint/dynamodb_occ_mbt.qnt --main=${profile.mainModule} ")
            append("--invariant=safety --mbt --n-traces=${config.nTraces} --max-samples=${config.maxSamples} ")
            append("--max-steps=${config.maxSteps} --seed=${config.seed} --out-itf=<dir>/trace_{seq}.itf.json")
        }
}

internal object MbtReplayEngine {
    private val FIXED_TIME: Instant = Instant.parse("2026-12-08T00:00:00Z")

    private data class LocalWriter(
        var aid: Int = 0,
        var observedHeadSeq: Long = 0,
        var observedHasSnap: Boolean = false,
        var observedSnapSeq: Long = 0,
        var observedSnapBits: Set<Long> = emptySet(),
        var loadedSeqNr: Long = 0,
        var loadedBits: Set<Long> = emptySet(),
    )

    fun replayTrace(
        trace: ItfTrace,
        store: MbtStoreAdapter,
        context: ReplayContext,
        stats: ReplayStats,
    ) {
        val writers = mutableMapOf<Int, LocalWriter>()
        val states = trace.states
        verifyAllAggregates(states[0], store, context.describe(trace.fileName, 0, "init", null, null))

        for (i in 1 until states.size) {
            val prev = states[i - 1]
            val curr = states[i]
            val diag = context.describe(trace.fileName, i, curr.actionTaken, curr.pickW, curr.pickA)
            val w = requireNotNull(curr.pickW) { "Missing pick w: $diag" }
            val lw = writers.computeIfAbsent(w) { LocalWriter() }
            val prevW = requireNotNull(prev.writers[w]) { "Missing prev writer $w: $diag" }
            val expectedW = requireNotNull(curr.writers[w]) { "Missing curr writer $w: $diag" }
            stats.steps++

            when (curr.actionTaken) {
                "readLatestSnapshot" -> {
                    val a = requireNotNull(curr.pickA) { "Missing pick a for readLatestSnapshot: $diag" }
                    val res = store.getLatestSnapshotById(aggregateId(a))
                    applySnapshotRead(lw, a, res, expectedW, diag)
                }

                "retryReadLatestSnapshot" -> {
                    stats.retries++
                    val a = resolveExistingAggregate(prevW, lw, diag)
                    val res = store.getLatestSnapshotById(aggregateId(a))
                    applySnapshotRead(lw, a, res, expectedW, diag)
                }

                "readEventsSince" -> {
                    val a = resolveExistingAggregate(prevW, lw, diag)
                    val startSeq =
                        if (lw.observedHeadSeq == 0L) {
                            1L
                        } else if (lw.observedHasSnap) {
                            lw.observedSnapSeq + 1L
                        } else {
                            1L
                        }
                    val baseSeq =
                        if (lw.observedHeadSeq == 0L) {
                            0L
                        } else if (lw.observedHasSnap) {
                            lw.observedSnapSeq
                        } else {
                            0L
                        }
                    val baseBits = if (lw.observedHeadSeq == 0L || !lw.observedHasSnap) emptySet() else lw.observedSnapBits
                    val events = store.getEventsByIdSinceSeqNr(aggregateId(a), startSeq)
                    val fetchedSeqs = events.map { it.seqNr() }.toSet()
                    lw.loadedBits = baseBits + fetchedSeqs
                    lw.loadedSeqNr = maxOf(baseSeq, fetchedSeqs.maxOrNull() ?: 0L)
                    assertEquals(expectedW.loadedSeqNr, lw.loadedSeqNr, "loadedSeqNr mismatch: $diag")
                    assertEquals(expectedW.loadedBits.toSeqSet(), lw.loadedBits, "loadedBits mismatch: $diag")
                }

                "persistEvent" -> {
                    val a = resolveExistingAggregate(prevW, lw, diag)
                    val nextSeq = lw.loadedSeqNr + 1L
                    val outcome = runCatching { store.persistEvent(event(a, nextSeq)) }
                    verifyWriteOutcome(outcome, expectedW, diag, stats)
                    if (expectedW.lastError == WriteErrorKind.NoError) {
                        writers[w] = LocalWriter()
                    }
                }

                "persistEventAndSnapshot" -> {
                    val a = resolveExistingAggregate(prevW, lw, diag)
                    val nextSeq = lw.loadedSeqNr + 1L
                    val covered = lw.loadedBits + nextSeq
                    val outcome = runCatching { store.persistEventAndSnapshot(event(a, nextSeq), snapshot(nextSeq, covered)) }
                    verifyWriteOutcome(outcome, expectedW, diag, stats)
                    if (expectedW.lastError == WriteErrorKind.NoError) {
                        writers[w] = LocalWriter()
                    }
                }

                "finishReadOnly" -> {
                    writers[w] = LocalWriter()
                }

                "attemptGapWrite" -> {
                    val a = requireNotNull(curr.pickA) { "Missing pick a for attemptGapWrite: $diag" }
                    val gapSeq = requireNotNull(prev.headSeq[a]) { "Missing headSeq[$a]: $diag" } + 2L
                    val ex =
                        assertFailsWith<ContractViolationException>("Expected ContractViolationException(W-8): $diag") {
                            store.persistEvent(event(a, gapSeq))
                        }
                    assertEquals(ErrorCategory.CONTRACT_VIOLATION, ex.category(), "Unexpected category: $diag")
                    assertEquals("W-8", ex.rule(), "Unexpected rule: $diag")
                }

                "attemptZeroSeqWrite" -> {
                    val a = requireNotNull(curr.pickA) { "Missing pick a for attemptZeroSeqWrite: $diag" }
                    val ex =
                        assertFailsWith<ContractViolationException>("Expected ContractViolationException(W-6) at builder: $diag") {
                            event(a, 0L)
                        }
                    assertEquals(ErrorCategory.CONTRACT_VIOLATION, ex.category(), "Unexpected category: $diag")
                    assertEquals("W-6", ex.rule(), "Unexpected rule: $diag")
                    stats.zeroSeqBuilderRejects++
                }

                "attemptMismatchedSnapshotWrite" -> {
                    val a = resolveExistingAggregate(prevW, lw, diag)
                    val nextSeq = lw.loadedSeqNr + 1L
                    val ex =
                        assertFailsWith<ContractViolationException>("Expected ContractViolationException(W-9): $diag") {
                            store.persistEventAndSnapshot(event(a, nextSeq), snapshot(nextSeq + 1L, lw.loadedBits + nextSeq))
                        }
                    assertEquals(ErrorCategory.CONTRACT_VIOLATION, ex.category(), "Unexpected category: $diag")
                    assertEquals("W-9", ex.rule(), "Unexpected rule: $diag")
                }

                else -> {
                    error("Unexpected action '${curr.actionTaken}': $diag")
                }
            }

            verifyAllAggregates(curr, store, diag)
        }

        stats.traces++
        if (states.last().hasRetrySuccess) {
            stats.retrySuccessTraces++
        }
    }

    private fun resolveExistingAggregate(
        prevW: WriterSnapshot,
        lw: LocalWriter,
        diag: String,
    ): Int {
        assertEquals(prevW.aid, lw.aid, "Local writer aid diverged from model prev.writers[w].aid: $diag")
        require(prevW.aid > 0) { "Expected positive prev.writers[w].aid, got ${prevW.aid}: $diag" }
        return prevW.aid
    }

    private fun applySnapshotRead(
        lw: LocalWriter,
        a: Int,
        res: SnapshotReadResult<String>?,
        expectedW: WriterSnapshot,
        diag: String,
    ) {
        lw.aid = a
        if (res == null) {
            lw.observedHeadSeq = 0L
            lw.observedHasSnap = false
            lw.observedSnapSeq = 0L
            lw.observedSnapBits = emptySet()
        } else {
            lw.observedHeadSeq = res.headSeqNr()
            if (res.snapshot().isPresent) {
                val snap = res.snapshot().orElseThrow()
                lw.observedHasSnap = true
                lw.observedSnapSeq = snap.seqNr()
                lw.observedSnapBits = parseSnapBits(snap)
            } else {
                lw.observedHasSnap = false
                lw.observedSnapSeq = 0L
                lw.observedSnapBits = emptySet()
            }
        }
        assertEquals(expectedW.observedHeadSeq, lw.observedHeadSeq, "observedHeadSeq mismatch: $diag")
        assertEquals(expectedW.observedHasSnap, lw.observedHasSnap, "observedHasSnap mismatch: $diag")
        assertEquals(expectedW.observedSnapSeq, lw.observedSnapSeq, "observedSnapSeq mismatch: $diag")
        assertEquals(expectedW.observedSnapBits.toSeqSet(), lw.observedSnapBits, "observedSnapBits mismatch: $diag")
    }

    private fun verifyWriteOutcome(
        outcome: Result<Unit>,
        expectedW: WriterSnapshot,
        diag: String,
        stats: ReplayStats,
    ) {
        when (expectedW.lastError) {
            WriteErrorKind.NoError -> {
                outcome.getOrElse { err ->
                    throw AssertionError("Expected write success, but failed with ${err.javaClass.simpleName}: ${err.message} | $diag", err)
                }
            }

            WriteErrorKind.OptimisticLock -> {
                stats.conflicts++
                val ex = outcome.exceptionOrNull()
                assertTrue(ex is OptimisticLockException, "Expected OptimisticLockException, got $ex | $diag")
                assertEquals(ErrorCategory.OPTIMISTIC_LOCK, ex.category(), "Unexpected category: $diag")
            }

            WriteErrorKind.ContractViolationGap -> {
                val ex = outcome.exceptionOrNull()
                assertTrue(ex is ContractViolationException, "Expected ContractViolationException(W-8), got $ex | $diag")
                assertEquals(ErrorCategory.CONTRACT_VIOLATION, ex.category(), "Unexpected category: $diag")
                assertEquals("W-8", ex.rule(), "Unexpected rule: $diag")
            }

            else -> {
                error("Unexpected write error ${expectedW.lastError}: $diag")
            }
        }
    }

    private fun verifyAllAggregates(
        state: ItfState,
        store: MbtStoreAdapter,
        diag: String,
    ) {
        for ((a, expectedHead) in state.headSeq) {
            val expectedSnap = requireNotNull(state.snapSeq[a]) { "Missing snapSeq[$a]: $diag" }
            val latest = store.getLatestSnapshotById(aggregateId(a))
            if (expectedHead == 0L) {
                assertNull(latest, "Expected null head for agg-$a: $diag")
            } else {
                assertNotNull(latest, "Expected non-null head for agg-$a: $diag")
                assertEquals(expectedHead, latest.headSeqNr(), "headSeq mismatch for agg-$a: $diag")
                if (expectedSnap == 0L) {
                    assertTrue(latest.snapshot().isEmpty, "Expected empty snapshot for agg-$a: $diag")
                } else {
                    assertTrue(latest.snapshot().isPresent, "Expected snapshot for agg-$a: $diag")
                    assertEquals(expectedSnap, latest.snapshot().orElseThrow().seqNr(), "snapSeq mismatch for agg-$a: $diag")
                }
            }
            val events = store.getEventsByIdSinceSeqNr(aggregateId(a), 1L)
            val expectedSeqs = if (expectedHead == 0L) emptyList() else (1L..expectedHead).toList()
            assertEquals(expectedSeqs, events.map { it.seqNr() }, "journal seqNr mismatch for agg-$a: $diag")
        }
    }

    private fun aggregateId(a: Int): AggregateId = AggregateId.of("MbtAgg", "agg-$a")

    private fun event(
        a: Int,
        seq: Long,
    ): EventEnvelope<String> =
        EventEnvelope
            .builder<String>()
            .aggregateId(aggregateId(a))
            .seqNr(seq)
            .occurredAt(FIXED_TIME)
            .manifest("MbtEvent")
            .payload("ev-$a-$seq")
            .build()

    private fun snapshot(
        seq: Long,
        covered: Set<Long>,
    ): SnapshotEnvelope<String> =
        SnapshotEnvelope
            .builder<String>()
            .seqNr(seq)
            .manifest("MbtSnap")
            .aggregate(covered.sorted().joinToString(","))
            .build()

    private fun parseSnapBits(snap: SnapshotEnvelope<String>): Set<Long> =
        snap
            .aggregate()
            .split(",")
            .filter { it.isNotBlank() }
            .map { it.toLong() }
            .toSet()
}
