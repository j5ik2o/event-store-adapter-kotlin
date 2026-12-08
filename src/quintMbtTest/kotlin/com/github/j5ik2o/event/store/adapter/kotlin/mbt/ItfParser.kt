package com.github.j5ik2o.event.store.adapter.kotlin.mbt

import com.fasterxml.jackson.databind.JsonNode
import com.fasterxml.jackson.databind.ObjectMapper
import java.nio.file.Path

internal object ItfParser {
    private val mapper = ObjectMapper()

    internal val SUPPORTED_STEP_ACTIONS: Set<String> =
        setOf(
            "readLatestSnapshot",
            "retryReadLatestSnapshot",
            "readEventsSince",
            "persistEvent",
            "persistEventAndSnapshot",
            "finishReadOnly",
            "attemptGapWrite",
            "attemptZeroSeqWrite",
            "attemptMismatchedSnapshotWrite",
        )

    fun parse(path: Path): ItfTrace = parseJson(path.fileName.toString(), mapper.readTree(path.toFile()))

    fun parseJson(
        sourceName: String,
        root: JsonNode,
    ): ItfTrace {
        val varsNode = root.get("vars")
        require(varsNode != null && varsNode.isArray) { "Missing or non-array vars in $sourceName" }
        val uniqueVars = varsNode.map { it.asText() }.distinct()
        val headSeqKey = resolveUniqueSuffix(uniqueVars, "::headSeq", sourceName)
        val snapSeqKey = resolveUniqueSuffix(uniqueVars, "::snapSeq", sourceName)
        val writersKey = resolveUniqueSuffix(uniqueVars, "::writers", sourceName)
        val flagsKey = resolveUniqueSuffix(uniqueVars, "::flags", sourceName)

        val statesNode = root.get("states")
        require(statesNode != null && statesNode.isArray && statesNode.size() > 0) {
            "Missing or empty states array in $sourceName"
        }

        var expectedAggregates: Set<Int>? = null
        val states =
            statesNode.mapIndexed { idx, st ->
                require(st != null && st.isObject) { "State $idx must be an object in $sourceName" }
                val actionNode = st.get("mbt::actionTaken")
                require(actionNode != null && actionNode.isTextual && actionNode.asText().isNotBlank()) {
                    "Empty or missing mbt::actionTaken at state $idx in $sourceName"
                }
                val actionTaken = actionNode.asText()
                val picks = st.get("mbt::nondetPicks")
                require(picks != null && picks.isObject) { "Missing mbt::nondetPicks at state $idx in $sourceName" }
                val pickW = parseOptionInt(picks.get("w"), "w", idx, sourceName)
                val pickA = parseOptionInt(picks.get("a"), "a", idx, sourceName)

                if (idx == 0) {
                    require(actionTaken == "init") {
                        "Expected states[0].mbt::actionTaken == 'init', got '$actionTaken' in $sourceName"
                    }
                    require(pickW == null && pickA == null) {
                        "Expected states[0] nondetPicks to be None, got w=$pickW, a=$pickA in $sourceName"
                    }
                } else {
                    require(actionTaken in SUPPORTED_STEP_ACTIONS) {
                        "Unsupported or unknown mbt::actionTaken '$actionTaken' at state $idx in $sourceName"
                    }
                }

                val headSeq = parseIntLongMap(st.get(headSeqKey), headSeqKey, idx, sourceName)
                val snapSeq = parseIntLongMap(st.get(snapSeqKey), snapSeqKey, idx, sourceName)
                require(headSeq.isNotEmpty()) { "Empty headSeq map at state $idx in $sourceName" }
                require(headSeq.keys == snapSeq.keys) {
                    "Aggregate keys mismatch between headSeq (${headSeq.keys}) and snapSeq (${snapSeq.keys}) at state $idx in $sourceName"
                }
                if (expectedAggregates == null) {
                    expectedAggregates = headSeq.keys
                } else {
                    require(headSeq.keys == expectedAggregates) {
                        "Aggregate keys drifted from $expectedAggregates to ${headSeq.keys} at state $idx in $sourceName"
                    }
                }

                val writers = parseWriters(st.get(writersKey), writersKey, idx, sourceName)
                val flags = st.get(flagsKey)
                require(flags != null && flags.isObject) { "Missing $flagsKey at state $idx in $sourceName" }

                ItfState(
                    index = idx,
                    actionTaken = actionTaken,
                    pickW = pickW,
                    pickA = pickA,
                    headSeq = headSeq,
                    snapSeq = snapSeq,
                    writers = writers,
                    hasConflict = requireBool(flags.get("hasConflict"), "flags.hasConflict", idx, sourceName),
                    hasRetrySuccess = requireBool(flags.get("hasRetrySuccess"), "flags.hasRetrySuccess", idx, sourceName),
                )
            }
        return ItfTrace(sourceName, states)
    }

