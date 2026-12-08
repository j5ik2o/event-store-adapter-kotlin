package com.github.j5ik2o.event.store.adapter.kotlin.mbt

import com.github.j5ik2o.event.store.adapter.java.core.AggregateId
import com.github.j5ik2o.event.store.adapter.java.core.EventEnvelope
import com.github.j5ik2o.event.store.adapter.java.core.EventStoreConfig
import com.github.j5ik2o.event.store.adapter.java.core.JsonPayloadSerializer
import com.github.j5ik2o.event.store.adapter.java.core.RetentionPolicy
import com.github.j5ik2o.event.store.adapter.java.core.SnapshotEnvelope
import com.github.j5ik2o.event.store.adapter.java.core.SnapshotReadResult
import com.github.j5ik2o.event.store.adapter.java.memory.MemoryStorage
import com.github.j5ik2o.event.store.adapter.java.sqlite.SqliteStorage
import com.github.j5ik2o.event.store.adapter.java.sqlite.SqliteStorageConfig
import com.github.j5ik2o.event.store.adapter.kotlin.EventStore
import com.github.j5ik2o.event.store.adapter.kotlin.EventStoreAsync
import com.github.j5ik2o.event.store.adapter.kotlin.SqliteEventStores
import kotlinx.coroutines.runBlocking
import java.nio.file.Files
import java.nio.file.Path
import java.time.Duration
import java.util.concurrent.atomic.AtomicInteger

internal interface MbtStoreAdapter : AutoCloseable {
    fun persistEvent(event: EventEnvelope<String>)

    fun persistEventAndSnapshot(
        event: EventEnvelope<String>,
        snapshot: SnapshotEnvelope<String>,
    )

    fun getLatestSnapshotById(aggregateId: AggregateId): SnapshotReadResult<String>?

    fun getEventsByIdSinceSeqNr(
        aggregateId: AggregateId,
        seqNr: Long,
    ): List<EventEnvelope<String>>

    override fun close() {}
}

internal class SyncMbtStoreAdapter(
    private val delegate: EventStore<String, String>,
    private val onClose: () -> Unit = {},
) : MbtStoreAdapter {
    override fun persistEvent(event: EventEnvelope<String>) = delegate.persistEvent(event)

    override fun persistEventAndSnapshot(
        event: EventEnvelope<String>,
        snapshot: SnapshotEnvelope<String>,
    ) = delegate.persistEventAndSnapshot(event, snapshot)

    override fun getLatestSnapshotById(aggregateId: AggregateId): SnapshotReadResult<String>? = delegate.getLatestSnapshotById(aggregateId)

    override fun getEventsByIdSinceSeqNr(
        aggregateId: AggregateId,
        seqNr: Long,
    ): List<EventEnvelope<String>> = delegate.getEventsByIdSinceSeqNr(aggregateId, seqNr)

    override fun close() {
        onClose()
    }
}

internal class AsyncMbtStoreAdapter(
    private val delegate: EventStoreAsync<String, String>,
    private val onClose: () -> Unit = {},
) : MbtStoreAdapter {
    override fun persistEvent(event: EventEnvelope<String>) = runBlocking { delegate.persistEvent(event) }

    override fun persistEventAndSnapshot(
        event: EventEnvelope<String>,
        snapshot: SnapshotEnvelope<String>,
    ) = runBlocking { delegate.persistEventAndSnapshot(event, snapshot) }

    override fun getLatestSnapshotById(aggregateId: AggregateId): SnapshotReadResult<String>? =
        runBlocking { delegate.getLatestSnapshotById(aggregateId) }

    override fun getEventsByIdSinceSeqNr(
        aggregateId: AggregateId,
        seqNr: Long,
    ): List<EventEnvelope<String>> = runBlocking { delegate.getEventsByIdSinceSeqNr(aggregateId, seqNr) }

    override fun close() {
        onClose()
    }
}

internal enum class MbtTarget(
    val displayName: String,
) {
    MEMORY_SYNC("Memory(sync: EventStore.ofMemory)"),
    MEMORY_ASYNC("Memory(async: EventStoreAsync.ofMemory)"),
    SQLITE_SYNC("SQLite(sync: SqliteEventStores.of)"),
    SQLITE_ASYNC("SQLite(async: SqliteEventStores.ofAsync)"),
    ;

    fun open(tempDir: Path): MbtStoreAdapter =
        when (this) {
            MEMORY_SYNC -> SyncMbtStoreAdapter(EventStore.ofMemory(MemoryStorage.create(), defaultConfig()))
            MEMORY_ASYNC -> AsyncMbtStoreAdapter(EventStoreAsync.ofMemory(MemoryStorage.create(), defaultConfig()))
            SQLITE_SYNC -> openSqlite(tempDir, asynchronous = false)
            SQLITE_ASYNC -> openSqlite(tempDir, asynchronous = true)
        }

    companion object {
        private val dbCounter = AtomicInteger(0)

        private val sqliteSettings: SqliteStorageConfig =
            SqliteStorageConfig
                .builder()
                .retentionPolicy(RetentionPolicy.none())
                .lockWait(Duration.ofSeconds(10))
                .build()

        internal fun defaultConfig(): EventStoreConfig<String, String> =
            EventStoreConfig
                .builder<String, String>()
                .payloadSerializer(JsonPayloadSerializer.of(String::class.java))
                .snapshotSerializer(JsonPayloadSerializer.of(String::class.java))
                .build()

        private fun openSqlite(
            tempDir: Path,
            asynchronous: Boolean,
        ): MbtStoreAdapter {
            val dbFile = tempDir.resolve("mbt-sqlite-${dbCounter.incrementAndGet()}.db")
            var storage: SqliteStorage? = null
            try {
                SqliteStorage.initialize(dbFile, sqliteSettings)
                storage = SqliteStorage.open(dbFile, sqliteSettings)
                val opened = storage
                val cleanup = {
                    val closeResult = runCatching { opened.close() }
                    val deleteResult = runCatching { Files.deleteIfExists(dbFile) }
                    closeResult.getOrThrow()
                    deleteResult.getOrThrow()
                    Unit
                }
                return if (asynchronous) {
                    AsyncMbtStoreAdapter(SqliteEventStores.ofAsync(opened, defaultConfig()), cleanup)
                } else {
                    SyncMbtStoreAdapter(SqliteEventStores.of(opened, defaultConfig()), cleanup)
                }
            } catch (e: Throwable) {
                storage?.let { opened -> runCatching { opened.close() }.onFailure { e.addSuppressed(it) } }
                runCatching { Files.deleteIfExists(dbFile) }.onFailure { e.addSuppressed(it) }
                throw e
            }
        }
    }
}
