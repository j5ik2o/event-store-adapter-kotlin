package com.github.j5ik2o.event.store.adapter.kotlin.mbt

import com.fasterxml.jackson.databind.ObjectMapper
import java.nio.charset.StandardCharsets
import java.nio.file.Files
import java.nio.file.Path
import java.util.concurrent.TimeUnit
import java.util.stream.Collectors

internal class QuintRunner(
    val command: List<String> = resolveCommand(System.getenv("QUINT_CMD")),
    val timeoutSeconds: Long = defaultTimeoutSeconds(command),
) {
    private var versionVerified = false

    init {
        require(command.isNotEmpty() && command.all { it.isNotBlank() }) {
            "Quint command must be a non-empty list of non-blank tokens, got $command"
        }
        require(timeoutSeconds > 0L) { "timeoutSeconds must be positive, got $timeoutSeconds" }
    }

    fun verifyVersion() {
        if (versionVerified) return
        val result = executeProcess(command + "--version")
        if (result.exitCode != 0) {
            throw IllegalStateException(
                "Failed to run '${command.joinToString(" ")} --version' (exit=${result.exitCode}).\n" +
                    "stdout:\n${result.stdout}\nstderr:\n${result.stderr}",
            )
        }
        val detected = extractSemverLine(result.stdout)
        if (detected != EXPECTED_QUINT_VERSION) {
            throw IllegalStateException(
                "Expected Quint version $EXPECTED_QUINT_VERSION, but got '$detected' " +
                    "from command ${command.joinToString(" ")}.\nstdout:\n${result.stdout}\nstderr:\n${result.stderr}",
            )
        }
        versionVerified = true
    }

    fun generateTraces(
        specPath: Path,
        profile: MbtProfile,
        config: MbtRunConfig,
        outputDir: Path,
    ): List<Path> {
        verifyVersion()
        Files.createDirectories(outputDir)
        val outPattern = outputDir.resolve("trace_{seq}.itf.json").toString()
        val args =
            command +
                listOf(
                    "run",
                    specPath.toAbsolutePath().toString(),
                    "--main=${profile.mainModule}",
                    "--invariant=safety",
                    "--mbt",
                    "--n-traces=${config.nTraces}",
                    "--max-samples=${config.maxSamples}",
                    "--max-steps=${config.maxSteps}",
                    "--seed=${config.seed}",
                    "--out-itf=$outPattern",
                )
        val result = executeProcess(args)
        if (result.exitCode != 0) {
            throw IllegalStateException(
                "Quint trace generation failed (exit=${result.exitCode}) for profile=${profile.mainModule}, " +
                    "seed=${config.seed}, nTraces=${config.nTraces}, maxSamples=${config.maxSamples}, maxSteps=${config.maxSteps}.\n" +
                    "command: ${args.joinToString(" ")}\nstdout:\n${result.stdout}\nstderr:\n${result.stderr}",
            )
        }
        val files =
            Files.list(outputDir).use { stream ->
                stream
                    .filter { it.fileName.toString().endsWith(".itf.json") }
                    .sorted()
                    .collect(Collectors.toList())
            }
        if (files.size != config.nTraces) {
            throw IllegalStateException(
                "Expected ${config.nTraces} ITF trace files in $outputDir, found ${files.size}: $files",
            )
        }
        return files
    }

    internal fun executeProcess(fullCommand: List<String>): ProcessResult {
        val stdoutFile = Files.createTempFile("quint-stdout-", ".log")
        val stderrFile = Files.createTempFile("quint-stderr-", ".log")
        try {
            val process =
                ProcessBuilder(fullCommand)
                    .redirectOutput(stdoutFile.toFile())
                    .redirectError(stderrFile.toFile())
                    .start()
            val finished =
                try {
                    process.waitFor(timeoutSeconds, TimeUnit.SECONDS)
                } catch (e: InterruptedException) {
                    destroyProcessTree(process)
                    Thread.currentThread().interrupt()
                    throw IllegalStateException(
                        "Interrupted while running ${fullCommand.joinToString(" ")}",
                        e,
                    )
                }
            if (!finished) {
                destroyProcessTree(process)
                val stdout = readFileQuietly(stdoutFile)
                val stderr = readFileQuietly(stderrFile)
                throw IllegalStateException(
                    "Process timed out after ${timeoutSeconds}s: ${fullCommand.joinToString(" ")}. " +
                        "If running npx for the first time, pre-fetch the Rust evaluator with " +
                        "'.github/quint/fetch-evaluator.sh'.\nstdout:\n$stdout\nstderr:\n$stderr",
                )
            }
            return ProcessResult(
                exitCode = process.exitValue(),
                stdout = readFileQuietly(stdoutFile),
                stderr = readFileQuietly(stderrFile),
            )
        } finally {
            runCatching { Files.deleteIfExists(stdoutFile) }
            runCatching { Files.deleteIfExists(stderrFile) }
        }
    }

    private fun destroyProcessTree(process: Process) {
        runCatching {
            process.descendants().forEach { child ->
                runCatching { child.destroyForcibly() }
            }
        }
        runCatching { process.destroyForcibly() }
        runCatching { process.waitFor(5L, TimeUnit.SECONDS) }
    }

    private fun readFileQuietly(path: Path): String = runCatching { Files.readString(path, StandardCharsets.UTF_8) }.getOrDefault("")

    internal data class ProcessResult(
        val exitCode: Int,
        val stdout: String,
        val stderr: String,
    )

    companion object {
        internal const val EXPECTED_QUINT_VERSION: String = "0.32.0"
        private val SEMVER_LINE_REGEX = Regex("^[0-9]+\\.[0-9]+\\.[0-9]+$")
        private val mapper = ObjectMapper()

        internal fun defaultTimeoutSeconds(command: List<String>): Long =
            if (command.any { it == "npx" || it.endsWith("/npx") }) 300L else 120L

        internal fun extractSemverLine(stdout: String): String? =
            stdout
                .lineSequence()
                .map { it.trim() }
                .filter { it.isNotEmpty() }
                .firstOrNull { SEMVER_LINE_REGEX.matches(it) }

        internal fun resolveCommand(envValue: String?): List<String> {
            val trimmed = envValue?.trim()
            if (trimmed.isNullOrEmpty()) {
                return listOf("quint")
            }
            if (trimmed.startsWith("[")) {
                val node = mapper.readTree(trimmed)
                require(node.isArray && node.size() > 0) {
                    "QUINT_CMD JSON array must be non-empty, got: $trimmed"
                }
                return node.map { elem ->
                    require(elem.isTextual && elem.asText().isNotBlank()) {
                        "QUINT_CMD JSON array must contain only non-blank strings, got: $elem"
                    }
                    elem.asText()
                }
            }
            return listOf(trimmed)
        }
    }
}