    private fun resolveUniqueSuffix(
        vars: List<String>,
        suffix: String,
        sourceName: String,
    ): String {
        val matches = vars.filter { it.endsWith(suffix) }
        require(matches.size == 1) {
            "Expected unique var ending with '$suffix' in $sourceName, found $matches"
        }
        return matches.single()
    }

    private fun parseBigInt(
        node: JsonNode?,
        ctx: String,
        idx: Int,
        sourceName: String,
    ): Long {
        require(node != null && node.isObject && node.has("#bigint")) {
            "Expected #bigint object for $ctx at state $idx in $sourceName, got $node"
        }
        val raw = node.get("#bigint")
        require(raw.isTextual) { "Expected string #bigint for $ctx at state $idx in $sourceName, got $raw" }
        return raw.asText().toLongOrNull()
            ?: throw IllegalArgumentException("Invalid #bigint '${raw.asText()}' for $ctx at state $idx in $sourceName")
    }

    private fun requireBool(
        node: JsonNode?,
        ctx: String,
        idx: Int,
        sourceName: String,
    ): Boolean {
        require(node != null && node.isBoolean) {
            "Expected boolean for $ctx at state $idx in $sourceName, got $node"
        }
        return node.asBoolean()
    }

    private fun parseOptionInt(
        node: JsonNode?,
        name: String,
        idx: Int,
        sourceName: String,
    ): Int? {
        require(node != null && node.isObject && node.has("tag") && node.has("value")) {
            "Invalid Option shape for '$name' at state $idx in $sourceName: $node"
        }
        val valueNode = node.get("value")
        return when (val tag = node.get("tag").asText()) {
            "None" -> {
                val tup = valueNode?.get("#tup")
                require(valueNode != null && valueNode.isObject && tup != null && tup.isArray && tup.size() == 0) {
                    "Expected Option.None value to be {\"#tup\":[]} for '$name' at state $idx in $sourceName, got $valueNode"
                }
                null
            }

            "Some" -> {
                parseBigInt(valueNode, "nondetPicks.$name", idx, sourceName).toInt()
            }

            else -> {
                throw IllegalArgumentException("Unknown Option tag '$tag' for '$name' at state $idx in $sourceName")
            }
        }
    }

    private fun parseIntLongMap(
        node: JsonNode?,
        key: String,
        idx: Int,
        sourceName: String,
    ): Map<Int, Long> {
        val entries = node?.get("#map")
        require(node != null && node.isObject && entries != null && entries.isArray) {
            "Missing or invalid #map for $key at state $idx in $sourceName"
        }
        val result = LinkedHashMap<Int, Long>()
        for (entry in entries) {
            require(entry.isArray && entry.size() == 2) {
                "Expected [key, value] pair in #map for $key at state $idx in $sourceName, got $entry"
            }
            val mapKey = parseBigInt(entry[0], "$key.key", idx, sourceName).toInt()
            val mapVal = parseBigInt(entry[1], "$key.value", idx, sourceName)
            require(!result.containsKey(mapKey)) {
                "Duplicate key $mapKey in #map for $key at state $idx in $sourceName"
            }
            result[mapKey] = mapVal
        }
        return result
    }

