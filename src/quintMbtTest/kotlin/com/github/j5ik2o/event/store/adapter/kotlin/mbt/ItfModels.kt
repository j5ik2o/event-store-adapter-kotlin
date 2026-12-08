package com.github.j5ik2o.event.store.adapter.kotlin.mbt

internal enum class WriteErrorKind {
    NoError,
    OptimisticLock,
    ContractViolationGap,
    ContractViolationZeroSeq,
    ContractViolationSnapSeq,
}

internal enum class WriterPhaseKind {
    Idle,
    SnapshotReadDone,
    ReadyToWrite,
    Conflict,
}

internal enum class MbtProfile(
    val mainModule: String,
) {
    STANDARD("dynamodbOccMbt"),
    HIGH_CONTENTION("dynamodbOccMbtHighContention"),
}

internal data class MbtRunConfig(
    val seed: Long = 7L,
    val nTraces: Int = 20,
    val maxSamples: Int = nTraces,
    val maxSteps: Int = 30,
) {
    companion object {
        fun fromSystemProperties(): MbtRunConfig {
            val seed = System.getProperty("quint.mbt.seed")?.toLong() ?: 7L
            val nTraces = System.getProperty("quint.mbt.nTraces")?.toInt() ?: 20
            val maxSamples = System.getProperty("quint.mbt.maxSamples")?.toInt() ?: nTraces
            val maxSteps = System.getProperty("quint.mbt.maxSteps")?.toInt() ?: 30
            return MbtRunConfig(
                seed = seed,
                nTraces = nTraces,
                maxSamples = maxSamples,
                maxSteps = maxSteps,
            )
        }
    }
}

internal data class SeqBits(
    val s1: Boolean,
    val s2: Boolean,
    val s3: Boolean,
    val s4: Boolean,
    val s5: Boolean,
) {
    fun toSeqSet(): Set<Long> =
        buildSet {
            if (s1) add(1L)
            if (s2) add(2L)
            if (s3) add(3L)
            if (s4) add(4L)
            if (s5) add(5L)
        }
}

internal data class WriterSnapshot(
    val phase: WriterPhaseKind,
    val aid: Int,
    val observedHeadSeq: Long,
    val observedHasSnap: Boolean,
    val observedSnapSeq: Long,
    val observedSnapBits: SeqBits,
    val loadedSeqNr: Long,
    val loadedBits: SeqBits,
    val hadConflict: Boolean,
    val lastError: WriteErrorKind,
)

internal data class ItfState(
    val index: Int,
    val actionTaken: String,
    val pickW: Int?,
    val pickA: Int?,
    val headSeq: Map<Int, Long>,
    val snapSeq: Map<Int, Long>,
    val writers: Map<Int, WriterSnapshot>,
    val hasConflict: Boolean,
    val hasRetrySuccess: Boolean,
)

internal data class ItfTrace(
    val fileName: String,
    val states: List<ItfState>,
)

internal data class ReplayStats(
    var traces: Int = 0,
    var steps: Int = 0,
    var conflicts: Int = 0,
    var retries: Int = 0,
    var retrySuccessTraces: Int = 0,
    var zeroSeqBuilderRejects: Int = 0,
)
