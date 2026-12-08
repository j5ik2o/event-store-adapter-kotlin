package com.github.j5ik2o.event.store.adapter.java.dynamodbtest

import com.github.j5ik2o.event.store.adapter.java.core.AggregateId
import com.github.j5ik2o.event.store.adapter.java.core.EventEnvelope
import com.github.j5ik2o.event.store.adapter.java.core.EventStoreConfig
import com.github.j5ik2o.event.store.adapter.java.core.JsonPayloadSerializer
import com.github.j5ik2o.event.store.adapter.java.core.RetentionPolicy
import com.github.j5ik2o.event.store.adapter.java.core.SnapshotEnvelope
import com.github.j5ik2o.event.store.adapter.kotlin.DynamoDbEventStores
import com.github.j5ik2o.event.store.adapter.kotlin.EventStoreAsync
import kotlinx.coroutines.Deferred
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.NonCancellable
import kotlinx.coroutines.asCoroutineDispatcher
import kotlinx.coroutines.async
import kotlinx.coroutines.runBlocking
import kotlinx.coroutines.withContext
import org.junit.jupiter.api.Test
import org.junit.jupiter.api.extension.RegisterExtension
import software.amazon.awssdk.core.SdkResponse
import java.time.Instant
import java.util.concurrent.CountDownLatch
import java.util.concurrent.Executors
import java.util.concurrent.TimeUnit
import kotlin.test.assertEquals
import kotlin.test.assertFalse
import kotlin.test.assertTrue

class KotlinDynamoDbCallerThreadTest {
    companion object {
        @RegisterExtension
        @JvmField
        val fixture = DynamoDbConfigurationFixture()
    }

    private val id = AggregateId.of("Account", "caller-thread")
    private val time = Instant.parse("2026-10-10T00:00:00.123456789Z")
    private val config =
        EventStoreConfig
            .builder<String, String>()
            .payloadSerializer(JsonPayloadSerializer.of(String::class.java))
            .snapshotSerializer(JsonPayloadSerializer.of(String::class.java))
            .build()

    private fun event(seq: Long): EventEnvelope<String> =
        EventEnvelope
            .builder<String>()
            .aggregateId(id)
            .seqNr(seq)
            .occurredAt(time)
            .manifest("event-$seq")
            .payload("payload-$seq")
            .build()

    private fun snapshot(seq: Long): SnapshotEnvelope<String> =
        SnapshotEnvelope
            .builder<String>()
            .seqNr(seq)
            .manifest("state-$seq")
            .aggregate("aggregate-$seq")
            .build()

    private suspend fun <T> operate(
        c: DynamoDbTestContext,
        number: Int,
        writing: Boolean,
        action: suspend () -> T,
    ): T {
        val operation = c.faults.begin(number, writing)
        try {
            return action()
        } finally {
            c.recorder.requestsFinished(operation).get(30, TimeUnit.SECONDS)
            assertEquals(0, c.faults.pending(operation))
            assertEquals("passed", c.faults.finish(operation).status)
        }
    }

    private class GatedResponse : FaultRegistry.Effect {
        val entered = CountDownLatch(1)
        val released = CountDownLatch(1)

        override fun supports(injection: FaultRegistry.Injection): Boolean = injection == FaultRegistry.Injection.REPLACE_RESPONSE

        override fun response(
            request: DynamoDbRequestRecorder.Request,
            response: SdkResponse,
        ): SdkResponse {
            entered.countDown()
            check(released.await(20, TimeUnit.SECONDS)) { "The test must release the actual SDK response" }
            return response
        }
    }

    private fun callerStaysFree(
        name: String,
        phase: String,
        writing: Boolean,
        action: suspend (EventStoreAsync<String, String>) -> Any?,
    ) = runBlocking {
        val executor = Executors.newSingleThreadExecutor()
        val caller = executor.asCoroutineDispatcher()
        try {
            val c = fixture.createContext()
            val gate = GatedResponse()
            var operation: FaultRegistry.Operation? = null
            var job: Deferred<Any?>? = null
            try {
                DynamoDbConfigurationTables.create(c, RetentionPolicy.none())
                val tables = DynamoDbConfigurationTables.config(c).build()
                val store = operate(c, 0, false) { DynamoDbEventStores.ofAsync(c.async, tables, config) }
                operate(c, 1, true) { store.persistEvent(event(1)) }
                c.faults.register(2, phase, 1, FaultRegistry.Injection.REPLACE_RESPONSE, gate)
                operation = c.faults.begin(2, writing)
                val running = async(caller) { action(store) }
                job = running
                assertTrue(withContext(Dispatchers.IO) { gate.entered.await(10, TimeUnit.SECONDS) }, "$name never reached DynamoDB")
                val probed = CountDownLatch(1)
                executor.execute { probed.countDown() }
                assertTrue(probed.await(5, TimeUnit.SECONDS), "$name blocked the caller thread while DynamoDB had not answered")
                assertFalse(running.isCompleted, "$name completed before DynamoDB answered")
                gate.released.countDown()
                running.await()
                c.recorder.requestsFinished(operation).get(30, TimeUnit.SECONDS)
                assertEquals("passed", c.faults.finish(operation).status)
            } finally {
                withContext(NonCancellable) {
                    gate.released.countDown()
                    try {
                        job?.join()
                        if (operation != null) c.recorder.requestsFinished(operation).get(30, TimeUnit.SECONDS)
                    } finally {
                        try {
                            c.close()
                        } finally {
                            fixture.releaseClosedContext(c)
                        }
                    }
                }
            }
        } finally {
            caller.close()
        }
    }

    @Test
    fun persistEventLeavesTheCallerThreadFree() = callerStaysFree("persistEvent", "commit", true) { it.persistEvent(event(2)) }

    @Test
    fun persistEventAndSnapshotLeavesTheCallerThreadFree() =
        callerStaysFree("persistEventAndSnapshot", "commit", true) { it.persistEventAndSnapshot(event(2), snapshot(2)) }

    @Test
    fun getLatestSnapshotByIdLeavesTheCallerThreadFree() =
        callerStaysFree("getLatestSnapshotById", "read-snapshot", false) { it.getLatestSnapshotById(id) }

    @Test
    fun getEventsByIdSinceSeqNrLeavesTheCallerThreadFree() =
        callerStaysFree("getEventsByIdSinceSeqNr", "read-events", false) { it.getEventsByIdSinceSeqNr(id, 1) }
}