    private fun parseSeqBits(
        node: JsonNode?,
        ctx: String,
        idx: Int,
        sourceName: String,
    ): SeqBits {
        require(node != null && node.isObject) { "Missing SeqBits for $ctx at state $idx in $sourceName" }
        return SeqBits(
            s1 = requireBool(node.get("s1"), "$ctx.s1", idx, sourceName),
            s2 = requireBool(node.get("s2"), "$ctx.s2", idx, sourceName),
            s3 = requireBool(node.get("s3"), "$ctx.s3", idx, sourceName),
            s4 = requireBool(node.get("s4"), "$ctx.s4", idx, sourceName),
            s5 = requireBool(node.get("s5"), "$ctx.s5", idx, sourceName),
        )
    }

    private fun parseUnitVariantTag(
        node: JsonNode?,
        name: String,
        idx: Int,
        sourceName: String,
    ): String {
        require(node != null && node.isObject && node.has("tag") && node.has("value")) {
            "Invalid variant shape for $name at state $idx in $sourceName: $node"
        }
        val valueNode = node.get("value")
        val tup = valueNode?.get("#tup")
        require(valueNode != null && valueNode.isObject && tup != null && tup.isArray && tup.size() == 0) {
            "Expected unit variant value {\"#tup\":[]} for $name at state $idx in $sourceName, got $valueNode"
        }
        return node.get("tag").asText()
    }

    private fun parseWriters(
        node: JsonNode?,
        key: String,
        idx: Int,
        sourceName: String,
    ): Map<Int, WriterSnapshot> {
        val entries = node?.get("#map")
        require(node != null && node.isObject && entries != null && entries.isArray) {
            "Missing or invalid #map for $key at state $idx in $sourceName"
        }
        val result = LinkedHashMap<Int, WriterSnapshot>()
        for (entry in entries) {
            require(entry.isArray && entry.size() == 2) {
                "Expected [writerId, writerState] pair in #map for $key at state $idx in $sourceName"
            }
            val writerId = parseBigInt(entry[0], "$key.writerId", idx, sourceName).toInt()
            require(!result.containsKey(writerId)) {
                "Duplicate writerId $writerId in #map for $key at state $idx in $sourceName"
            }
            val v = entry[1]
            require(v != null && v.isObject) { "Invalid writerState object for writer $writerId at state $idx in $sourceName" }
            val phaseTag = parseUnitVariantTag(v.get("phase"), "writers[$writerId].phase", idx, sourceName)
            val phase =
                when (phaseTag) {
                    "Idle" -> WriterPhaseKind.Idle

                    "SnapshotReadDone" -> WriterPhaseKind.SnapshotReadDone

                    "ReadyToWrite" -> WriterPhaseKind.ReadyToWrite

                    "Conflict" -> WriterPhaseKind.Conflict

                    else -> throw IllegalArgumentException(
                        "Unsupported WriterPhase '$phaseTag' for writer $writerId at state $idx in $sourceName",
                    )
                }
            val errTag = parseUnitVariantTag(v.get("lastError"), "writers[$writerId].lastError", idx, sourceName)
            val err =
                WriteErrorKind.entries.firstOrNull { it.name == errTag }
                    ?: throw IllegalArgumentException(
                        "Unsupported WriteError '$errTag' for writer $writerId at state $idx in $sourceName",
                    )
            result[writerId] =
                WriterSnapshot(
                    phase = phase,
                    aid = parseBigInt(v.get("aid"), "writers[$writerId].aid", idx, sourceName).toInt(),
                    observedHeadSeq = parseBigInt(v.get("observedHeadSeq"), "writers[$writerId].observedHeadSeq", idx, sourceName),
                    observedHasSnap = requireBool(v.get("observedHasSnap"), "writers[$writerId].observedHasSnap", idx, sourceName),
                    observedSnapSeq = parseBigInt(v.get("observedSnapSeq"), "writers[$writerId].observedSnapSeq", idx, sourceName),
                    observedSnapBits = parseSeqBits(v.get("observedSnapBits"), "writers[$writerId].observedSnapBits", idx, sourceName),
                    loadedSeqNr = parseBigInt(v.get("loadedSeqNr"), "writers[$writerId].loadedSeqNr", idx, sourceName),
                    loadedBits = parseSeqBits(v.get("loadedBits"), "writers[$writerId].loadedBits", idx, sourceName),
                    hadConflict = requireBool(v.get("hadConflict"), "writers[$writerId].hadConflict", idx, sourceName),
                    lastError = err,
                )
        }
        return result
    }
}
