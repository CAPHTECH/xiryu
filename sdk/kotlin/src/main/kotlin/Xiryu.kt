package xiryu

import kotlinx.serialization.json.*
import java.nio.file.Path
import java.util.concurrent.TimeUnit

interface Service {
    fun reset()
    fun step(action: String): Boolean
    fun snapshot(): JsonObject
}

fun serve(service: Service) {
    System.`in`.bufferedReader().forEachLine { line ->
        val req = Json.parseToJsonElement(line).jsonObject
        val result = buildJsonObject {
            when (req.getValue("op").jsonPrimitive.content) {
                "handshake" -> put("protocol", "xiryu-stdio/v1")
                "reset" -> {
                    service.reset()
                    put("state", service.snapshot())
                }
                "step" -> {
                    val applied = service.step(req.getValue("action").jsonPrimitive.content)
                    put("outcome", if (applied) "applied" else "rejected")
                    put("state", service.snapshot())
                }
                else -> error("unknown operation")
            }
        }
        println(result)
        System.out.flush()
    }
}

class NotRun(message: String) : Exception(message)

class Plan(private val bridge: Path, private val config: Path, driver: List<String>) {
    private fun invoke(op: String, args: List<String> = emptyList()): JsonElement {
        val python = System.getenv("XIRYU_PYTHON") ?: "python3"
        val cmd = listOf(python, bridge.toString(), op, config.toString()) + args
        val process = ProcessBuilder(cmd).redirectError(ProcessBuilder.Redirect.INHERIT).start()
        val cleanup = Thread { process.destroy() }
        Runtime.getRuntime().addShutdownHook(cleanup)
        try {
            val output = process.inputStream.bufferedReader().use { it.readText() }
            check(process.waitFor() == 0) { "xiryu bridge failed" }
            return Json.parseToJsonElement(output)
        } finally {
            if (process.isAlive) {
                process.destroy()
                if (!process.waitFor(4, TimeUnit.SECONDS)) process.destroyForcibly()
            }
            Runtime.getRuntime().removeShutdownHook(cleanup)
        }
    }

    val ids = invoke("list").jsonArray.map { it.jsonPrimitive.content }
    private val result by lazy { runCatching { invoke("run", driver).jsonObject } }

    fun checkCase(id: String) {
        val report = result.getOrThrow()
        val row = report.getValue("cases").jsonObject.getValue(id).jsonObject
        val message = row.getValue("message").jsonPrimitive.content
        when (row.getValue("status").jsonPrimitive.content) {
            "PASS" -> return
            "NOT_RUN" -> throw NotRun(message)
            else -> error(message)
        }
    }
}
