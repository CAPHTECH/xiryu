import kotlinx.serialization.json.*
import xiryu.Service
import xiryu.serve

private class Payment : Service {
    private var phase = "received"
    private var retries = 0
    private val limit = System.getenv("PAYMENT_LIMIT")?.toInt() ?: 2

    override fun reset() {
        phase = "received"
        retries = 0
    }

    override fun step(action: String): Boolean {
        when {
            action == "submit_payment" && phase == "received" -> phase = "fraud_screening"
            action == "dispatch_async_checks" && phase == "fraud_screening" -> phase = "gateway_retry"
            action == "retry_gateway_timeout" && phase == "gateway_retry" && retries < limit -> retries++
            else -> return false
        }
        return true
    }

    override fun snapshot() = buildJsonObject {
        put("state", phase)
        put("auth_retries", retries)
        put("risk_passed", false)
        put("gateway_authed", false)
    }
}

fun main() = serve(Payment())
